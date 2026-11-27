"""IRIS background device agent — executes commands dispatched from the hub.
Runs independently of the chat GUI/CLI so this device stays controllable
even when no chat window is open.

No process supervises this script, so it must not die on a bad message or a
dropped connection: malformed input from the hub is logged and ignored, and
any loss of the websocket connection triggers an automatic reconnect loop
rather than letting the process exit.
"""
import asyncio
import json
import locale
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path

import websockets

try:
    from . import context_sensor, file_watch, handoff_recv, oauth_client, sys_health
except ImportError:  # run as a script: python clients/laptop/agent.py
    import context_sensor
    import file_watch
    import handoff_recv
    import oauth_client
    import sys_health

CONFIG_PATH = Path(__file__).parent / "config.json"
RECONNECT_DELAY_SECONDS = 5
UNKNOWN_INPUT_AGE_S = 3600.0   # "nobody here / cannot tell": loses every wake tie-break (hub/voice_arbiter.py)


def last_input_age_s() -> float:
    """Seconds since the last keyboard/mouse input on this device (NF-16 wake tie-break). Never raises: on a
    platform without the Win32 call, or any failure, it reports a long age so this device does not win by default."""
    try:
        return float(max(0, context_sensor._win_idle_seconds()))
    except Exception:  # noqa: BLE001 - idle time is only a hint
        return UNKNOWN_INPUT_AGE_S


def wire_voice_seams(voice_cfg: dict, *, player=None) -> dict:
    """Plug this device's idle-time report and the speaker earcon player into a voice pipeline config.

    Existing entries are kept (a caller or config may override them). ``player`` is a test seam; by default the
    sounddevice player is used lazily, so importing this module never needs an audio device."""
    voice_cfg.setdefault("last_input_age_provider", last_input_age_s)
    if voice_cfg.get("earcons", True) and voice_cfg.get("earcon_player") is None:
        if player is None:
            try:
                from voice.earcons import sounddevice_player as player
            except Exception as exc:  # noqa: BLE001 - no audio stack: the pipeline falls back to a spoken cue
                print(f"[earcon] player unavailable: {exc}")
                player = None
        voice_cfg["earcon_player"] = player
    return voice_cfg
# Blast-radius limits for a compromised/hostile hub (audit 3): a flood of exec_command frames must not
# fork-bomb this device, and an owner can make a device refuse remote shell entirely ("allow_exec": false
# in config.json keeps only the fixed devtools helper).
MAX_CONCURRENT_EXEC = 4
_EXEC_SLOTS: "asyncio.Semaphore | None" = None


def transport_warning(url: str) -> str | None:
    """A warning when the hub link is plaintext ws:// over a network that is not obviously encrypted.
    Loopback, Tailscale (100.64.0.0/10, *.ts.net: WireGuard) and wss:// are fine."""
    # SA-AUTH-13: ONE rule for every client, the shared hand-written parser (tests/data/hub_host_cases.json); never raises
    scheme, host = oauth_client.url_host(url)
    if scheme in ("wss", "https") or (scheme in ("ws", "http") and oauth_client.hub_host_is_private_path(host)):
        return None
    return (f"WARNING: {url} is plaintext ws://. The hub token and every command cross the network "
            "unencrypted; use Tailscale or a wss:// address (see docs/security/audit3-2026-11-19.md).")


class InsecureHubError(RuntimeError):
    """The hub link is plaintext ws:// over an untrusted network; never retried."""


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        print(f"Config not found: {CONFIG_PATH}\nCopy config.json.template -> config.json and fill in values.")
        sys.exit(1)
    return json.loads(CONFIG_PATH.read_text())


class HubUrlRefused(InsecureHubError, ConnectionError):
    """The configured hub url fails the endpoint policy. A config error, so `run` stops instead of retrying."""


