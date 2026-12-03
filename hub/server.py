"""IRIS Hub — FastAPI + WebSocket server."""
import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

from hub import paths as _paths

_paths.load_env_file()

from hub import bootstrap as _bootstrap

_bootstrap.run_at_startup()  # first run: generate + persist IRIS_TOKEN before auth/CORS are configured (no-op if set)

from fastapi import Depends, FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from hub import backup as _backup
from hub import hub_id as _hub_id
from hub import safe_mode
from hub import version as _version
from hub import ollama_health
from hub import voice_arbiter
from hub import speculate
from hub import api_auth, auth, brain, conversation, devices, diag, events, logs, memory, models, pending_confirmations, presence_key, scheduler, settings
from hub.agent import repair as repair_mod, runner, triage
from hub.autonomy import api as autonomy_api, runtime as autonomy_runtime, ws as autonomy_ws, wiring as autonomy_wiring
from hub.api_agent import router as agent_router
from hub.api_edge import device_router as edge_device_router, owner_router as edge_owner_router
from hub.api_logs import router as logs_router
from hub.api_traces import router as traces_router
from hub.api_privacy import router as privacy_router
from hub.api_scenes import router as scenes_router
from hub.api_skills import router as skills_router
from hub.api_study import router as study_router
from hub.api_lexicon import router as lexicon_router
from hub.api_receipts import router as receipts_router
from hub.api_summary import router as summary_router
from hub.api_today import router as today_router
from hub.api_capture import router as capture_router
from hub.api_mail import router as mail_router
from hub import handoff_ws
from hub import webapp
from hub.api_setup import router as setup_router
from hub.api_version import router as version_router
from hub import labs
from hub.api_identity import router as identity_router
from hub.api_livecams import router as livecams_router
from hub.api_live_ingest import router as live_ingest_router
from hub.api_machine_health import router as machine_health_router
from hub.api_backups import router as backups_router
from hub.forge import api as forge_api
from hub.api_health import router as health_router
from hub.api_proactive import router as proactive_router
from hub.api_memory_upkeep import router as upkeep_router
from hub.api_semantic import router as semantic_router
from hub.oauth import store as oauth_store
from hub.oauth.routes import api_router as oauth_api_router, public_router as oauth_public_router
from hub.api_mcp import router as mcp_router
from hub.api_connectors import router as connectors_router
from hub.connectors.registry import registry as connector_registry
from hub.mcp.manager import manager as mcp_manager
from hub.proactive import engine as proactive_engine
from hub import r3_wiring
from hub.tools import ask_user, remote_exec
from hub.tools.system_info import get_system_info

_STATIC = Path(__file__).parent / "static"

# Session activity tracking: session_id -> {"ws": WebSocket, "turn_count": int, "last_message_at": datetime, "checkin_sent": bool, "tier2_sent": bool}
_active_sessions: dict = {}

# Queue sentinel the /ws reader task posts when the socket closes. A private
# object rather than a {"type": ...} dict, so a client can't forge it.
_DISCONNECT = object()

_LOOPBACK_HOSTS = ("127.0.0.1", "::1")

# Inbound size limits (BUG-5). A chat `message` text above 64 KB is refused with
# an error frame; any frame above 256 KB is refused before it is even parsed.
MAX_MESSAGE_TEXT_CHARS = 64 * 1024
MAX_FRAME_CHARS = 256 * 1024


def _is_loopback(ws: WebSocket) -> bool:
    """True if the peer address is loopback, or equals the hub's own
    currently-configured HUB_HOST or one of the bound addresses (``net_bind.bound_hosts``).

    (Historical note, single-host era: uvicorn binds to exactly one host. If HUB_HOST is set to a non-loopback
    address (e.g. the hub's Tailscale IP, so remote devices can reach it),
    the hub stops listening on 127.0.0.1/::1 entirely — so a client on the
    hub machine itself has to reconnect via that same address instead of
    localhost. Its peer address is then HUB_HOST's value, not loopback, but
    it's still physically the same machine, so it must still be recognized
    as local (e.g. to claim the hub's own device_id). This does NOT treat
    every device on the tailnet as local — only a peer address that matches
    the hub's own bind address exactly.)
    """
    if ws.client is None:
        return False
    host = ws.client.host
    if host in _LOOPBACK_HOSTS:
        return True
    # R4-01: the hub can listen on several addresses (loopback + its Tailscale address); a peer whose address is one of
    # the hub's own bound addresses is this machine talking to itself.
    from hub import net_bind
    if host.lower() in net_bind.bound_hosts():
        return True
    configured_host = os.environ.get("HUB_HOST", "127.0.0.1")
    return host == configured_host


def _track(conv: "conversation.Conversation", session_id: str | None = None) -> None:
    """Register a conversation in the silence-monitor table (one entry per session)."""
    sid = session_id or conv.session_id
    if sid not in _active_sessions:
        _active_sessions[sid] = {
            "ws": conv.fan,
            "turn_count": conv.turn_count,
            "last_message_at": datetime.now(timezone.utc),
            "checkin_sent": False,
            "tier2_sent": False,
        }


async def _apply_hello(ws: WebSocket, resume: str | None, *, isolated: bool = False,
                       label: str | None = None) -> None:
    """Handle ``{"type":"hello","resume":"<session_id>|new"}`` and the initial attach.
    Switches ``ws`` to the chosen conversation and sends it the ``conversation`` frame.

    ``isolated`` (+ ``resume":"new"``) puts the socket on a private LIVE-TEST thread instead, leaving the
    owner's shared live conversation and its sockets untouched (scripts/live_devices_check.py)."""
    if isolated and resume == "new":
        before = conversation.get(ws)
        before_sid = before.session_id if before is not None else None
        conv = conversation.attach_isolated(ws, None, label)
        _track(conv)
        if before_sid is not None and before_sid != conv.session_id and conversation._live.get(before_sid) is None:
            _active_sessions.pop(before_sid, None)
        await ws.send_json({**conversation.snapshot(conv, False), "isolated": True, "hub_id": _hub_id.get_hub_id()})
        return
    cur = conversation.get(ws)
    if resume is None and cur is not None:
        # Plain hello: stay on the auto-attached conversation, just report it.
        await ws.send_json({**conversation.snapshot(cur, cur.turn_count > 0), "hub_id": _hub_id.get_hub_id()})
        return
    if cur is not None and cur.busy_device is not None:
        await ws.send_json(conversation.announce_busy(cur))
        return
    name = cur.sockets.get(ws) if cur is not None else None
    before = cur.session_id if cur is not None else None
    conv, resumed = conversation.attach(ws, name, resume)
    _track(conv)
    if before is not None and before != conv.session_id:
        old = _active_sessions.get(before)
        if old is not None and conversation._live.get(before) is None:
            _active_sessions.pop(before, None)  # nobody left on the old thread
    if conv.retired and resume == "new":
        if memory.get_session(conv.retired):
            asyncio.create_task(brain._write_session_summary(conv.retired))
        _active_sessions.pop(conv.retired, None)
        conv.retired = None
        await conv.broadcast(conversation.snapshot(conv, False))
    else:
        await ws.send_json({**conversation.snapshot(conv, resumed), "hub_id": _hub_id.get_hub_id()})


