"""R2-12 first-run setup API (W1). Owner (admin scope) only; read-mostly.

* ``GET  /api/setup/checklist``   the doctor's checks, grouped into wizard steps.
* ``POST /api/setup/models/pull`` streams local Ollama pull progress as NDJSON. Only models the role table names (or a
  model already pinned by ``IRIS_MODEL_<ROLE>``) can be pulled, one pull at a time, and never in local-only mode (a
  pull is a download from the internet).
* ``POST /api/setup/facts``       the "about me" step: owner-typed facts, stored as user_said with tag ``onboarding``.

Everything that touches the machine (doctor, Ollama) is injectable (``CHECKS``, ``PULL``) so tests run offline.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import AsyncIterator, Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from hub import api_auth, doctor, memory, model_tiers, net_bind
from hub.connectors import egress

log = logging.getLogger("iris.setup")

router = APIRouter(prefix="/api/setup", dependencies=[Depends(api_auth.require_admin_auth)])

MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,80}(:[A-Za-z0-9._-]{1,40})?$")
MAX_FACTS = 20
MAX_FACT_CHARS = 300
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# step -> doctor check name prefixes (anything else lands in "other")
STEPS: dict[str, tuple[str, ...]] = {
    "system": ("Python", "Node", "Disk", "Git", "Port", "Logs"),
    "models": ("Ollama", "Model", "GPU", "Resident", "Voice"),
    "pairing": ("Token", "Tailscale", "Confirm"),
    "connectors": ("Google", "Connector", "MCP", "OAuth", "Microsoft"),
    "privacy": ("Config", "Production"),
}

CHECKS: Callable[[], list] = lambda: doctor.run_checks()          # tests swap these
PULL: Callable[[str, str], AsyncIterator[dict]] | None = None     # (ollama_root, model) -> async events
_pull_lock = asyncio.Lock()


def _step_for(name: str) -> str:
    for step, prefixes in STEPS.items():
        if any(name.startswith(p) for p in prefixes):
            return step
    return "other"


def build_checklist(results: list) -> dict:
    steps: dict[str, list[dict]] = {}
    for r in results:
        steps.setdefault(_step_for(r.name), []).append(
            {"name": r.name, "status": r.status, "detail": r.detail, "hint": r.hint})
    out = doctor.to_json(results)
    return {"summary": out["summary"], "steps": steps}


@router.get("/checklist")
async def get_checklist() -> JSONResponse:
    try:
        results = await asyncio.to_thread(CHECKS)
    except Exception as e:  # noqa: BLE001 - a broken probe must not take the wizard down
        log.warning("setup checklist failed: %s", type(e).__name__)
        raise HTTPException(500, "could not run the setup checks") from e
    return JSONResponse(build_checklist(results))


# ---------------------------------------------------------------- model pull
class PullBody(BaseModel):
    model: str = Field(min_length=1, max_length=120)


def allowed_models() -> set[str]:
    root = doctor.default_root()
    env = doctor.load_env(root)
    return {m for models in doctor.load_roles(root, env).values() for m in models}


async def _ollama_pull(base: str, model: str) -> AsyncIterator[dict]:
    import httpx
    async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=5.0)) as client:
        async with client.stream("POST", f"{base}/api/pull", json={"model": model, "stream": True}) as r:
            if r.status_code != 200:
                yield {"error": f"Ollama answered {r.status_code}"}
                return
            async for line in r.aiter_lines():
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    yield ev


def _progress(ev: dict) -> dict:
    if ev.get("error"):
        return {"error": str(ev["error"])[:200]}
    out = {"status": str(ev.get("status") or "")[:80]}
    total, done = ev.get("total"), ev.get("completed")
    if isinstance(total, int) and total > 0 and isinstance(done, int):
        out.update(completed=done, total=total, percent=round(100 * done / total, 1))
    return out


async def _stream(model: str) -> AsyncIterator[bytes]:
    base = doctor.ollama_root(doctor.load_env(doctor.default_root()))
    source = (PULL or _ollama_pull)(base, model)
    try:
        async with _pull_lock:
            async for ev in source:
                yield (json.dumps(_progress(ev)) + "\n").encode()
        yield (json.dumps({"status": "done", "model": model}) + "\n").encode()
    except Exception as e:  # noqa: BLE001 - tell the wizard instead of cutting the stream mid-line
        log.warning("model pull failed: %s", type(e).__name__)
        yield (json.dumps({"error": "could not reach Ollama; is it running?"}) + "\n").encode()


@router.post("/models/pull")
async def post_pull(body: PullBody):
    model = body.model.strip()
    if not MODEL_RE.match(model):
        raise HTTPException(422, "not a model name")
    if egress.local_only():
        raise HTTPException(403, "local-only mode is on; a model download needs the internet")
    if model not in allowed_models():
        raise HTTPException(422, "that model is not one IRIS uses; pick one from the checklist")
    if _pull_lock.locked():
        raise HTTPException(409, "a model download is already running")
    return StreamingResponse(_stream(model), media_type="application/x-ndjson")


# --------------------------------------------------------------------- facts
class FactsBody(BaseModel):
    facts: list[str] = Field(min_length=1, max_length=MAX_FACTS)
    source: str = "onboarding"


@router.post("/facts")
async def post_facts(body: FactsBody) -> JSONResponse:
    if body.source != "onboarding":
        raise HTTPException(422, "source must be 'onboarding'")
    from hub import memory_quality as mq
    saved, skipped = [], []
    for raw in body.facts:
        text = " ".join(_CTRL.sub(" ", str(raw)).split())
        if not text or len(text) > MAX_FACT_CHARS:
            skipped.append({"text": text[:60], "reason": "empty or longer than 300 characters"})
            continue
        why = mq.suspect_reason(text)
        if why:
            skipped.append({"text": text[:60], "reason": str(why)[:100]})
            continue
        try:
            saved.append(memory.write_fact(text, tier="core", importance=0.8, tags=["onboarding"], source="user_said"))
        except memory.CredentialRefused:
            skipped.append({"text": text[:20] + "...", "reason": "I don't keep passwords; use your password manager."})
    return JSONResponse({"ok": True, "saved": len(saved), "ids": saved, "skipped": skipped})


# ---------------------------------------------------------------- hardware tier (SP-06)
class TierBody(BaseModel):
    tier: str = Field(pattern=r"^T[1-4]$")


def _hardware_payload(env: dict | None = None) -> dict:
    hw = model_tiers.detect_hardware(env)
    detected = model_tiers.tier_for(hw["gpu"], hw["ram_gb"])
    table = model_tiers.load_table()
    return {"detected": hw, "tier": detected, "current": model_tiers.read_stamp(env),
            "info": model_tiers.describe(detected, table),
            "tiers": {t: model_tiers.describe(t, table) for t in model_tiers.ORDER}}


@router.get("/hardware")
async def get_hardware() -> JSONResponse:
    return JSONResponse(await asyncio.to_thread(_hardware_payload))


@router.post("/tier")
async def post_tier(body: TierBody) -> JSONResponse:
    """Apply a tier (the detected one, or an override). Writes the data-dir models.json only. An override above
    the detected tier is allowed but flagged so the wizard can say so; the doctor reports it as a WARN."""
    payload = await asyncio.to_thread(_hardware_payload)
    try:
        path = await asyncio.to_thread(model_tiers.write_profile, body.tier, payload["detected"])
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    except OSError as e:
        log.warning("tier write failed: %s", type(e).__name__)
        raise HTTPException(500, "could not save the model profile") from e
    return JSONResponse({"ok": True, "tier": body.tier, "path": path.name,
                         "override_above_hardware": model_tiers.is_upgrade(body.tier, payload["tier"]),
                         "info": model_tiers.describe(body.tier)})


# ------------------------------------------------- remote access switch (R4-01)
class RemoteAccessBody(BaseModel):
    mode: str = Field(pattern=r"^(off|tailscale)$")


_FORWARD_MARKERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-real-ip", "via", "tailscale-user-login")


def _require_local_owner_machine(request: Request) -> None:
    """The switch widens what the hub exposes, so only a caller physically on this machine may flip it: a loopback
    peer, no proxy/forwarding headers (tailscale serve and tunnels terminate on loopback but carry a remote user), a
    loopback Host. A remote device holding an admin grant gets 403, so a stolen grant cannot open the hub wider."""
    client = request.client
    headers = request.headers
    host = api_auth._host_name(headers.get("host") or "")
    if (client is None or client.host not in ("127.0.0.1", "::1") or host not in ("localhost", "127.0.0.1", "::1")
            or any(h in headers for h in _FORWARD_MARKERS)):
        raise HTTPException(403, "Remote access can only be changed from the PC that runs the hub")


def _remote_payload(env: dict | None = None) -> dict:
    wanted = net_bind.compute_bind_set(env)
    ts = wanted["tailscale"] or net_bind.tailscale_state()
    actual = sorted(net_bind.bound_hosts())  # empty when this process is not the serving hub (tests, CLI)
    bound = actual or wanted["addrs"]
    name = ts.get("display_name") or None
    return {"mode": net_bind.read_mode(env), "host_override": wanted["host_override"], "bound": bound, "wanted": wanted["addrs"],
            "tailscale": ts["state"], "display_name": f"IRIS on {name}" if name else None,
            "restart_needed": bool(actual) and actual != sorted(wanted["addrs"]), "reason": wanted["reason"],
            "auto_restart": net_bind.supervised(env)}


@router.get("/remote_access")
async def get_remote_access(request: Request) -> JSONResponse:
    _require_local_owner_machine(request)
    return JSONResponse(await asyncio.to_thread(_remote_payload))


@router.post("/remote_access")
async def post_remote_access(body: RemoteAccessBody, request: Request) -> JSONResponse:
    _require_local_owner_machine(request)
    try:
        await asyncio.to_thread(net_bind.write_mode, body.mode)
    except OSError as e:
        log.warning("remote access write failed: %s", type(e).__name__)
        raise HTTPException(500, "could not save the setting") from e
    log.info("remote access set to %s", body.mode)
    return JSONResponse(await asyncio.to_thread(_remote_payload))