def _resolve_hub_url(config: dict, auth=None) -> str:
    """Legacy `hub_url` is used as-is; `hub_urls` goes through the endpoint ladder (policy + hub_id pin)."""
    import endpoints
    if not config.get("hub_urls"):
        legacy = config.get("hub_url", "ws://localhost:7865/ws")
        why = endpoints.check_policy(legacy, legacy=True)  # no public hosts, even for the legacy single url
        if why:
            raise HubUrlRefused(f"hub_url refused ({why}): the hub must be on localhost, a private network or Tailscale")
        return legacy
    if auth is not None:  # paired device: its own revocable proof key, never the owner token
        proof_key, key_id = auth.proof()
        probe = endpoints.http_probe_factory(auth.access_token(), proof_key=proof_key, key_id=key_id)
    else:
        probe = endpoints.http_probe_factory(config.get("hub_token") or config.get("token", ""))
    url, refused = endpoints.choose(config, probe, config.get("_sticky_url"))
    for u, why in refused.items():
        print(f"IRIS endpoint {u} refused: {why}")
    if not url:
        raise ConnectionError("no hub endpoint passed the probe")
    config["_sticky_url"] = url
    return url


def agent_url_from(hub_url: str) -> str:
    # ws://host:port/ws -> ws://host:port/ws/agent
    stripped = hub_url.rstrip("/")
    return stripped + "/agent" if stripped.endswith("/ws") else hub_url


MAX_OUTPUT_BYTES = 64 * 1024  # per stream; the rest is drained and discarded
HARD_TIMEOUT_SECONDS = 30
_KILL_GRACE_SECONDS = 2


def _kill_tree(proc: "asyncio.subprocess.Process") -> None:
    """Kill the process AND all of its descendants (cmd.exe -> python -> ...)."""
    pid = proc.pid
    if sys.platform == "win32":
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as e:
            print(f"taskkill failed for pid {pid}: {e}")
    else:
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError as e:
            print(f"killpg failed for pid {pid}: {e}")
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass  # already gone


async def _read_capped(stream, limit: int) -> bytes:
    """Read a pipe to EOF, keeping at most ``limit`` bytes."""
    buf = bytearray()
    while True:
        chunk = await stream.read(8192)
        if not chunk:
            return bytes(buf)
        if len(buf) < limit:
            buf.extend(chunk[: limit - len(buf)])


def _decode(data: bytes) -> str:
    return data.decode(locale.getpreferredencoding(False) or "utf-8", errors="replace")


def _partial(task) -> str:
    if task.done() and not task.cancelled() and task.exception() is None:
        return _decode(task.result())
    return ""


async def run_command(command: str, timeout: float) -> dict:
    """Run a shell command without blocking the event loop.

    Enforces ``timeout`` by killing the whole process tree (shell + any
    grandchildren holding the pipes open) and returns a timeout result at
    about that time. Output per stream is capped at MAX_OUTPUT_BYTES.
    """
    kwargs: dict = {}
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    try:
        proc = await asyncio.create_subprocess_shell(
            command, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **kwargs)
    except Exception as e:
        return {"ok": False, "error": str(e), "stdout": "", "stderr": "", "returncode": -1}

    out_t = asyncio.ensure_future(_read_capped(proc.stdout, MAX_OUTPUT_BYTES))
    err_t = asyncio.ensure_future(_read_capped(proc.stderr, MAX_OUTPUT_BYTES))
    try:
        try:
            await asyncio.wait_for(asyncio.gather(out_t, err_t, proc.wait()), timeout)
        except asyncio.TimeoutError:
            _kill_tree(proc)
            await asyncio.wait([out_t, err_t], timeout=_KILL_GRACE_SECONDS)
            return {"ok": False, "error": f"timed out after {timeout:g}s",
                    "stdout": _partial(out_t), "stderr": _partial(err_t), "returncode": -1}
        return {"ok": True, "stdout": _decode(out_t.result()), "stderr": _decode(err_t.result()),
                "returncode": proc.returncode}
    except asyncio.CancelledError:
        _kill_tree(proc)  # connection dropped mid-command: don't leave it running
        raise
    except Exception as e:
        _kill_tree(proc)
        return {"ok": False, "error": str(e), "stdout": "", "stderr": "", "returncode": -1}
    finally:
        for t in (out_t, err_t):
            if not t.done():
                t.cancel()


HELPER_PATH = Path(__file__).with_name("devtools_helper.py")
HELPER_TIMEOUT_SECONDS = 20