async def _silence_monitor() -> None:
    """Monitor silence in active sessions and send check-ins or close."""
    while True:
        await asyncio.sleep(30)
        try:
            # Use list() for safe iteration during potential modifications
            for session_id, info in list(_active_sessions.items()):
                ws = info.get("ws")
                if not ws:
                    continue

                now = datetime.now(timezone.utc)
                if info.get("inflight"):
                    # A turn/task is running: the user is waiting for IRIS, not silent.
                    # Keep the silence clock at zero so no check-in / tier-2 / close fires
                    # (and no `done` is sent) while work is still in progress (BUG-21).
                    info["last_message_at"] = now
                    continue
                last_msg_time = info.get("last_message_at")
                if not last_msg_time:
                    continue

                elapsed = (now - last_msg_time).total_seconds()

                # 3 min: send check-in
                # (voice conversations only: in a text chat the canned line was appended to her last reply, unseparated)
                if elapsed >= 180 and not info.get("checkin_sent"):
                    try:
                        if info.get("voice"):
                            await ws.send_json({
                                "type": "token",
                                "text": "Still with you boss — take your time."
                            })
                            await ws.send_json({"type": "done"})
                        info["checkin_sent"] = True
                    except Exception:
                        pass

                # 10 min: send tier-2 message and mark warm
                if elapsed >= 600 and not info.get("tier2_sent"):
                    try:
                        if info.get("voice"):
                            await ws.send_json({
                                "type": "token",
                                "text": "I'll be here when you're ready — just say IRIS."
                            })
                            await ws.send_json({"type": "done"})
                        info["tier2_sent"] = True
                        memory.set_session_warm(session_id)
                    except Exception:
                        pass

                # 30 min (or the conversation resume window, if longer): close session
                if elapsed >= 1800 and elapsed >= max(1800, conversation.resume_window_s()):
                    try:
                        asyncio.create_task(brain.close_session_externally(session_id, ws))
                    except Exception:
                        pass
                    _active_sessions.pop(session_id, None)
                    conv = conversation._live.get(session_id)
                    if conv is not None:
                        _track(conv, conversation.rotate(conv))
                        await conv.broadcast(conversation.snapshot(conv, False))
        except Exception:
            pass


async def _warm_models() -> None:
    """Load role models into VRAM in the background (the cold-start fix) —
    startup must not wait on a multi-second model load."""
    try:
        status = await models.warm()
        print(f"[models] warm: {status}", flush=True)
    except Exception as e:
        print(f"[models] warm failed: {e}", flush=True)


def _device_idle_map() -> dict[str, float]:
    """device_id -> seconds since physical input, for devices with a live chat socket and a context report."""
    now, out = time.time(), {}
    for dev in (d["device_id"] for d in devices.list_connected()):
        if devices.get_chat_ws(dev) is None:
            continue
        idle = pending_confirmations.idle_seconds(proactive_engine.context_store.get(dev), now)
        if idle is not None:
            out[dev] = idle
    return out


async def _route_confirmation(ws, request: dict) -> None:
    """R3-02a: send a confirm_required card to the freshest-input device (and still to the originating one).
    Registers who may answer (target + origin only); an unregistered origin socket keeps the legacy path."""
    origin = devices.get_device_id_for_chat_ws(ws)
    if origin is None:
        await ws.send_json(request)
        return
    target = pending_confirmations.pick_target(_device_idle_map(), origin)
    pending_confirmations.register(request["request_id"], origin, target)
    target_ws = devices.get_chat_ws(target) if target != origin else None
    if target_ws is not None:
        try:
            await target_ws.send_json({**request, "approver_device": target})
        except Exception as exc:  # noqa: BLE001 - origin still gets the card below
            logs.event("confirm.route_failed", device=target, error=str(exc)[:120])
    await ws.send_json({**request, "approver_device": target})


def _card_route() -> tuple[str | None, str | None]:
    """Who may answer an unattended task's approval card: the hub's own device and the freshest-input device."""
    origin = devices.get_hub_device_id()
    writers = [d["device_id"] for d in devices.list_connected() if _is_writer_device(d["device_id"])]
    if not writers:
        return None, None       # nobody entitled is connected: an unrouted card, answerable by ANY writer socket that appears
    idle = {d: i for d, i in _device_idle_map().items() if d in writers}
    return origin, pending_confirmations.pick_target(idle, writers[0])


def _spawn_partial(ws, data: dict, tasks: set) -> None:
    """R3-11b: run the speculator for one ``partial`` frame as its own task (bounded, never raises into the reader)."""
    if os.environ.get("IRIS_SPECULATE", "1") == "0" or len(tasks) > 8:
        return
    conv = conversation.get(ws)
    session_id = conv.session_id if conv is not None else None
    device = devices.get_device_id_for_chat_ws(ws)

    async def _dispatch(tool: str, args: dict) -> str:
        from hub.tools import registry
        return await registry._async_dispatch(tool, args, None, device)

    async def _resident() -> bool:
        model = models.get("agent")
        return bool(model) and model in await models.resident_models()

    def _intent(text: str) -> bool:
        return bool(repair_mod.match(text) or repair_mod.receipt_intent(text) or repair_mod.why_intent(text)
                    or repair_mod.scene_trigger(text) or repair_mod.handoff_trigger(text))

    async def _go() -> None:
        from hub.agent import taint
        from hub.tools import registry
        await speculate.SPEC.on_partial(
            id(ws), data, device=device,
            tainted=session_id is None or taint.peek(session_id),   # unknown session: fail closed
            light=models.courtesy_light(), dispatch=_dispatch, agent_resident=_resident,
            gpu_idle=_gpu_idle, preload=lambda: models.warm(("agent",)),
            tool_exists=lambda t: t in {d["function"]["name"] for d in registry.active_tool_definitions()},
            deterministic_intent=_intent)

    task = asyncio.create_task(_go())
    tasks.add(task)
    task.add_done_callback(tasks.discard)


def _gpu_idle() -> bool:
    """No agent-role model call in flight (the same signal that lets low-stakes calls run beside the agent)."""
    return models._idle_event().is_set()


def _nobody_here() -> bool:
    return all(i >= pending_confirmations.PRESENT_WITHIN_S for i in _device_idle_map().values())


