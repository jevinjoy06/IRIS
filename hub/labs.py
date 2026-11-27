"""Labs: the one switch that keeps unfinished features out of a v1 install (V1-01; docs/plans/2026-11-20-v1-readiness.md 1.5).

``MANIFEST`` is the single list of features that ship OFF and hidden. Each entry names what it owns on the hub
(model tools, REST prefixes, MCP bridge) and in the app (nav views, Settings sections). With the switch off:

* the listed tools are not offered to the model and a direct call is refused (``refusal``),
* the listed REST prefixes answer 404 (``LabsRouteGate``; call ``install(app)`` once),
* the app hides the matching views (``clients/laptop/src/lib/labs.js`` mirrors ``client_views`` below; a test keeps
  the two lists identical).

Nothing is deleted: code and unit tests stay, and a feature's own kill switch (e.g. ``live_ingest_enabled``) still
applies on top when labs is on. Turning labs on never turns a feature on by itself.

Switch: setting ``labs_enabled`` (default False, admin only) or env ``IRIS_LABS`` (``1``/``0`` wins over the setting).
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field

log = logging.getLogger("iris.labs")

ENV = "IRIS_LABS"
SETTING = "labs_enabled"


@dataclass(frozen=True)
class LabsFeature:
    id: str
    label: str                 # plain language, shown in Settings > Labs
    blurb: str                 # one sentence an owner understands
    tools: tuple[str, ...] = ()
    routes: tuple[str, ...] = ()           # URL path prefixes
    client_views: tuple[str, ...] = ()     # app NAV view ids (or "section:<name>" for a Settings section) hidden when off
    kill_switch: str = ""                  # the feature's own existing switch (setting name or env), for the docs
    mcp: bool = False                      # gates the MCP bridge's dynamic tools
    connector_tools: tuple[str, ...] = ()  # connector tool names (not in TOOL_DEFINITIONS)
    tool_prefixes: tuple[str, ...] = ()    # dynamic tool-name prefixes (e.g. "forge__"): hidden/refused while labs is off OR the feature's own switch is off
    live_tools: tuple[str, ...] = ()       # fixed tool names with the same rule as tool_prefixes (hidden while labs OR the feature's own switch is off)


MANIFEST: tuple[LabsFeature, ...] = (
    LabsFeature("live_ingest", "Live camera feeds", "Let IRIS look at public live camera feeds.",
                tools=("list_feeds", "snapshot_feed", "describe_feed", "watch_feed", "live_view", "live_cams_list"),
                routes=("/api/livecams", "/api/live-ingest"), client_views=("live",), kill_switch="live_ingest_enabled"),
    LabsFeature("watches", "Watches", "Ask IRIS to keep an eye on a web page or a process and tell you when it changes.",
                tools=("watch_process", "watch_add", "watch_list", "watch_remove"), routes=("/api/watches",)),
    LabsFeature("edge_devices", "Edge devices", "Connect small sensor devices around the house.",
                tools=("sensor_history",), routes=("/api/edge", "/edge/v1")),
    LabsFeature("plan_cards", "Plan cards", "Multi-step plans that IRIS proposes before it acts.",
                tools=("plan_propose",), routes=("/api/plans",)),
    LabsFeature("research", "Research engine", "Long, multi-source research reports.",
                tools=("research_topic", "research_self")),
    LabsFeature("city_data", "City data", "Traffic, weather alerts and bus times for your area.",
                connector_tools=("city_conditions", "city_weather", "city_next_bus")),
    LabsFeature("study", "Study and courses", "Courses, flashcards, quizzes and assignment planning.",
                tools=("study_start", "study_stop", "study_report", "course_info", "course_add_syllabus",
                       "course_save_syllabus", "course_dates_to_calendar", "lecture_summarize", "cards_import",
                       "cards_draft", "cards_review", "cards_approve", "quiz_start", "quiz_step", "quiz_stop",
                       "assignments_list", "assignment_update", "plan_week", "plan_week_apply"),
                routes=("/api/study",), client_views=("courses", "assignments", "cards")),
    LabsFeature("homes", "Home scenes", "Smart-home scenes you describe in words.",
                tools=("scene_draft_from_text", "scene_list", "scene_run"), routes=("/api/scenes",),
                client_views=("scenes",)),
    LabsFeature("fpga", "Hardware wake-word board", "Use the experimental FPGA board to listen for the wake word.",
                tools=("serial_ports", "serial_read", "serial_write", "fpga_status", "serial_log"), kill_switch="uart_wake_port"),
    LabsFeature("mcp", "Add-on tool servers (MCP)", "Plug in third-party tool servers.",
                routes=("/api/mcp",), client_views=("section:mcp",), kill_switch="mcp_enabled", mcp=True),
    LabsFeature("github_write", "GitHub changes", "Let IRIS create issues and comments on GitHub (asks first).",
                connector_tools=("github_write",)),
    LabsFeature("wake_word", "Hey IRIS wake word", "Start listening when you say the wake phrase."),
    LabsFeature("phone_pwa", "Phone app", "Use IRIS from a phone browser."),
    LabsFeature("tool_forge", "Tool Workshop",
                "Let IRIS write and propose her own tools (experimental). Nothing she writes can run without your approval.",
                routes=("/api/forge",), client_views=("workshop",), kill_switch="forge_enabled",
                tool_prefixes=("forge__",),
                live_tools=("forge_search", "forge_draft", "forge_revise", "forge_list", "forge_show", "forge_test",
                            "forge_run", "forge_request_approval", "forge_retire")),   # F4-a management tools
    LabsFeature("self_automations", "Self-written automations", "Let IRIS propose new automations for itself.",
                routes=("/api/automation-proposals",), tools=("automation_propose",)),   # W6-05
)

_BY_ID = {f.id: f for f in MANIFEST}
HIDDEN_TOOLS: frozenset[str] = frozenset(t for f in MANIFEST for t in (*f.tools, *f.connector_tools))
ROUTE_PREFIXES: tuple[str, ...] = tuple(p for f in MANIFEST for p in f.routes)
FORGE_ROUTE_PREFIXES: tuple[str, ...] = tuple(p for f in MANIFEST if f.id == "tool_forge" for p in f.routes)
TOOL_PREFIXES: tuple[str, ...] = tuple(p for f in MANIFEST for p in f.tool_prefixes)
LIVE_TOOLS: frozenset[str] = frozenset(t for f in MANIFEST for t in f.live_tools)


def _forge_live() -> bool:
    """Labs on AND setting ``forge_enabled`` (the kill switch clears it; ``python -m hub kill``) AND env IRIS_FORGE != 0
    (the env check lives in ``hub.forge.enabled``). Never raises: any doubt is off."""
    try:
        if not enabled():
            return False
        from hub import settings
        return bool(settings.get("forge_enabled"))
    except Exception as exc:  # noqa: BLE001 - settings unreadable: the forge stays off
        log.debug("forge switch unreadable: %s", exc)
        return False


def _install_forge_provider() -> None:
    from hub import forge  # inert package: importing it registers nothing
    forge.set_enabled_provider(_forge_live)


_install_forge_provider()


def _prefix_hidden(name: str) -> bool:
    """True for a dynamic-prefix tool (``forge__x``) whose feature is not live. Unknown prefix families are not hidden."""
    if not isinstance(name, str):
        return False
    from hub.forge import fold_tool_name   # case / NFKC / zero-width / lookalike folded (SA-F1 #11)
    folded = fold_tool_name(name)
    for f in MANIFEST:
        if any(name.startswith(p) or folded.startswith(p) for p in f.tool_prefixes):
            if not enabled():
                return True
            if f.id == "tool_forge":
                from hub import forge
                return not forge.enabled()
    return False


def _live_tool_hidden(name: str) -> bool:
    """True for a fixed-name tool of a feature with its own live switch (the forge management tools) while labs is off or
    that switch is off. Names are folded like prefixes (case / width / zero-width / lookalikes)."""
    if not isinstance(name, str):
        return False
    from hub.forge import fold_tool_name
    folded = fold_tool_name(name)
    for f in MANIFEST:
        if folded in f.live_tools or name in f.live_tools:
            if not enabled():
                return True
            if f.id == "tool_forge":
                from hub import forge
                return not forge.enabled()
    return False


def enabled() -> bool:
    """Env ``IRIS_LABS`` wins; else the ``labs_enabled`` setting; default OFF. Never raises (unknown => off)."""
    env = os.environ.get(ENV, "").strip().lower()
    if env in ("1", "true", "on", "yes"):
        return True
    if env in ("0", "false", "off", "no"):
        return False
    try:
        from hub import settings
        return bool(settings.get(SETTING))
    except Exception as exc:  # noqa: BLE001 - settings not ready: stay hidden
        log.debug("labs setting unreadable: %s", exc)
        return False


def feature(fid: str) -> LabsFeature | None:
    return _BY_ID.get(fid)


def hides_tool(name: str) -> bool:
    """True when ``name`` is a labs tool and labs is off."""
    return (name in HIDDEN_TOOLS and not enabled()) or _prefix_hidden(name) or _live_tool_hidden(name)


def hides_mcp() -> bool:
    return not enabled() and any(f.mcp for f in MANIFEST)


def filter_definitions(defs: list[dict]) -> list[dict]:
    """Drop labs tools from a list of tool schemas while labs is off."""
    def _hidden_dyn(n: str) -> bool:
        return _prefix_hidden(n) or _live_tool_hidden(n)
    if enabled():
        if not TOOL_PREFIXES and not LIVE_TOOLS:
            return defs
        return [d for d in defs if not _hidden_dyn(d.get("function", {}).get("name", ""))]
    return [d for d in defs if d.get("function", {}).get("name") not in HIDDEN_TOOLS
            and not _hidden_dyn(d.get("function", {}).get("name", ""))]


def refusal(tool_name: str) -> str | None:
    """JSON error for a direct call of a hidden tool (a model can hallucinate a name it was never offered)."""
    if not hides_tool(tool_name):
        return None
    if _prefix_hidden(tool_name):
        return json.dumps({"error": f"{tool_name} is a forged tool and the Tool Forge is switched off."})
    if _live_tool_hidden(tool_name):
        return json.dumps({"error": f"{tool_name} is part of the Tool Forge, which is switched off."})
    return json.dumps({"error": f"{tool_name} is part of Labs, which is switched off. Turn it on in Settings > Labs."})


def path_hidden(path: str) -> bool:
    """404 for Labs REST prefixes while Labs is off, and for ``/api/forge`` while the forge itself is not live (Labs on
    but ``forge_enabled`` false, killed, or ``IRIS_FORGE=0``): a closed door looks like no door (SA-F1 #12)."""
    from urllib.parse import unquote
    low = unquote(unquote(path or "")).strip().lower()
    if any(low == p or low.startswith(p + "/") for p in FORGE_ROUTE_PREFIXES):
        from hub import forge
        if not enabled() or not forge.enabled():
            return True
    if enabled():
        return False
    return any(path == p or path.startswith(p + "/") for p in ROUTE_PREFIXES)


def _is_forge_path(path: str) -> bool:
    from urllib.parse import unquote
    low = unquote(unquote(path or "")).strip().lower()
    return any(low == p or low.startswith(p + "/") for p in FORGE_ROUTE_PREFIXES)


def path_hidden_pre_auth(path: str) -> bool:
    """What the middleware (which runs BEFORE auth) may 404. ``/api/forge`` is excluded: its router answers 401 to an
    unauthenticated caller whatever the Labs/forge state (no leak of whether the forge is on) and only an authenticated
    OWNER sees the 404 (``hub.forge.api._live`` runs after ``require_api_auth``, admin and ``owner_gate``)."""
    return path_hidden(path) and not _is_forge_path(path)


def public_manifest() -> dict:
    """What GET /api/labs returns and the app mirrors: no secrets, no paths."""
    return {"enabled": enabled(), "features": [
        {"id": f.id, "label": f.label, "blurb": f.blurb, "views": list(f.client_views)} for f in MANIFEST]}


class LabsRouteGate:
    """Pure ASGI middleware: 404 for labs REST prefixes while labs is off (a closed door looks like no door)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and path_hidden_pre_auth(scope.get("path", "")):
            body = b'{"detail":"Not Found"}'
            await send({"type": "http.response.start", "status": 404,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def _reachable_schemas(paths: dict, schemas: dict) -> dict:
    """The component schemas referenced (transitively) by ``paths``; everything else is omitted."""
    import json
    import re
    ref = re.compile(r'"#/components/schemas/([^"]+)"')
    todo, keep = list(ref.findall(json.dumps(paths))), set()
    while todo:
        n = todo.pop()
        if n in keep or n not in schemas:
            continue
        keep.add(n)
        todo.extend(ref.findall(json.dumps(schemas[n])))
    return {k: v for k, v in schemas.items() if k in keep}


def install(app) -> None:
    app.add_middleware(LabsRouteGate)
    _orig = app.openapi

    def _openapi() -> dict:      # /openapi.json and /docs must not advertise doors that are closed (evaluated per call)
        import copy
        schema = _orig()
        hidden = [p for p in schema.get("paths", {}) if path_hidden(p)]
        if not hidden:
            return schema
        out = copy.copy(schema)
        out["paths"] = {p: v for p, v in schema.get("paths", {}).items() if p not in hidden}
        comps = schema.get("components") or {}
        if isinstance(comps.get("schemas"), dict):          # F6-6: drop the models only the hidden routes used
            out["components"] = {**comps, "schemas": _reachable_schemas(out["paths"], comps["schemas"])}
        return out

    app.openapi = _openapi


def _router():
    from fastapi import APIRouter
    r = APIRouter(prefix="/api/labs")

    @r.get("")
    def get_labs() -> dict:
        return public_manifest()
    return r


router = _router()
