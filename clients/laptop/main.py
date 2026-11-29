"""IRIS Desktop Client — runs on the GPU PC alongside the hub."""
import argparse
import os
import asyncio
import json
import unicodedata
import socket
import sys
import time
from pathlib import Path

import websockets

try:
    from . import oauth_client
except ImportError:  # run as a script: python clients/laptop/main.py
    import oauth_client

CONFIG_PATH = Path(__file__).parent / "config.json"
VOICE_CONFIG_PATH = Path(__file__).resolve().parent.parent.parent / "voice" / "config.json"
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        print(f"Config not found: {CONFIG_PATH}\nCopy config.json.template → config.json and fill in values.")
        sys.exit(1)
    return json.loads(CONFIG_PATH.read_text())


def apply_profile(config: dict, name: str | None) -> dict:
    """Overlay config["profiles"][name] (hub_url / hub_token) onto the top-level config.

    ``name`` defaults to $IRIS_PROFILE, then config["profile"]. An unknown name is an error
    rather than silently talking to another hub with the wrong token.
    """
    name = name or os.environ.get("IRIS_PROFILE") or config.get("profile")
    if not name:
        return config
    prof = (config.get("profiles") or {}).get(name)
    if not isinstance(prof, dict):
        raise SystemExit(f"Unknown profile {name!r}; define it under 'profiles' in config.json")
    out = dict(config)
    for key in ("hub_url", "hub_token"):
        if key in prof:
            out[key] = prof[key]
    out["profile"] = name
    return out


def load_voice_config(hub_url: str, hub_token: str = "") -> dict:
    """Load voice/config.json and inject the desktop hub_url."""
    cfg = json.loads(VOICE_CONFIG_PATH.read_text()) if VOICE_CONFIG_PATH.exists() else {}
    cfg["hub_url"] = hub_url
    cfg["hub_token"] = hub_token

    # Resolve model path relative to voice/ directory
    model_val = cfg.get("wake_word_model", "")
    if model_val:
        candidate = VOICE_CONFIG_PATH.parent / model_val
        if candidate.exists():
            cfg["wake_word_model"] = str(candidate)

    return cfg


# The confirmation prompt is the safety gate for risky hub actions, so what it
# shows must not be spoofable: same printable-ASCII allowlist as the GUI's
# sanitizeForDisplay (src/lib/util.js); everything else becomes a visible \u{XXXX}.
def sanitize_for_display(value) -> str:
    return "".join(
        ch if 0x20 <= ord(ch) <= 0x7E else "\\u{%04X}" % ord(ch)
        for ch in str(value)
    )


RESET = "\x1b[0m"  # emitted by the client itself, never derived from hub text
MAX_LINE = 1000    # hub text is hard-wrapped past this many columns
MAX_TOOL_NAME = 64


class StreamSanitizer:
    """Neutralise hub-originated text before it reaches the terminal.

    Strips whole ESC/CSI/OSC/DCS/APC/PM/SOS sequences (state is kept across
    chunks because tokens can split a sequence), drops every other C0/C1
    control char except \n and \t (so no \r overwrite, no BEL, no backspace),
    drops invisible format chars (bidi, zero-width), and indents every line
    after a newline by two spaces so hub text can never start at column 0 --
    that column is reserved for the client's own prompts. Over-long lines are
    wrapped at MAX_LINE.
    """

    def __init__(self):
        self.state = None  # None | esc | csi | str | str_esc
        self.col = 0

    def feed(self, text) -> str:
        out = []
        for ch in str(text):
            o = ord(ch)
            st = self.state
            if st == "esc":
                if ch == "[":
                    self.state = "csi"
                elif ch in "]PX^_":
                    self.state = "str"
                elif 0x20 <= o <= 0x2F:
                    pass  # intermediate bytes: stay in esc
                else:
                    self.state = None  # two-char sequence done
                continue
            if st == "csi":
                if 0x40 <= o <= 0x7E:
                    self.state = None
                continue
            if st == "str":
                if o in (0x07, 0x9C):
                    self.state = None
                elif o == 0x1B:
                    self.state = "str_esc"
                continue
            if st == "str_esc":
                self.state = None if ch == "\\" else "str"
                continue
            if o == 0x1B:
                self.state = "esc"
                continue
            if o == 0x9B:
                self.state = "csi"
                continue
            if o in (0x90, 0x98, 0x9D, 0x9E, 0x9F):
                self.state = "str"
                continue
            if ch == "\n":
                out.append("\n  ")
                self.col = 0
                continue
            if ch == "\t":
                out.append(" ")
                self.col += 1
                continue
            if o < 0x20 or 0x7F <= o <= 0x9F or unicodedata.category(ch) in ("Cf", "Cc", "Zl", "Zp"):
                continue
            if self.col >= MAX_LINE:
                out.append("\n  ")
                self.col = 0
            out.append(ch)
            self.col += 1
        return "".join(out)