@asynccontextmanager
async def lifespan(app: FastAPI):
    _problem = _paths.isolated_port_problem()
    if _problem:  # also covers `uvicorn hub.server:app` started without `python -m hub`
        raise RuntimeError(_problem)
    from hub import move as _move
    _move.refuse_if_moved()  # an exported (moved) hub must not serve; nothing is deleted
    _bootstrap.run_at_startup()  # first run: generate + persist IRIS_TOKEN in the hub env file (no-op if set)
    pending_confirmations.set_router(_route_confirmation, _nobody_here)
    pending_confirmations.set_card_route(_card_route)
    auth.validate_token_config()  # refuse to start with a weak IRIS_TOKEN
    _paths.lock_down_data_dir()
    logs.setup_logging()  # rotating hub.log; idempotent
    logging.getLogger("iris.auth").info(auth.token_source_line())  # source + length only, never the value
    memory.init_db()
    if _paths.is_production():
        _backup.daily_backup()  # keeps the newest 7; never raises
    devices.register_hub_self()
    from hub.oauth import webpair as _webpair
    if (_w := _webpair.startup_warning()):
        logging.getLogger("iris.oauth").warning(_w)
    asyncio.create_task(_silence_monitor())
    asyncio.create_task(_warm_models())
    r3_wiring.start()  # R3-03: GPU courtesy monitor (IRIS_GPU_COURTESY=0 turns it off)
    hub_rt = autonomy_runtime.build_runtime(proactive=proactive_engine.runtime).install()
    runtime_on = proactive_engine.enabled_by_env() and not safe_mode.skips("proactive")
    try:
        await hub_rt.start(proactive=runtime_on)  # scheduler loop + autonomy components + proactive
    except Exception as e:  # these layers are optional; never block startup
        print(f"[autonomy] failed to start: {e}", flush=True)
    try:
        if not safe_mode.skips("mcp"):
            await mcp_manager.start()  # connects in the background; never blocks startup
    except Exception as e:  # noqa: BLE001 - MCP is optional
        print(f"[mcp] failed to start: {e}", flush=True)
    try:
        await connector_registry.start()  # discovery, credential migration, status cache; never blocks startup
    except Exception as e:  # noqa: BLE001 - connectors are optional
        print(f"[connectors] failed to start: {e}", flush=True)
    try:
        from hub.research import wiring as research_wiring
        research_wiring.install()  # real retriever (Tavily via web_search/web_fetch) behind the subject gate; never raises
    except Exception as e:  # noqa: BLE001 - research is optional
        print(f"[research] not installed: {e}", flush=True)
    try:
        from hub.livecams import watch as live_watch
        live_watch.MANAGER.ensure_hooked()  # kill switch stops live watches; they are in memory only (a restart ends them)
    except Exception as e:  # noqa: BLE001 - live ingest is optional and OFF by default
        print(f"[live-ingest] kill-switch hook not installed: {e}", flush=True)
    try:
        from hub import memory_upkeep as _mem_upkeep
        _mem_upkeep.ensure_started()  # ME-04: idles until memory_upkeep_enabled (default off)
    except Exception as e:  # noqa: BLE001 - optional maintenance
        print(f"[memory-upkeep] not started: {e}", flush=True)
    try:
        from hub.forge import runtime as forge_runtime
        await forge_runtime.startup()  # only when Labs + forge are on right now; otherwise wired lazily at first use
    except Exception as e:  # noqa: BLE001 - the forge is optional
        print(f"[forge] not wired: {e}", flush=True)
    yield
    try:
        from hub import memory_upkeep as _mem_upkeep
        _mem_upkeep.stop_background()  # ME-04: end the upkeep thread (no-op when it never started)
    except Exception as e:  # noqa: BLE001 - shutdown must continue
        print(f"[memory-upkeep] shutdown error: {e}", flush=True)
    try:
        from hub.semantic import backfill as _sem_backfill
        _sem_backfill.stop_background()  # ME-01: end the embedding thread (no-op when it never started)
    except Exception as e:  # noqa: BLE001 - shutdown must continue
        print(f"[semantic] shutdown error: {e}", flush=True)
    try:
        from hub.forge import runtime as forge_runtime
        await forge_runtime.shutdown()
    except Exception as e:  # noqa: BLE001
        print(f"[forge] shutdown error: {e}", flush=True)
    try:
        from hub.livecams import watch as live_watch
        live_watch.MANAGER.reset()
    except Exception as e:  # noqa: BLE001
        print(f"[live-ingest] shutdown error: {e}", flush=True)
    try:
        await connector_registry.stop()
    except Exception as e:  # noqa: BLE001
        print(f"[connectors] shutdown error: {e}", flush=True)
    try:
        await mcp_manager.stop()
    except Exception as e:  # noqa: BLE001
        print(f"[mcp] shutdown error: {e}", flush=True)
    r3_wiring.stop()
    await hub_rt.stop()
    hub_rt.uninstall()