async def run_devtool(argv) -> dict:
    """Run the fixed devtools helper with a validated argv (NO shell involved).

    The helper re-validates the argv itself; here we only check the shape so a
    malformed message can't reach subprocess creation.
    """
    if (not isinstance(argv, list) or not argv or len(argv) > 6
            or not all(isinstance(a, str) and len(a) <= 2100 and "\x00" not in a for a in argv)):
        return {"ok": False, "error": "devtool argv must be a short list of strings"}
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(HELPER_PATH), *argv, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except Exception as e:  # noqa: BLE001 - report, never crash the agent
        return {"ok": False, "error": f"could not start devtools helper: {e}"}
    try:
        out, err = await asyncio.wait_for(proc.communicate(), HELPER_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        _kill_tree(proc)
        return {"ok": False, "error": f"devtools helper timed out after {HELPER_TIMEOUT_SECONDS}s"}
    try:
        data = json.loads(_decode(out).strip().splitlines()[-1])
        if isinstance(data, dict):
            return data
    except (ValueError, IndexError):
        pass
    return {"ok": False, "error": "devtools helper gave no result: " + _decode(err).strip()[:300]}


async def handle_devtool(ws, msg: dict) -> None:
    request_id = msg.get("request_id")
    if not isinstance(request_id, str):
        print(f"Ignoring malformed devtool message: {msg!r}")
        return
    print(f"Devtool (request_id={request_id}): {msg.get('argv')!r}")
    result = await run_devtool(msg.get("argv"))
    result["type"] = "exec_result"
    result["request_id"] = request_id
    try:
        await ws.send(json.dumps(result))
    except websockets.ConnectionClosed as e:
        print(f"Could not send devtool result for request_id={request_id}: connection closed ({e})")


CALIBRATE_PATH = Path(__file__).resolve().parent.parent.parent / "voice" / "calibrate.py"


def voice_check_argv(seconds) -> list:
    """Fixed argv for the W3 voice check; only a clamped duration comes from the message."""
    s = seconds if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and 1 <= seconds <= 30 else 10
    return [sys.executable, str(CALIBRATE_PATH), "--json", "--seconds", str(int(s))]


async def run_voice_check(seconds) -> dict:
    """R2-12 W3: run voice/calibrate.py (mic level, noise floor, wake score). Returns numbers only, no audio."""
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "SystemRoot", "TEMP", "TMP", "USERPROFILE", "KERAS_BACKEND")}
    try:
        proc = await asyncio.create_subprocess_exec(
            *voice_check_argv(seconds), env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except Exception as e:  # noqa: BLE001 - report, never crash the agent
        return {"ok": False, "error": f"could not start voice check: {e}"}
    try:
        out, err = await asyncio.wait_for(proc.communicate(), 60)
    except asyncio.TimeoutError:
        _kill_tree(proc)
        return {"ok": False, "error": "voice check timed out"}
    try:
        data = json.loads(_decode(out).strip().splitlines()[-1])
        if isinstance(data, dict):
            return data
    except (ValueError, IndexError):
        pass
    return {"ok": False, "error": "voice check gave no result: " + _decode(err).strip()[:300]}


async def handle_voice_check(ws, msg: dict) -> None:
    request_id = msg.get("request_id")
    if not isinstance(request_id, str):
        print(f"Ignoring malformed voice_check message: {msg!r}")
        return
    result = await run_voice_check(msg.get("seconds"))
    result["type"] = "exec_result"
    result["request_id"] = request_id
    try:
        await ws.send(json.dumps(result))
    except websockets.ConnectionClosed as e:
        print(f"Could not send voice check for request_id={request_id}: connection closed ({e})")


async def handle_health_report(ws, msg: dict) -> None:
    """R2-09 D1: read-only machine health snapshot (fixed probes, see sys_health.ARGV)."""
    request_id = msg.get("request_id")
    if not isinstance(request_id, str):
        print(f"Ignoring malformed health_report message: {msg!r}")
        return
    try:
        result = await asyncio.to_thread(sys_health.collect)
    except Exception as e:  # noqa: BLE001 - report, never crash the agent
        result = {"ok": False, "error": f"health report failed: {e}"}
    result["type"] = "exec_result"
    result["request_id"] = request_id
    try:
        await ws.send(json.dumps(result))
    except websockets.ConnectionClosed as e:
        print(f"Could not send health report for request_id={request_id}: connection closed ({e})")


_HANDOFF: "handoff_recv.Receiver | None" = None


async def handle_handoff(msg: dict) -> None:
    """R2-01 H3: an accepted handoff (links, app names, files) from the hub; see handoff_recv.py for the safety rules."""
    global _HANDOFF
    if _HANDOFF is None:
        _HANDOFF = handoff_recv.Receiver(open_url=lambda url: run_devtool(["open_url", url]))
    result = await _HANDOFF.handle(msg)
    if result is not None:
        print(f"Handoff: {json.dumps(result, default=str)[:300]}")


async def handle_message(ws, raw: str, config: dict | None = None) -> None:
    """Parse and act on one inbound message.

    Never raises: a malformed message (bad JSON, wrong type, missing fields)
    is logged and ignored instead of crashing the connection, since the hub
    is the only thing dispatching work here and a single bad message
    shouldn't take the agent down.
    """
    try:
        msg = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"Ignoring malformed message (invalid JSON): {e}")
        return

    if not isinstance(msg, dict):
        print(f"Ignoring malformed message (expected a JSON object): {raw!r}")
        return

    if msg.get("type") == "devtool":
        await handle_devtool(ws, msg)
        return
    if msg.get("type") == "health_report":
        await handle_health_report(ws, msg)
        return
    if msg.get("type") == "voice_check":
        await handle_voice_check(ws, msg)
        return
    if isinstance(msg.get("type"), str) and msg["type"].startswith("handoff_"):
        await handle_handoff(msg)
        return
    if msg.get("type") != "exec_command":
        return

    command = msg.get("command")
    request_id = msg.get("request_id")
    if not isinstance(command, str) or not isinstance(request_id, str):
        print(f"Ignoring malformed exec_command (missing/invalid command or request_id): {msg!r}")
        return
    if config is not None and config.get("allow_exec") is False:
        print(f"Refusing exec_command (request_id={request_id}): allow_exec is false on this device")
        await _send_result(ws, {"ok": False, "error": "this device does not accept remote commands "
                                "(allow_exec is false in its config)", "request_id": request_id})
        return

    timeout = msg.get("timeout", 30)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
        timeout = 30
    # Match the hub's own cap (hub/tools/shell.py:execute) so a large or
    # buggy timeout value can't block this agent's single-task event loop
    # for longer than the rest of the codebase ever allows a command to run.
    timeout = min(timeout, HARD_TIMEOUT_SECONDS)

    print(f"Executing (request_id={request_id}): {command!r}")
    global _EXEC_SLOTS
    if _EXEC_SLOTS is None:
        _EXEC_SLOTS = asyncio.Semaphore(MAX_CONCURRENT_EXEC)
    async with _EXEC_SLOTS:
        result = await run_command(command, timeout)
    result["type"] = "exec_result"
    result["request_id"] = request_id

    try:
        await ws.send(json.dumps(result))
    except websockets.ConnectionClosed as e:
        # The hub connection dropped between finishing the command and
        # sending the result back. Nothing to do but log it — the outer
        # reconnect loop will re-establish the connection and the hub's own
        # pending-request timeout handles the lost reply on its side.
        print(f"Could not send result for request_id={request_id}: connection closed ({e})")