def sanitize_text(text) -> str:
    """One-shot sanitize of a complete hub string (error text etc.)."""
    return StreamSanitizer().feed(text)


def safe_tool_name(name) -> str:
    return sanitize_for_display(str(name))[:MAX_TOOL_NAME]


def format_confirmation(msg: dict) -> str:
    risk = sanitize_for_display(msg.get("risk") or "unknown")
    lines = [f"\n[confirmation required - risk: {risk}]"]
    if msg.get("reason"):
        lines.append(f"  why:     {sanitize_for_display(msg['reason'])}")
    lines.append(f"  device:  {sanitize_for_display(msg.get('target_device') or 'this device')}")
    lines.append(f"  command: {sanitize_for_display(msg.get('command') or '')}")
    return "\n".join(lines)


def offers_task_scope(msg: dict) -> bool:
    scopes = msg.get("scopes")
    return isinstance(scopes, list) and "task" in scopes


def parse_answer(answer, msg: dict | None = None) -> tuple[bool, str]:
    """(approved, scope). Fail closed: only y/yes (once) or t/task (this task, and only
    when the hub offered it) approve; anything else, including a bare Enter, denies."""
    a = answer.strip().lower() if isinstance(answer, str) else ""
    if a in ("y", "yes"):
        return True, "once"
    if a in ("t", "task") and offers_task_scope(msg or {}):
        return True, "task"
    return False, "once"


def is_approval(answer) -> bool:
    """Fail closed: only an explicit 'y' / 'yes' approves; everything else denies."""
    return isinstance(answer, str) and answer.strip().lower() in ("y", "yes")


async def handle_confirmation(ws, msg: dict, ask=None) -> bool:
    """Show a confirm_required frame, prompt on stdin, send confirm_response."""
    request_id = msg.get("request_id")
    if "[truncated" in str(msg.get("command") or "") and "full request not shown" in str(msg.get("command")):
        # Never approve what was cut off before it reached us: deny without prompting.
        print(RESET + chr(10) + format_confirmation(msg), flush=True)
        print("[denied automatically: the request was truncated and cannot be reviewed in full]", flush=True)
        if isinstance(request_id, str):
            await ws.send(json.dumps({"type": "confirm_response", "request_id": request_id, "approved": False}))
        return False
    # Client-owned attribute reset + fresh lines: nothing streamed earlier can
    # recolor or visually blend into the confirmation block.
    print(RESET + "\n" + format_confirmation(msg), flush=True)
    if ask is None:
        loop = asyncio.get_running_loop()

        def ask():
            prompt = ("Allow? [y]es once / [t]his task / [N]o " if offers_task_scope(msg)
                      else "Allow? [y]es once / [N]o ")
            return loop.run_in_executor(None, input, prompt)
    try:
        answer = await ask()
    except (EOFError, OSError):
        answer = ""  # stdin closed: deny
    approved, scope = parse_answer(answer, msg)
    if isinstance(request_id, str):
        reply = {"type": "confirm_response", "request_id": request_id, "approved": approved}
        if scope == "task":
            reply["scope"] = "task"
        await ws.send(json.dumps(reply))
    print(("[approved for this task]" if scope == "task" else "[approved]") if approved else "[denied]",
          flush=True)
    return approved


async def run_text(config: dict) -> None:
    hub_url = config.get("hub_url", "ws://localhost:7865/ws")
    print(f"IRIS Desktop connecting to {hub_url}")

    auth = oauth_client.from_config(config, "client")  # None for the legacy hub_token path
    token = (await auth.aaccess_token()) if auth is not None else config.get("hub_token")
    try:
        await _run_text_session(hub_url, token, config)
    except websockets.exceptions.ConnectionClosed as exc:
        # hub dropped the socket (restart, keepalive timeout): clean exit, no traceback
        print(f"\n[disconnected from hub: {sanitize_text(str(exc))}]", flush=True)


