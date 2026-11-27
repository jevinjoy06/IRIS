"""R2-15 K3: REST routes for the owner's skills review screen. Owner only (``admin`` scope).

Skills never auto-enable: a new or changed skill is ``pending`` until the owner approves the exact SHA-256 they
reviewed, with the skill name typed as confirmation. There is deliberately NO tool, voice path or model-callable
route for approve/enable: only these REST routes, behind admin auth, can pin a skill.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from hub import api_auth
from hub.skills import loader, manifest as mf

log = logging.getLogger("iris.skills")
router = APIRouter(prefix="/api/skills", dependencies=[Depends(api_auth.require_admin_auth)])


class ApproveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sha256: str = Field(..., min_length=64, max_length=64)
    confirm_name: str = Field(..., min_length=1, max_length=80)


def _risk(tool: str, args: dict) -> str:
    try:
        from hub.agent import risk
        return str(risk.assess(tool, args)[0])
    except Exception as e:  # noqa: BLE001 - unknown risk is shown as the strictest class, never hidden
        log.debug("risk lookup failed for %s: %s", tool, type(e).__name__)
        return "destructive"


def _row(s: dict) -> dict:
    m = s["manifest"] or {}
    return {"name": s["name"], "title": m.get("title") or s["name"], "description": m.get("description") or "",
            "status": s["status"], "sha256": s["sha256"], "error": s["error"], "failures": s.get("failures", 0),
            "phrases": m.get("phrases", []), "source": s.get("source", "owner"), "egress": (m.get("permissions") or {}).get("egress")}


def _detail(name: str) -> dict:
    r = loader.review(name)
    s = loader.get(name)
    m = s["manifest"]
    out = {**_row(s), "text": r["text"], "diff": r["diff"], "first_review": r["first_review"],
           "permissions": r["permissions"], "steps": [], "domains": [], "paths": [], "slots": {}, "snippet": None}
    if m:
        p = m["permissions"]
        out.update(domains=p["domains"], paths=p["paths"], egress=p["egress"], slots=m.get("slots") or {},
                   snippet=m.get("snippet"),
                   steps=[{"tool": st["tool"], "args": st["args"], "domain": mf.tool_domain(st["tool"]),
                           "risk": _risk(st["tool"], st["args"])} for st in m["steps"]])
    return out


def _err(e: Exception, code: int | None = None) -> JSONResponse:
    msg = str(e)
    return JSONResponse({"error": msg}, status_code=code or (404 if "no such" in msg else 400))


@router.get("")
def list_skills() -> JSONResponse:
    return JSONResponse({"skills": [_row(s) for s in loader.scan()]})


@router.get("/{name}")
def inspect_skill(name: str) -> JSONResponse:
    try:
        return JSONResponse(_detail(name))
    except loader.SkillError as e:
        return _err(e)


@router.post("/{name}/approve")
def approve(name: str, body: ApproveBody) -> JSONResponse:
    if body.confirm_name != name:
        return JSONResponse({"error": "type the skill's name exactly to approve it"}, status_code=400)
    try:
        loader.approve(name, body.sha256)
        return JSONResponse(_detail(name))
    except loader.SkillError as e:
        return _err(e, 409 if "changed since" in str(e) else None)


@router.post("/{name}/enable")
def enable(name: str) -> JSONResponse:
    return _toggle(name, True)


@router.post("/{name}/disable")
def disable(name: str) -> JSONResponse:
    return _toggle(name, False)


def _toggle(name: str, on: bool) -> JSONResponse:
    try:
        if loader.get(name) is None:
            raise loader.SkillError("no such skill")
        loader.set_enabled(name, on)
        return JSONResponse(_detail(name))
    except loader.SkillError as e:
        return _err(e)


@router.delete("/{name}")
def delete(name: str) -> JSONResponse:
    try:
        loader.delete(name)
        return JSONResponse({"ok": True})
    except loader.SkillError as e:
        return _err(e)