async def _send_result(ws, result: dict) -> None:
    result["type"] = "exec_result"
    try:
        await ws.send(json.dumps(result))
    except websockets.ConnectionClosed as e:
        print(f"Could not send result: connection closed ({e})")


async def run_once(config: dict, auth=None) -> None:
    """Connect, register, and serve exec_command requests until disconnected."""
    url = agent_url_from(await asyncio.to_thread(_resolve_hub_url, config, auth))
    device_id = socket.gethostname()
    device_name = config.get("device_name")
    print(f"IRIS agent ({device_id}) connecting to {url}")
    warn = transport_warning(url)
    if warn:
        if not config.get("allow_insecure_hub"):
            raise InsecureHubError(warn + ' Refusing to connect; set "allow_insecure_hub": true in config.json to override.')
        print(warn)

    async with websockets.connect(url) as ws:
        # First frame must authenticate (see hub/auth.py). Harmless in dev mode.
        # OAuth installs authenticate with a short-lived access token (refreshed silently);
        # a static hub_token keeps working unchanged.
        token = (await auth.aaccess_token()) if auth is not None else config.get("hub_token")
        if token:
            await ws.send(json.dumps({"type": "auth", "token": token}))
        await ws.send(json.dumps({"type": "register", "device_id": device_id, "device_name": device_name}))
        print("Registered. Waiting for commands...")
        sensor_task = context_sensor.start_sensor(config, ws.send)
        source_tasks = [t for t in (file_watch.start_watch(config, ws.send),
                                    context_sensor.start_process_watch(config, ws.send)) if t is not None]
        renew_task = asyncio.ensure_future(_renew_token(ws, auth, token)) if auth is not None else None
        try:
            # Each message runs as its own task so a long command never
            # blocks the receive loop (and with it websocket keepalive pings).
            tasks: set = set()
            try:
                async for raw in ws:
                    t = asyncio.ensure_future(handle_message(ws, raw, config))
                    tasks.add(t)
                    t.add_done_callback(tasks.discard)
            finally:
                for t in list(tasks):
                    t.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            if sensor_task is not None:
                sensor_task.cancel()
            for t in source_tasks:
                t.cancel()
            if renew_task is not None:
                renew_task.cancel()