async def _run_text_session(hub_url: str, token, config: dict) -> None:
    async with websockets.connect(hub_url) as ws:
        # First frame must authenticate (see hub/auth.py). Harmless in dev mode.
        if token:
            await ws.send(json.dumps({"type": "auth", "token": token}))
        await ws.send(json.dumps({
            "type": "register_device",
            "device_id": socket.gethostname(),
            "device_name": config.get("device_name"),
        }))
        print("Connected. Type a message (Ctrl+C to quit):")
        while True:
            try:
                text = await asyncio.get_event_loop().run_in_executor(None, input, "> ")
            except EOFError:  # piped input ended or Ctrl-D / Ctrl-Z
                return
            if not text.strip():
                continue
            t_send = time.perf_counter()
            await ws.send(json.dumps({"type": "message", "text": text}))
            first_token = True
            san = StreamSanitizer()

            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "confirm_required":
                    await handle_confirmation(ws, msg)
                elif msg.get("type") == "token":
                    if first_token:
                        print(f"[{(time.perf_counter() - t_send)*1000:.0f} ms] ", end="", flush=True)
                        first_token = False
                    print(san.feed(msg.get("text", "")), end="", flush=True)
                elif msg.get("type") == "tool_use":
                    print(f"\n[tool: {safe_tool_name(msg.get('tool'))}]", flush=True)
                elif msg.get("type") == "error":
                    print(f"\n[error: {sanitize_text(msg.get('text'))}]", flush=True)
                    break
                elif msg.get("type") == "done":
                    print(f"\n[total: {(time.perf_counter() - t_send)*1000:.0f} ms]")
                    break


def voice_unavailable(reason: str) -> str:
    return (f"Voice cannot start: {reason}\n"
            "Voice is optional; the hub and the app work without it, and so does text chat:\n"
            "    python clients/laptop/main.py\n"
            "To set voice up (docs/START-HERE.md, \"Wake word and voice\"):\n"
            "    python -m pip install -r voice/requirements.txt\n"
            "    python -m pip install --no-deps -r voice/requirements-moonshine.txt\n"
            "and put a wake-word model at voice/models/iris.onnx (docs/voice/wakeword.md).")


def run_voice(config: dict) -> None:
    # Ensure project root is importable
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))

    try:
        from voice.pipeline import Pipeline, WakeModelNotFoundError
    except ImportError as exc:
        raise SystemExit(voice_unavailable(f"a voice package is missing ({exc.name})")) from None
    voice_cfg = load_voice_config(config["hub_url"], config.get("hub_token", ""))
    from voice import hub_auth   # R4-03c: voice signs in with its own grant; the shared token is the fallback
    auth = hub_auth.resolve(voice_cfg)
    auth.announce()
    auth.apply(voice_cfg)
    try:
        import agent as device_agent
    except ImportError:  # imported as a package
        from . import agent as device_agent
    device_agent.wire_voice_seams(voice_cfg)   # idle-time report for wake arbitration + earcon speaker
    try:
        Pipeline(voice_cfg).run()
    except WakeModelNotFoundError as exc:
        raise SystemExit(voice_unavailable(str(exc))) from None
    except ImportError as exc:  # openwakeword and friends are imported when the pipeline starts
        raise SystemExit(voice_unavailable(f"a voice package is missing ({exc.name})")) from None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="IRIS Desktop Client")
    parser.add_argument("--voice", action="store_true", help="Run voice pipeline (wake word + mic)")
    parser.add_argument("--oauth", action="store_true",
                        help="pair this device with the hub via the device-code flow (no shared token)")
    parser.add_argument("--pair", action="store_true",
                        help="pair with the hub using the code from Settings > Devices & access > Pair a device")
    parser.add_argument("--code", help="with --pair: the code (or pasted QR payload) instead of being asked")
    parser.add_argument("--insecure", action="store_true",
                        help="with --pair: allow plaintext ws:// to an address that is not loopback/Tailscale (not recommended)")
    parser.add_argument("--hub", help="with --pair: the hub address instead of being asked")
    parser.add_argument("--with-helpers", action="store_true",
                        help="with --pair: the same code also gives this PC's device agent and voice their own credentials")
    parser.add_argument("--profile", help="named hub profile from config.json (e.g. production, staging)")
    args = parser.parse_args()

    try:
        config = apply_profile({} if (args.pair and not CONFIG_PATH.exists()) else load_config(), args.profile)
        if args.pair:
            oauth_client.pair_interactive(config, "client", config_path=CONFIG_PATH, hub_url=args.hub, code=args.code,
                                       insecure=args.insecure, also_agent=args.with_helpers, also_voice=args.with_helpers)
        elif args.oauth:
            config["auth"] = "oauth"
            config.pop("hub_token", None)
            oauth_client.OAuthClient(config.get("hub_url", "ws://localhost:7865/ws"), "client", insecure=bool(config.get("allow_insecure_hub")), device_name=
                                     config.get("device_name"), open_browser=True).access_token()

        if args.voice:
            run_voice(config)
        else:
            asyncio.run(run_text(config))
    except oauth_client.OAuthFlowError as e:
        print(f"Sign-in problem: {e}")
        sys.exit(1)