# SA-AUTH-06: no unauthenticated route map (/openapi.json, /docs, /redoc); app.openapi() stays available in-process for tests/tools
app = FastAPI(title="IRIS Hub", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

app.add_middleware(
    CORSMiddleware,
    # production: no dev-server (Vite :5173) origins
    allow_origins=[o for o in auth.allowed_origins() if not (_paths.is_production() and o.endswith(":5173"))],
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)

# Every /api/* route must carry this (tests/test_auth.py enforces it).
_API_AUTH = [Depends(auth.require_api_auth)]

if _STATIC.exists():
    app.mount("/static", StaticFiles(directory=str(_STATIC)), name="static")

webapp.mount(app)  # the built client at /app/ (installable PWA); no-op without a build

app.include_router(agent_router, dependencies=_API_AUTH)
app.include_router(edge_owner_router, dependencies=_API_AUTH)  # /api/edge/*: owner views; mutations add the writer check
app.include_router(edge_device_router)  # /edge/v1/*: the per-device edge grant is the credential (require_edge_device)
app.include_router(proactive_router, dependencies=_API_AUTH)
app.include_router(upkeep_router, dependencies=_API_AUTH)  # ME-04: read-only /api/memory/upkeep/status
app.include_router(semantic_router, dependencies=_API_AUTH)  # ME-01: read-only /api/semantic/status
app.include_router(logs_router, dependencies=_API_AUTH)
app.include_router(traces_router, dependencies=_API_AUTH)
app.include_router(privacy_router, dependencies=_API_AUTH)
app.include_router(scenes_router, dependencies=_API_AUTH)
app.include_router(skills_router, dependencies=_API_AUTH)
app.include_router(study_router, dependencies=_API_AUTH)
app.include_router(lexicon_router, dependencies=_API_AUTH)
app.include_router(receipts_router, dependencies=_API_AUTH)
app.include_router(summary_router, dependencies=_API_AUTH)
app.include_router(today_router, dependencies=_API_AUTH)
app.include_router(capture_router, dependencies=_API_AUTH)
app.include_router(mail_router, dependencies=_API_AUTH)
app.include_router(setup_router, dependencies=_API_AUTH)
app.include_router(version_router, dependencies=_API_AUTH)
app.include_router(health_router, dependencies=_API_AUTH)  # R4-05b: read-only summary for the status dot
app.include_router(backups_router, dependencies=_API_AUTH)  # V1-15: list + restore (owner, typed confirm, supervisor does it)
app.include_router(labs.router, dependencies=_API_AUTH)  # GET /api/labs: the manifest the app mirrors
labs.install(app)  # V1-01: labs REST prefixes 404 while the switch is off
app.include_router(identity_router)  # unauthenticated challenge: proves hub identity before a client sends its token
app.include_router(livecams_router, dependencies=_API_AUTH)
app.include_router(live_ingest_router, dependencies=_API_AUTH)
app.include_router(machine_health_router, dependencies=_API_AUTH)
app.include_router(oauth_public_router)  # /oauth/* (device flow + approval page): credential is in the request
app.include_router(oauth_api_router, dependencies=_API_AUTH)  # /api/oauth/*: admin routes add require_admin_auth
app.include_router(mcp_router, dependencies=_API_AUTH)
app.include_router(connectors_router, dependencies=_API_AUTH)
app.include_router(autonomy_api.router, dependencies=_API_AUTH)
app.include_router(forge_api.router, dependencies=_API_AUTH)  # F4-c: /api/forge; 404 unless Labs tool_forge + forge.enabled() (labs gate + route dep)

_connected_clients: set[WebSocket] = set()


@app.get("/")
async def index() -> HTMLResponse:
    html_path = _STATIC / "index.html"
    if not html_path.exists():
        return HTMLResponse("<h1>IRIS Hub</h1><p>static/index.html not found.</p>")
    # SEC-R5-03: the page keeps the owner token in localStorage; lock it to itself + this origin's /ws and /api, no framing.
    return HTMLResponse(html_path.read_text(encoding="utf-8"), headers={
        "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                   "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store"})


@app.get("/status")
async def status(request: Request) -> JSONResponse:
    # Unauthenticated callers (the version handshake) get version fields only once a token is set:
    # model names, the Ollama URL and client counts are reconnaissance for an attacker on the tailnet.
    if auth.get_token():
        header = request.headers.get("authorization", "")
        supplied = header[7:].strip() if header[:7].lower() == "bearer " else None
        principal, _why = api_auth.resolve_bearer(supplied, request, "client")
        if principal is None:
            return JSONResponse({**_version.status_fields(),
                                 "ollama": {"status": ollama_health.snapshot().get("status")}})
    return JSONResponse({
        "connected_clients": len(_connected_clients),
        "model": models.get("agent") or "",  # backward compatible: the agent primary
        "roles": {role: chain for role, chain in models.load_roles().items() if chain},
        "hub_id": _hub_id.get_hub_id(),  # authenticated callers only: the pin clients store at pairing
        "ollama_url": os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434/v1"),
        "ollama": ollama_health.snapshot(),  # status ok|degraded, stalled models, fix commands
        "safe_mode": safe_mode.status(),  # public: only active + disabled; reason/last_error need auth (/api/safe-mode)
        **_version.status_fields(),  # version / protocol: clients warn on mismatch
    })


@app.get("/api/safe-mode", dependencies=_API_AUTH)
async def safe_mode_detail() -> JSONResponse:
    """Authenticated: why the hub is in safe mode (sanitized reason + last error line)."""
    return JSONResponse(safe_mode.status(detail=True))


# Defined as a plain (non-async) endpoint deliberately: get_system_info() blocks
# for ~1s (psutil.cpu_percent sampling) plus an nvidia-smi subprocess call.
# FastAPI runs sync def endpoints in a thread pool, so this can't stall the
# event loop and starve active WebSocket chat sessions while a dashboard polls it.
@app.get("/api/system", dependencies=_API_AUTH)
def system_telemetry() -> JSONResponse:
    return JSONResponse(get_system_info())


_AGENT_MESSAGE_TYPES = frozenset({"subscribe", "interrupt", "set_mode", "proactive_action", "oauth_decision",
                                 "nudge_feedback", "off_record", "live_view_state"})


_wake_arbiter = voice_arbiter.Arbiter()


async def _maybe_scene(ws: WebSocket, conv: "conversation.Conversation", text: str) -> bool:
    """NF-08: an exact saved scene phrase runs that scene through the normal ``scene_run`` gate. True when handled."""
    t0 = time.monotonic()
    try:
        out = await repair_mod.run_phrase(text, conv.fan, devices.get_device_id_for_chat_ws(ws),
                                          session_id=conv.session_id)
    except Exception as e:  # noqa: BLE001 - fall back to the normal turn
        logging.getLogger("iris.server").warning("scene trigger failed: %s", e)
        return False
    if out is None:
        return False
    await ws.send_json({"type": "token", "text": out["text"]})
    await ws.send_json({"type": "done"})
    if out.get("pending"):   # a pending-skill reply is a real exchange: keep it so "what did we just talk about" sees it
        _persist_fast_exchange(conv.session_id, text, str(out["text"]), devices.get_device_id_for_chat_ws(ws))
    _log_fast_finish(conv.session_id, out.get("intent") or "phrase", t0)
    return True


def _task_answer(ws: WebSocket, data: dict) -> str | None:
    """The words ``data`` gives the question a running task is waiting on (``ask_user``), else None. Only the socket
    whose turn asks, an owner's writer socket or the voice pipeline speaking may answer, and only with words: the task
    may take the answer as the owner's own (hub/agent/runner.py). Anyone else gets the normal busy reply."""
    conv = conversation.get(ws)
    text = data.get("text")
    if conv is None or not ask_user.is_waiting(conv.fan) or not isinstance(text, str) or not text.strip():
        return None
    principal = getattr(getattr(ws, "state", None), "principal", None)
    voice_speaking = data.get("origin") == "voice" and getattr(principal, "component", None) == "voice"
    if ws is not conv.fan.origin and not (voice_speaking or api_auth.can_write_autonomy(principal)):
        return None
    return text.strip()


def _persist_fast_exchange(session_id: str, user_text: str, reply: str, device: str | None = None) -> None:
    """Save a model-free exchange to history (ephemeral when the session is off the record). Never fatal."""
    try:
        if brain._off_record(session_id):
            brain._ephemeral_add(session_id, "user", user_text)
            brain._ephemeral_add(session_id, "assistant", reply)
        else:
            memory.save_turn(session_id, "user", user_text, device=device)
            memory.save_turn(session_id, "assistant", reply)
    except Exception as e:  # noqa: BLE001 - history is a nicety; the reply was already delivered
        logging.getLogger("iris.server").warning("fast-exchange persist failed: %s", e)


def _log_fast_finish(session_id: str | None, path: str, t0: float) -> None:
    """A turn answered without the model (exact phrase, intent, repair) still logs ``turn.finish`` so the log shows it."""
    try:
        from hub import logs
        logs.event("turn.finish", session=logs.short_id(session_id), outcome="ok", path="fast:" + str(path)[:40],
                   duration_s=round(time.monotonic() - t0, 2))
    except Exception as e:  # noqa: BLE001 - observability only
        logging.getLogger("iris.server").info("fast-path log skipped: %s", e)


async def _maybe_repair(ws: WebSocket, conv: "conversation.Conversation", text: str) -> bool:
    """NF-15: answer a conversation-repair utterance without a turn. True when handled."""
    t0 = time.monotonic()
    try:
        sid = conv.session_id
        history = brain.conversation_ephemeral(sid) if brain._off_record(sid) else brain._history(sid)
        rep = triage.repair_check(text, history, sid)
    except Exception as e:  # noqa: BLE001 - a repair is a nicety: fall back to the normal turn
        logging.getLogger("iris.server").warning("repair check failed: %s", e)
        return False
    if rep is None:
        return await _maybe_scene(ws, conv, text)
    await ws.send_json(rep["repair"])
    if rep["text"]:
        await ws.send_json({"type": "token", "text": rep["text"]})
    await ws.send_json({"type": "done"})
    _log_fast_finish(conv.session_id, (rep.get("repair") or {}).get("action") or "repair", t0)
    return True


VOICE_ACK_BUDGET_S = 0.25  # the ack must land within 300 ms of the message; the eta probe gets the rest


async def _send_voice_ack(ws: WebSocket) -> None:
    """R3-01b: tell a voice client right away that its turn arrived and how long the first token will take."""
    try:
        info = await asyncio.wait_for(ollama_health.eta(models.get("agent")), VOICE_ACK_BUDGET_S)
    except Exception as exc:  # noqa: BLE001 - timeout or probe failure: ack anyway, class unknown
        print(f"[voice_ack] eta unavailable: {exc!r}", flush=True)
        info = {"eta_class": "instant", "model_resident": None}
    try:
        await ws.send_json({"type": "voice_ack", **info})
    except Exception as exc:  # noqa: BLE001 - the socket died; the reader loop notices on its next receive
        print(f"[voice_ack] send failed: {exc!r}", flush=True)


async def _wake_claim(ws: WebSocket, data: dict) -> None:
    """NF-16: arbitrate one wake claim and tell this client whether it won."""
    claim = voice_arbiter.parse_claim(data)
    if claim is None:
        await ws.send_json({"type": "error", "text": "wake_claim needs a device name and a numeric score"})
        return
    try:
        granted = await _wake_arbiter.claim(claim)
        await ws.send_json({"type": "wake_grant", "granted": granted, "device": claim["device"]})
    except Exception as e:  # noqa: BLE001 - socket died mid-window; the client falls through on its own timeout
        logging.getLogger("iris.server").info("wake_grant not delivered: %s", e)


def _card_visible_to(ws: WebSocket, payload: object) -> bool:
    """A confirmation card (its id is the capability to answer it) is delivered only to a socket that may answer it: a writer
    credential on a device the card is routed to. Every other proactive card is visible as before."""
    card = payload.get("card") if isinstance(payload, dict) else None
    if not isinstance(card, dict) or card.get("kind") != "confirmation":
        return True
    principal = getattr(getattr(ws, "state", None), "principal", None)
    if not api_auth.can_write_autonomy(principal):
        return False
    allowed = pending_confirmations.allowed_sources(str(card.get("id")))
    return allowed is None or devices.get_device_id_for_chat_ws(ws) in allowed


_CONFIRM_KINDS = frozenset({"confirmation_requested", "confirmation_resolved"})


def _redact_confirmation_activity(ws: WebSocket, payload: object) -> object:
    """A confirmation's id and command preview are a capability / sensitive: only a writer socket sees them on the shared
    activity feed. Everyone else gets the bare fact that something was asked (no id, no preview, no reasons)."""
    ev = payload.get("event") if isinstance(payload, dict) else None
    if not isinstance(ev, dict) or ev.get("kind") not in _CONFIRM_KINDS:
        return payload
    if api_auth.can_write_autonomy(getattr(getattr(ws, "state", None), "principal", None)):
        return payload
    keep = {k: v for k, v in (ev.get("data") or {}).items() if k in ("tool", "decision", "risk")}
    return {**payload, "event": {**ev, "detail": None, "data": keep}}


def _is_writer_device(device_id: str) -> bool:
    ws = devices.get_chat_ws(device_id)
    return ws is not None and api_auth.can_write_autonomy(getattr(getattr(ws, "state", None), "principal", None))


async def _may_claim_device(ws: WebSocket, device_id: str) -> bool:
    """register_device may only claim the device id bound to the PRESENTING credential (an OAuth grant is pinned to the first
    id it registers, exactly like agent grants). The owner's shared token / dev loopback may register any id."""
    principal = getattr(getattr(ws, "state", None), "principal", None)
    if principal is None or principal.via != "oauth" or not principal.grant_id:
        return principal is not None
    live = devices.get_chat_ws(device_id)       # never take over a LIVE device that another grant is using
    live_p = getattr(getattr(live, "state", None), "principal", None) if live is not None and live is not ws else None
    if live_p is not None and (live_p.via != "oauth" or live_p.grant_id != principal.grant_id):
        return False
    try:
        return bool(await asyncio.to_thread(oauth_store.bind_grant_device, principal.grant_id, device_id))
    except Exception:  # noqa: BLE001 - fail closed
        logging.getLogger("iris.auth").exception("chat device binding failed")
        return False


async def _forward_events(ws: WebSocket, sub: events.Subscription) -> None:
    """Pump event-bus messages to one subscribed client until it goes away."""
    try:
        while not sub.closed:
            topic, payload = await sub.get()
            if topic == "proactive" and not _card_visible_to(ws, payload):
                continue
            if topic == "activity":
                payload = _redact_confirmation_activity(ws, payload)
            await ws.send_json(events.typed(payload))
    except asyncio.CancelledError:
        raise
    except Exception as e:  # socket closed mid-send — end quietly
        print(f"[events] forwarder stopped: {e}", flush=True)
    finally:
        events.unsubscribe(sub)


async def _send_autonomy_snapshots(ws: WebSocket, topics: list[str], principal: object) -> None:
    """Current pending approvals / held-memory items for a fresh subscriber, so 'Needs you' is right without polling.
    Same payloads as ``GET /api/approvals?status=pending`` and ``GET /api/quarantine`` and the same gate (writer
    credential); the topics were already stripped for anyone else; the check is repeated here on purpose."""
    if not api_auth.can_write_autonomy(principal):
        return
    try:
        if "approvals" in topics:     # not an event-bus topic (live changes ride other frames): the request names it
            from hub.autonomy import approvals as autonomy_approvals
            await ws.send_json({"type": "approvals", "approvals": autonomy_approvals.list_approvals("pending")})
        if "quarantine" in topics:
            from hub.autonomy import quarantine as autonomy_quarantine
            await ws.send_json({"type": "quarantine", "items": autonomy_quarantine.list_items(),
                                "count": autonomy_quarantine.count()})
    except WebSocketDisconnect:
        raise
    except Exception:  # noqa: BLE001 - a snapshot failure must not drop the subscription; the REST list still works
        logging.getLogger("iris.server").warning("autonomy snapshot on subscribe failed", exc_info=True)


def _live_owner(ws: WebSocket) -> str:
    """Key for live-view state: the registered device this socket belongs to (else the socket itself)."""
    return devices.get_device_id_for_chat_ws(ws) or f"ws:{id(ws)}"


def _live_state_disconnect(ws: WebSocket) -> None:
    from hub import livecams
    livecams.device_gone(_live_owner(ws))


async def _handle_agent_message(ws: WebSocket, data: dict, agent_state: dict) -> None:
    """Agent-layer client messages from the protocol contract (design doc)."""
    msg_type = data.get("type")
    if msg_type == "live_view_state":     # the client reports whether a live tile is on screen (look/screenshot refuse)
        from hub import livecams
        ids = data.get("ids")
        livecams.note_state(data.get("active") is True, ids if isinstance(ids, list) else [], _live_owner(ws))
        return
    if msg_type == "subscribe":
        topics = data.get("topics")
        if not isinstance(topics, list) or not all(isinstance(t, str) for t in topics):
            await ws.send_json({"type": "error", "text": "subscribe needs a list of topic names"})
            return
        principal = getattr(ws.state, "principal", None)
        if principal is None or not principal.allows("admin"):
            topics = [t for t in topics if t != "oauth"]  # device-approval cards are admin-only
        if not api_auth.can_write_autonomy(principal):
            # approval cards and held-memory items carry arguments and provenance: only a credential that may answer
            # them (the same gate as /api/approvals and /api/quarantine) may ask for the snapshot
            topics = [t for t in topics if t not in ("approvals", "quarantine")]
        old = agent_state.get("forwarder")
        if old is not None:
            old[1].cancel()
            events.unsubscribe(old[0])
        sub = events.subscribe(topics)
        agent_state["forwarder"] = (sub, asyncio.create_task(_forward_events(ws, sub)))
        # Give a fresh subscriber the current picture instead of waiting for a change.
        if "state" in sub.topics:
            await ws.send_json({"type": "state", "state": events.current_state()})
        if "devices" in sub.topics:
            await ws.send_json({"type": "devices", "devices": devices.list_connected()})
        if "oauth" in sub.topics:
            from hub.oauth import service as oauth_service
            await ws.send_json({"type": "device_requests", "requests": oauth_service.list_pending()})
        await _send_autonomy_snapshots(ws, topics, principal)
    elif msg_type == "oauth_decision":
        # Approve/deny a pending device from the Command Center card (admin scope only).
        principal = getattr(ws.state, "principal", None)
        if principal is None or not principal.allows("admin"):
            await ws.send_json({"type": "error", "text": "oauth_decision needs the admin scope"})
            return
        from hub.oauth import service as oauth_service
        try:
            oauth_service.decide(data.get("user_code"), data.get("approve") is True, principal.user_id)
        except oauth_service.OAuthError as e:
            await ws.send_json({"type": "error", "text": e.description or e.error})
    elif msg_type == "interrupt":
        task_id = data.get("task_id")
        if isinstance(task_id, str) and task_id:
            runner.cancel(task_id)
        else:
            turn = agent_state.get("turn")
            if turn is None:  # a mirror device can stop the turn another device started
                conv = conversation.get(ws)
                turn = conv.turn if conv is not None else None
            if turn is not None and not turn.done():
                turn.cancel()
    elif msg_type == "off_record":
        conv = conversation.get(ws)
        enabled = data.get("enabled")
        if conv is None or not isinstance(enabled, bool):
            await ws.send_json({"type": "error", "text": "off_record needs a boolean enabled"})
            return
        conversation.set_off_record(conv.session_id, enabled)
        await conv.broadcast({"type": "off_record", "enabled": enabled, "session_id": conv.session_id})
    elif msg_type == "set_mode":
        quiet = data.get("quiet")
        if not isinstance(quiet, bool):
            await ws.send_json({"type": "error", "text": "set_mode needs a boolean quiet"})
            return
        settings.update({"quiet": quiet})
        proactive_engine.runtime.sync_settings()
    elif msg_type == "proactive_action":
        card_id, action_id = data.get("card_id"), data.get("action_id")
        if isinstance(card_id, str) and isinstance(action_id, str):
            # Observers see the action; the engine acts on it (approve/deny of a
            # pending confirmation, or accept/dismiss of a suggestion card).
            if not pending_confirmations.is_pending(card_id):    # a pending card's id is a capability: never rebroadcast it
                events.publish("signals", {"type": "proactive_action", "card_id": card_id,
                                           "action_id": action_id,
                                           "device_id": devices.get_device_id_for_chat_ws(ws)})
            principal = getattr(getattr(ws, "state", None), "principal", None)
            await proactive_engine.handle_action(
                card_id, action_id, source=devices.get_device_id_for_chat_ws(ws),
                may_approve=api_auth.can_write_autonomy(principal), by=pending_confirmations.owner_key(ws))
    elif msg_type == "nudge_feedback":
        proactive_engine.runtime.handle_feedback(data)


async def _cleanup_agent_state(ws: WebSocket, agent_state: dict) -> None:
    fwd = agent_state.get("forwarder")
    if fwd is not None:
        fwd[1].cancel()
        events.unsubscribe(fwd[0])
        await asyncio.gather(fwd[1], return_exceptions=True)
    turn = agent_state.get("turn")
    if turn is not None and not turn.done():
        turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)
    ask_user.cancel_for_ws(ws)


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    if not await auth.ws_authenticate(ws):
        return
    _connected_clients.add(ws)
    turn_count = 0
    conn_started = asyncio.get_running_loop().time()
    # Attach to the live conversation (or resume/start one); an optional later
    # {"type":"hello"} can switch. Old clients never send hello and just get this.
    conv, _resumed = conversation.attach(ws, None)  # no frame is sent until the client says hello
    session_id = conv.session_id
    _track(conv)
    logs.event("conn.open", session=logs.short_id(session_id),
               peer=getattr(ws.client, "host", None), resumed=_resumed)

    # Receiving is decoupled from turn processing. A turn can block for a long
    # time inside process_turn (e.g. execute_remote awaiting a destructive-
    # command confirmation), and the confirm_response that unblocks it arrives
    # on this same socket. If the turn loop were also the only thing calling
    # receive_json(), that reply could never be read: deadlock. So a reader
    # task owns the socket's receive side, handles the side-channel messages
    # (register_device, confirm_response) immediately, and queues everything
    # else for the turn loop below.
    inbound_queue: asyncio.Queue = asyncio.Queue()
    # Per-connection agent-layer state: event forwarder + the running turn.
    agent_state: dict = {"forwarder": None, "turn": None}
    msg_limiter = auth.MessageRateLimiter()
    closed = asyncio.Event()  # set by the reader the moment the socket is gone
    diag_tasks: set = set()   # in-flight diag_exec probes for this socket

    async def reader() -> None:
        try:
            while True:
                try:
                    raw = await ws.receive_text()
                    if len(raw) > MAX_FRAME_CHARS:
                        # Reject before parsing: never let a multi-MB frame near json/the model.
                        await ws.send_json({"type": "error", "text": (
                            f"Message too large ({len(raw)} chars; limit {MAX_FRAME_CHARS})")})
                        continue
                    data = json.loads(raw)
                except WebSocketDisconnect:
                    return
                except Exception as e:
                    # Malformed frame (bad JSON, wrong types, etc.) — report it and
                    # keep listening instead of killing the whole session over one
                    # bad message. A voice client hiccup shouldn't end the conversation.
                    await ws.send_json({"type": "error", "text": f"Malformed message: {e}"})
                    continue

                if isinstance(data, dict) and data.get("type") == "auth":
                    await auth.ws_reauth(ws, data.get("token"), "client")  # in-band token renewal
                    continue
                if not await auth.ws_revalidate(ws):  # revoked / expired OAuth credential: drop, act on nothing
                    return

                if not isinstance(data, dict):
                    await ws.send_json(
                        {"type": "error", "text": "Malformed message: expected a JSON object"}
                    )
                    continue

                if not msg_limiter.allow():
                    await ws.send_json({"type": "error", "text": "Rate limit exceeded; slow down"})
                    continue

                msg_type = data.get("type")
                if ((msg_type == "message" and data.get("origin") == "voice")
                        or (msg_type == "hello" and data.get("role") in ("voice", "voice_idle"))):
                    pending_confirmations.mark_voice_socket(ws)   # sticky: this socket cannot accept a handoff
                if msg_type == "message":
                    text_val = data.get("text")
                    if isinstance(text_val, str) and len(text_val) > MAX_MESSAGE_TEXT_CHARS:
                        await ws.send_json({"type": "error", "text": (
                            f"Message too long ({len(text_val)} chars; limit {MAX_MESSAGE_TEXT_CHARS})")})
                        await ws.send_json({"type": "done"})
                        continue
                if msg_type == "message":
                    speculate.SPEC.end_utterance(id(ws))   # the final transcript arrived (R3-11b)
                if msg_type == "message" and data.get("origin") == "voice":
                    await _send_voice_ack(ws)
                if msg_type == "auth":
                    continue  # already authenticated; ignore a redundant auth frame
                if msg_type == "register_device":
                    device_id = data.get("device_id")
                    device_name = data.get("device_name")
                    if not isinstance(device_id, str) or not (
                        device_name is None or isinstance(device_name, str)
                    ):
                        await ws.send_json(
                            {"type": "error", "text": "register_device needs a string device_id"}
                        )
                        continue
                    if not await _may_claim_device(ws, device_id):
                        logs.event("conn.register_refused", logging.WARNING, device=device_id[:64])
                        await ws.send_json({"type": "error", "text": (
                            "this credential is bound to a different device; re-pair this device to use it")})
                        continue
                    if data.get("alias") is True:
                        # Speak AS an already-live device without displacing its own chat socket
                        # (the live-device check, run on a machine whose GUI is also connected).
                        ok = devices.register_chat_alias(device_id, ws, is_local=_is_loopback(ws))
                        await ws.send_json({"type": "device_alias", "ok": ok, "device_id": device_id})
                        if ok:
                            conversation.rename_device(ws, device_name or device_id)
                        continue
                    devices.register_chat(
                        device_id, device_name, ws, is_local=_is_loopback(ws)
                    )
                    conversation.rename_device(ws, device_name or device_id)
                    logs.event("conn.register", device=device_id, name=device_name)
                elif msg_type == "confirm_response":
                    request_id = data.get("request_id")
                    if isinstance(request_id, str):
                        # Fail closed: only a literal JSON true approves. bool()
                        # would treat e.g. the string "false" as approval.
                        # A routed request is answerable only by its target/origin device: pass the socket's
                        # device id when it has one (an unregistered socket sends none, which fails closed).
                        _src = devices.get_device_id_for_chat_ws(ws)
                        pending_confirmations.resolve(
                            request_id, data.get("approved") is True, data.get("scope"), data.get("rows"),
                            ttl_min=data.get("ttl_min"),
                            # a voice grant (component voice, decided server-side) NEVER answers a card: same refusal as the voice channel
                            **({"via": "voice"} if getattr(getattr(ws.state, "principal", None), "component", None) == "voice" else {}),
                            by=pending_confirmations.owner_key(ws),
                            writer=api_auth.can_write_autonomy(getattr(ws.state, "principal", None)),
                            **({"source": _src} if _src else {}))
                elif msg_type == "plan_response":
                    # P01c: approve | edit | cancel for the plan card shown to this session (hub/agent/plan_gate.py).
                    from hub.agent import plan_gate
                    if getattr(getattr(ws.state, "principal", None), "component", None) == "voice":
                        continue
                    plan_gate.resolve(
                        data.get("plan_id"), data, by=pending_confirmations.owner_key(ws),
                        writer=api_auth.can_write_autonomy(getattr(ws.state, "principal", None)))
                elif msg_type == "presence_approve":
                    # R3-02b: one physical keypress approves the single pending ordinary card (hub/presence_key.py).
                    _pdev = devices.get_device_id_for_chat_ws(ws)
                    if getattr(getattr(ws.state, "principal", None), "component", None) == "voice":
                        await ws.send_json({"type": "presence_result", "ok": False, "reason": "voice_cannot_approve"})
                        continue
                    _res = presence_key.press(
                        _pdev, _device_idle_map().get(_pdev) if _pdev else None, source=_pdev,
                        by=pending_confirmations.owner_key(ws),
                        writer=api_auth.can_write_autonomy(getattr(ws.state, "principal", None)))
                    logs.event("confirm.presence_key", device=_pdev, ok=_res["ok"], reason=_res["reason"])
                    await ws.send_json({"type": "presence_result", **_res})
                elif msg_type == "hello" and data.get("role") in ("voice", "voice_idle"):
                    # Link role frames: a sleeping voice client holds the socket; no conversation traffic.
                    await ws.send_json({"type": "hello_ack", "role": data["role"], "hub_id": _hub_id.get_hub_id()})
                elif msg_type == "hello":
                    resume = data.get("resume")
                    if resume is not None and not isinstance(resume, str):
                        await ws.send_json({"type": "error", "text": "hello resume must be a session id or 'new'"})
                        continue
                    await _apply_hello(ws, resume, isolated=data.get("isolated") is True,
                                       label=data.get("label") if isinstance(data.get("label"), str) else None)
                elif msg_type == "partial":
                    # R3-11b: deterministic speculation on a stable partial transcript; never blocks the reader.
                    _spawn_partial(ws, data, diag_tasks)
                elif msg_type == "wake_claim":
                    # Own task: the arbitration window must not stall this reader.
                    wake_task = asyncio.create_task(_wake_claim(ws, data))
                    diag_tasks.add(wake_task)
                    wake_task.add_done_callback(diag_tasks.discard)
                elif msg_type == "diag_exec":
                    # Model-free, fixed read-only probe on a named device (hub/diag.py). Runs as its own
                    # task so this reader keeps serving frames while a slow device answers.
                    async def _diag(frame=data, origin=devices.get_device_id_for_chat_ws(ws)) -> None:
                        result = await diag.run(frame, origin, ws)
                        try:
                            await ws.send_json(result)
                        except Exception:  # noqa: BLE001 - client went away mid-probe
                            pass
                    diag_task = asyncio.create_task(_diag())
                    diag_tasks.add(diag_task)
                    diag_task.add_done_callback(diag_tasks.discard)
                elif msg_type in _AGENT_MESSAGE_TYPES:
                    await _handle_agent_message(ws, data, agent_state)
                elif msg_type in handoff_ws.HANDLERS:
                    await handoff_ws.dispatch(ws, data, agent_state)
                elif msg_type in autonomy_ws.HANDLERS:
                    await autonomy_ws.dispatch(ws, data, agent_state)
                elif (msg_type == "message" and (answer := _task_answer(ws, data)) is not None
                      and ask_user.deliver(conversation.get(ws).fan, answer)):
                    # Answer to an agent's ask_user question — it unblocks the
                    # running task instead of starting a new turn.
                    continue
                else:
                    await inbound_queue.put(data)
        finally:
            # However the reader ends (clean disconnect, or a send failing on a
            # dead socket), wake the turn loop so the session is torn down
            # instead of waiting on the queue forever. Messages queued behind
            # a flood are dead letters now: drop them and cancel the in-flight
            # turn, so no LLM work runs (or writes to the closed socket) for a
            # client that is gone.
            closed.set()
            for t in list(diag_tasks):
                t.cancel()
            while True:
                try:
                    inbound_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            turn_now = agent_state.get("turn")
            if turn_now is not None and not turn_now.done():
                turn_now.cancel()
            inbound_queue.put_nowait(_DISCONNECT)

    reader_task = asyncio.create_task(reader())

    try:
        while True:
            data = await inbound_queue.get()
            if data is _DISCONNECT or closed.is_set():
                raise WebSocketDisconnect()

            try:
                if data.get("type") == "message":
                    text = data.get("text")
                    text = str(text).strip() if text is not None else ""
                    conv = conversation.get(ws)
                    if text and conv is not None and await _maybe_repair(ws, conv, text):
                        continue  # NF-15: a repair ("what?", "slower", "stop") is answered with no model call
                    if text and conv is not None:
                        busy = conv.try_begin_turn(ws)
                        if busy is not None:
                            # One turn at a time per conversation: refuse clearly.
                            await ws.send_json(conversation.announce_busy(conv))
                            await ws.send_json({"type": "done"})
                            continue
                        session_id = conv.session_id
                        conv.turn_count += 1
                        turn_count = conv.turn_count
                        device_name = conv.sockets.get(ws)
                        # Mirror the user's message to the other attached devices.
                        await conv.broadcast({"type": "user_message", "text": text,
                                              "device": device_name, "session_id": session_id,
                                              "at": conversation.now_iso()}, exclude=ws)

                        # Update activity timestamp and reset silence counters
                        _track(conv)
                        if session_id in _active_sessions:
                            _active_sessions[session_id].update({
                                "last_message_at": datetime.now(timezone.utc),
                                "turn_count": turn_count,
                                "checkin_sent": False,
                                "tier2_sent": False,
                                # the spoken check-ins below are for a voice conversation only (see _silence_monitor)
                                "voice": data.get("origin") == "voice",
                            })

                        # Process turn — as its own task so an "interrupt" from
                        # the reader can cancel it without tearing down the socket.
                        turn = asyncio.create_task(brain.process_turn(
                            text,
                            conv.fan,
                            session_id=session_id,
                            turn_number=turn_count,
                            origin_device_id=devices.get_device_id_for_chat_ws(ws),
                            origin_device_name=device_name,
                            voice=data.get("origin") == "voice",
                        ))
                        conv.turn = turn
                        agent_state["turn"] = turn
                        live = _active_sessions.get(session_id)
                        if live is not None:
                            live["inflight"] = True
                        try:
                            await asyncio.wait({turn})
                        finally:
                            agent_state["turn"] = None
                            conv.turn = None
                            conv.end_turn()
                            live = _active_sessions.get(session_id)
                            if live is not None:
                                live["inflight"] = False
                                # silence is measured from when the turn ended
                                live["last_message_at"] = datetime.now(timezone.utc)
                        if turn.cancelled():
                            events.set_state("idle")
                            if closed.is_set():
                                raise WebSocketDisconnect()
                            await conv.fan.send_json({"type": "done", "interrupted": True})
                            continue
                        session_closed = turn.result()

                        # If session was closed, start a new one
                        if session_closed:
                            _active_sessions.pop(session_id, None)
                            session_id = conversation.rotate(conv)
                            turn_count = 0
                            conv.retired = None
                            _track(conv)
                            await conv.broadcast(conversation.snapshot(conv, False))
            except WebSocketDisconnect:
                raise
            except Exception as e:
                # Error while processing a well-formed message — report it and
                # keep the session alive rather than dropping the connection.
                if closed.is_set():
                    raise WebSocketDisconnect()
                try:
                    await ws.send_json({"type": "error", "text": str(e)})
                except Exception:  # noqa: BLE001 - socket died while reporting
                    raise WebSocketDisconnect()
    except WebSocketDisconnect:
        pass
    finally:
        reader_task.cancel()
        # Retrieve the task's outcome (cancellation or a send error on a dead
        # socket) so it isn't logged as "exception was never retrieved".
        await asyncio.gather(reader_task, return_exceptions=True)
        await _cleanup_agent_state(ws, agent_state)
        _connected_clients.discard(ws)
        left = conversation.detach(ws)
        if left is not None:
            session_id = left.session_id
            if not left.sockets:  # last socket gone: the live thread ends (resumable via warm)
                _active_sessions.pop(session_id, None)
        logs.event("conn.close", session=logs.short_id(session_id),
                   device=devices.get_device_id_for_chat_ws(ws), turns=turn_count,
                   duration_s=round(asyncio.get_running_loop().time() - conn_started, 1))
        _live_state_disconnect(ws)  # a live tile dies with the device that showed it
        devices.unregister_chat(ws)


@app.websocket("/ws/agent")
async def agent_websocket_endpoint(ws: WebSocket) -> None:
    """Connection from a device's background agent, which executes commands."""
    if not await auth.ws_authenticate(ws, scope="agent"):
        return
    agent_device_id: str | None = None  # set only once a register was accepted
    try:
        while True:
            try:
                raw = await ws.receive_text()
                if len(raw) > MAX_FRAME_CHARS:  # never parse a multi-MB frame from a device socket
                    await ws.send_json({"type": "error", "text": (
                        f"Message too large ({len(raw)} chars; limit {MAX_FRAME_CHARS})")})
                    continue
                data = json.loads(raw)
            except WebSocketDisconnect:
                break
            except Exception as e:
                await ws.send_json({"type": "error", "text": f"Malformed message: {e}"})
                continue

            if isinstance(data, dict) and data.get("type") == "auth":
                await auth.ws_reauth(ws, data.get("token"), "agent")  # in-band token renewal
                continue
            if not await auth.ws_revalidate(ws):  # revoked / expired OAuth credential: drop, act on nothing
                break

            if not isinstance(data, dict):
                await ws.send_json(
                    {"type": "error", "text": "Malformed message: expected a JSON object"}
                )
                continue

            msg_type = data.get("type")
            if msg_type == "context":
                # Screen context from the device's context sensor. Only a socket
                # that registered (and was accepted) may report context.
                if (agent_device_id is not None and settings.get("context_enabled")
                        and devices.get_agent_ws(agent_device_id) is ws):
                    if proactive_engine.context_store.update(agent_device_id, data) is not None:
                        devices.set_context(agent_device_id,
                                            proactive_engine.public_context(agent_device_id))
            elif msg_type == "register":
                device_id = data.get("device_id")
                device_name = data.get("device_name")
                if not isinstance(device_id, str) or not (
                    device_name is None or isinstance(device_name, str)
                ):
                    await ws.send_json(
                        {"type": "error", "text": "register needs a string device_id"}
                    )
                    continue
                principal = getattr(ws.state, "principal", None)
                if principal is not None and principal.via == "oauth" and principal.grant_id:
                    try:
                        bound = await asyncio.to_thread(oauth_store.bind_grant_device, principal.grant_id, device_id)
                    except Exception:  # noqa: BLE001 - fail closed
                        logging.getLogger("iris.auth").exception("agent device binding failed")
                        bound = False
                    if not bound:
                        logs.event("agent.register_refused", logging.WARNING, device=device_id[:64],
                                   grant=principal.grant_id[:8])
                        await ws.send_json({"type": "error", "text": (
                            "this agent grant is bound to a different device; re-pair this device to use it")})
                        continue
                devices.register_agent(device_id, device_name, ws)
                if devices.get_agent_ws(device_id) is ws:
                    agent_device_id = device_id
            elif msg_type == "exec_result":
                request_id = data.get("request_id")
                if isinstance(request_id, str):
                    remote_exec.resolve_exec_result(request_id, ws, data)
            elif (msg_type in autonomy_wiring.DEVICE_FRAMES and agent_device_id is not None
                    and devices.get_agent_ws(agent_device_id) is ws):
                autonomy_wiring.on_device_frame(agent_device_id, data)  # R12 event sources (names only)
    finally:
        if agent_device_id is not None:
            proactive_engine.context_store.remove(agent_device_id)
        devices.unregister_agent(ws)
        # Fail any command still pending for this exact connection immediately
        # instead of making the hub wait out the full timeout for a reply
        # that can now never arrive.
        remote_exec.fail_pending_for_ws(ws)


# Pydantic models for REST API.
#
# tier is constrained to the exact set the facts table's CHECK(tier IN (...))
# enforces at the DB layer (hub/memory.py init_db()). Before this, a bad tier
# value (e.g. "urgent") sailed through Pydantic as a plain str, hit the DB
# constraint, and surfaced as a raw unhandled 500 — this validates it at the
# API boundary instead, same as the existing "content is required" 422.
# importance is bounded to the 0.0-1.0 range the memory_write tool's own
# schema documents but never enforced; nothing downstream clamps it, so an
# out-of-range value (e.g. 99.0) would otherwise sit in the DB forever,
# skewing every importance-sorted query.
_Tier = Literal["core", "relevant", "archive"]


class FactCreate(BaseModel):
    content: str
    tier: _Tier = "relevant"
    importance: float = Field(default=0.5, ge=0.0, le=1.0)
    tags: list[str] = []


class FactUpdate(BaseModel):
    content: str | None = None
    tier: _Tier | None = None
    importance: float | None = Field(default=None, ge=0.0, le=1.0)
    tags: list[str] | None = None
    pinned: bool | None = None     # ME-04: pinned facts are exempt from merge / decay / archive


# Facts REST endpoints. Every response that carries a fact row goes through _fact_view.
def _fact_view(request: Request, fact: dict) -> dict:
    """A sensitive fact's text goes only to the owner (``api_auth``'s read rule); others get the row marked redacted."""
    if api_auth.can_read_sensitive(getattr(request.state, "principal", None)):
        return fact
    return memory.redact_sensitive(fact)


@app.get("/api/facts", dependencies=_API_AUTH)
async def list_facts_endpoint(request: Request) -> JSONResponse:
    """List all non-archived facts, sorted by importance descending."""
    facts = memory.list_facts(include_archived=False)
    return JSONResponse([_fact_view(request, f) for f in facts])


@app.get("/api/facts/{fact_id}", dependencies=_API_AUTH)
async def get_fact_endpoint(fact_id: int, request: Request) -> JSONResponse:
    """Get a single fact by ID."""
    fact = memory.get_fact(fact_id)
    if fact is None:
        return JSONResponse({"error": "Fact not found"}, status_code=404)
    return JSONResponse(_fact_view(request, fact))


@app.post("/api/facts", dependencies=_API_AUTH)
async def create_fact_endpoint(body: FactCreate, request: Request) -> JSONResponse:
    """Create a new fact."""
    try:
        fact_id = memory.write_fact(
            content=body.content,
            tier=body.tier,
            importance=body.importance,
            tags=body.tags,
        )
    except memory.CredentialRefused as e:
        return JSONResponse({"error": str(e)}, status_code=422)
    fact = memory.get_fact(fact_id)
    return JSONResponse(_fact_view(request, fact), status_code=201)


@app.patch("/api/facts/{fact_id}", dependencies=_API_AUTH)
async def update_fact_endpoint(fact_id: int, body: FactUpdate, request: Request) -> JSONResponse:
    """Update a fact's fields."""
    if body.content is not None and body.content.lstrip().startswith(memory.SENSITIVE_HIDDEN):
        # a client that edits a hidden row would otherwise replace the real text with the placeholder
        return JSONResponse({"error": "This text is hidden on this device and cannot be edited here"}, status_code=422)
    updated = memory.update_fact(
        fact_id,
        content=body.content,
        tier=body.tier,
        importance=body.importance,
        tags=body.tags,
        pinned=body.pinned,
    )
    if not updated:
        return JSONResponse({"error": "Fact not found"}, status_code=404)
    fact = memory.get_fact(fact_id)
    return JSONResponse(_fact_view(request, fact))


@app.delete("/api/facts/{fact_id}", dependencies=_API_AUTH)
async def delete_fact_endpoint(fact_id: int) -> JSONResponse:
    """Delete a fact by ID."""
    deleted = memory.delete_fact(fact_id)
    if not deleted:
        return JSONResponse({"error": "Fact not found"}, status_code=404)
    return JSONResponse({"success": True})


# Conversations REST endpoints
@app.get("/api/conversations", dependencies=_API_AUTH)
async def list_conversations_endpoint() -> JSONResponse:
    """List recent conversation sessions with metadata."""
    return JSONResponse(conversation.list_for_api(limit=20))


@app.get("/api/conversations/{session_id}", dependencies=_API_AUTH)
async def get_conversation_endpoint(session_id: str) -> JSONResponse:
    """Get all turns for a conversation session."""
    turns = memory.get_session_turns(session_id, limit=100)
    if not turns:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    return JSONResponse(turns)


@app.delete("/api/conversations/{session_id}", dependencies=_API_AUTH)
async def delete_conversation_endpoint(session_id: str) -> JSONResponse:
    """Delete all turns for a conversation session."""
    count = memory.delete_conversation(session_id)
    if count == 0:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    return JSONResponse({"deleted_turns": count})