RENEW_CHECK_SECONDS = 60


async def _renew_token(ws, auth, current: str) -> None:
    """Send a fresh access token in-band before the current one expires, so the socket never drops."""
    while True:
        await asyncio.sleep(RENEW_CHECK_SECONDS)
        try:
            fresh = await auth.aaccess_token()
        except Exception as e:  # noqa: BLE001 - hub briefly unreachable: try again next tick
            print(f"Token renewal failed: {e}")
            continue
        if fresh != current:
            await ws.send(json.dumps({"type": "auth", "token": fresh}))
            current = fresh


async def run(config: dict) -> None:
    """Keep the agent connected for as long as the process runs.

    Nothing supervises this script, so a connection failure or drop must not
    be fatal: log it and retry after a fixed delay instead of exiting.
    """
    auth = oauth_client.from_config(config, "agent")
    while True:
        try:
            await run_once(config, auth) if auth is not None else await run_once(config)
        except InsecureHubError:
            raise
        except oauth_client.OAuthFlowError as e:
            print(f"Sign-in problem: {e}")
        except (websockets.ConnectionClosed, OSError) as e:
            print(f"Connection to hub lost/unavailable: {e}")
            if auth is not None and getattr(getattr(e, "rcvd", None), "code", None) == 4401:
                auth.invalidate()   # revoked or expired: the next connect refreshes (or re-pairs)
        except Exception as e:
            # Catch-all so an unexpected error (e.g. a hub protocol change)
            # degrades to "retry later" rather than killing the agent.
            print(f"Unexpected agent error: {e}")
        print(f"Reconnecting in {RECONNECT_DELAY_SECONDS}s...")
        await asyncio.sleep(RECONNECT_DELAY_SECONDS)


if __name__ == "__main__":
    try:
        cfg = {} if ("--pair" in sys.argv and not CONFIG_PATH.exists()) else load_config()
        if "--pair" in sys.argv:        # redeem the hub UI's "Pair a device" code (no approval step), then run
            def _arg(flag):
                return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv[:-1] else None
            oauth_client.pair_interactive(cfg, "agent", config_path=CONFIG_PATH, hub_url=_arg("--hub"), code=_arg("--code"),
                                          insecure="--insecure" in sys.argv)
        elif "--token-stdin" in sys.argv:  # the app paired this machine and handed over the agent grant on stdin (R4-03b)
            _hub = sys.argv[sys.argv.index("--hub-url") + 1] if "--hub-url" in sys.argv[:-1] else None
            if _hub:   # the app passes the hub address it paired with (not secret)
                cfg["hub_url"] = _hub
            oauth_client.adopt_credential_from_stdin(cfg.get("hub_url", "ws://localhost:7865/ws"), "agent")
            cfg["auth"] = "oauth"
            cfg.pop("hub_token", None)
        elif "--oauth" in sys.argv:       # pair this device now (prints a code), then run
            cfg["auth"] = "oauth"
            cfg.pop("hub_token", None)
            oauth_client.OAuthClient(cfg.get("hub_url", "ws://localhost:7865/ws"), "agent", cfg.get("device_name"), insecure=bool(cfg.get("allow_insecure_hub"))).access_token()
        asyncio.run(run(cfg))
    except KeyboardInterrupt:
        print("Agent stopped.")
    except InsecureHubError as e:
        print(e)
        sys.exit(2)
    except oauth_client.OAuthFlowError as e:
        print(f"Sign-in problem: {e}")
        sys.exit(1)
