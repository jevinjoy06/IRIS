"""Print every tool IRIS has today, one row each, straight from the live registry (never goes stale).

    python scripts/tools_inventory.py            # markdown table
    python scripts/tools_inventory.py --json     # JSON list (for scripts / the forge's name-shadowing check)
    python scripts/tools_inventory.py --summary  # counts per module / risk / policy class

Columns: name, module (the code that runs it), risk (``risk.assess`` with empty args: ``model`` = the call declares
it, ``args`` = derived from the arguments, ``auto|ask|never`` = connector manifest), policy (the taint class from
``risk.policy_class``), surface (where it runs, from ``scripts/tools_doc.RUNS_ON`` / connector id), egress
(``hub.connectors.egress.egress_class``) and labs (the Labs feature that hides it, if any).

Dynamic per-install tools (``skill__*``, ``mcp__*``, forged tools) are NOT listed: they depend on what the owner
approved/connected; ``GET /api/skills`` and ``GET /api/mcp`` show those. Read-only: run as a script it points the
hub at a throwaway database, so nothing is written to hub/iris.db.
"""
from __future__ import annotations

import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

# Core tools dispatched inline by hub/tools/registry.py: name -> implementing module.
_CORE_MODULE = {
    "file_read": "hub.tools.file_system", "file_write": "hub.tools.file_system", "file_list": "hub.tools.file_system",
    "file_search": "hub.tools.file_search", "web_search": "hub.tools.web_search", "web_fetch": "hub.tools.web_fetch",
    "memory_write": "hub.memory", "memory_forget": "hub.memory", "memory_recall": "hub.memory",
    "execute_command": "hub.tools.remote_exec", "clipboard_read": "hub.tools.clipboard",
    "clipboard_write": "hub.tools.clipboard", "system_info": "hub.tools.system_info",
    "notify": "hub.tools.notifications", "timer_set": "hub.tools.timers", "timer_list": "hub.tools.timers", "timer_cancel": "hub.tools.timers", "window_list": "hub.tools.window_control",
    "window_focus": "hub.tools.window_control", "app_open": "hub.tools.window_control",
    "run_python": "hub.tools.run_python", "ask_user": "hub.tools.ask_user", "schedule": "hub.scheduler",
    "alarm_set": "hub.alarms", "alarm_list": "hub.alarms", "alarm_cancel": "hub.alarms", "look": "hub.tools.look",
    "web_browse": "hub.tools.browse", "web_screenshot": "hub.tools.browse", "github": "hub.tools.github_read",
}


def _isolate_db() -> None:
    """Point the hub at a throwaway database so listing tools can never write to the real one."""
    from hub import memory
    memory._DB_PATH = Path(tempfile.mkdtemp(prefix="iris-inventory-")) / "inventory.db"
    memory.init_db()


def _module_of(name: str) -> str:
    from hub.tools import devtools, extra, registry, research_tools
    if name in _CORE_MODULE:
        return _CORE_MODULE[name]
    if name in extra._OWNER:
        return extra._OWNER[name].__name__
    if name in devtools.DEVTOOL_NAMES:
        return "hub.tools.devtools"
    if name in research_tools.RESEARCH_TOOL_NAMES:
        return "hub.tools.research_tools"
    ext = registry._EXTENSION_DISPATCH.get(name)
    if ext is not None:
        return getattr(ext, "__module__", None) or "?"
    fn = registry.GOOGLE_DISPATCH.get(name)
    if fn is not None:
        return getattr(fn, "__module__", "hub.connectors.google")
    return "?"


def _risk_of(name: str) -> str:
    from hub.agent import risk
    if name in risk.ACTION_TOOLS:
        return "model"
    if name in risk._STATIC_ASSESS:
        return "args"
    from hub.tools import policy_decl
    _d = policy_decl.get(name)
    if _d is not None:                      # W0-a: a declared tool never trusts a model-declared risk
        return "args" if _d.static_assess is not None else "none"
    try:
        return risk.assess(name, {})[0]
    except Exception:  # noqa: BLE001 - an assessor that needs real args: it is argument-derived
        return "args"


def _all_definitions(conn_registry) -> list[dict]:
    """Every static tool schema: the registry table, goal tools, tools added via ``registry.register_extension`` and
    whatever ``active_tool_definitions()`` offers beyond those (SA-W0 I1). Dynamic per-install tools (``mcp__*``,
    ``skill__*``) and connector tools (listed from their manifests) are excluded."""
    from hub.tools import goal_tools, registry
    defs = list(registry.TOOL_DEFINITIONS) + list(goal_tools.DEFINITIONS) + list(registry._EXTENSION_DEFS)
    try:
        defs += list(registry.active_tool_definitions())
    except Exception:  # noqa: BLE001 - a registry that cannot list itself must not hide the static tables
        pass
    out = []
    for d in defs:
        n = d["function"]["name"]
        if n.startswith(("mcp__", "skill__", "forge__")):
            continue
        try:
            if conn_registry.is_connector_tool(n):
                continue
        except Exception:  # noqa: BLE001
            pass
        out.append(d)
    return out


def rows() -> list[dict]:
    import tools_doc
    from hub import labs
    from hub.agent import risk
    from hub.autonomy import domains
    from hub.connectors import egress
    from hub.connectors.registry import registry as conn_registry
    doc_rows = {r["name"]: r for r in tools_doc.rows()}     # also runs connector discovery
    labs_of = {t: f.id for f in labs.MANIFEST for t in (*f.tools, *f.connector_tools)}
    out: list[dict] = []
    seen: set[str] = set()
    from hub.tools import goal_tools, policy_decl, registry
    for d in _all_definitions(conn_registry):
        name = d["function"]["name"]
        if name in seen:
            continue
        seen.add(name)
        doc = doc_rows.get(name, {})
        out.append({"name": name, "module": "hub.tools.goal_tools" if name in {
            g["function"]["name"] for g in goal_tools.DEFINITIONS} else _module_of(name),
            "risk": _risk_of(name), "policy": risk.policy_class(name) or "UNCLASSIFIED",
            "surface": doc.get("runs", "hub machine"), "egress": egress.egress_class(name),
            "domain": domains.domain_of(name, {}, "none"), "labs": labs_of.get(name, ""),
            "egress_declared": name in egress.BUILTIN_EGRESS or name in egress.CONNECTOR_CLOUD_TOOLS
            or policy_decl.get(name) is not None,
            "domain_declared": domains.is_classified(name)})
    for c in conn_registry.all():
        m = c.manifest
        for spec in m.tools:
            if spec.name in seen:
                continue
            seen.add(spec.name)
            out.append({"name": spec.name, "module": type(c).__module__, "risk": spec.risk,
                        "policy": risk.policy_class(spec.name) or f"connector_{spec.risk}",
                        "surface": f"connector:{m.id} ({spec.cap})", "egress": "cloud" if m.is_cloud else "local",
                        "domain": domains.domain_of(spec.name, {}, "none"), "labs": labs_of.get(spec.name, ""),
                        "egress_declared": True, "domain_declared": True})
    return out


def render_markdown(data: list[dict]) -> str:
    lines = ["| Tool | Module | Risk | Policy | Surface | Egress | Domain | Labs |", "|---|---|---|---|---|---|---|---|"]
    for r in data:
        cells = [f"`{r['name']}`", r["module"], r["risk"], r["policy"], r["surface"], r["egress"],
                 r.get("domain", "?"), r["labs"] or "-"]
        lines.append("| " + " | ".join(str(c).replace("|", "\\|") for c in cells) + " |")
    return "\n".join(lines)


def summary(data: list[dict]) -> dict:
    return {"total": len(data), "by_policy": dict(Counter(r["policy"] for r in data)),
            "by_risk": dict(Counter(r["risk"] for r in data)), "by_egress": dict(Counter(r["egress"] for r in data)),
            "by_module": dict(Counter(r["module"] for r in data))}


def problems(data: list[dict]) -> list[str]:
    """Everything that must fail CI: a tool with no risk class, no module, no explicit egress class or domain
    (they would silently default to the strictest class, hiding the omission), or an invalid declaration."""
    out = []
    for r in data:
        n = r["name"]
        if r["policy"] == "UNCLASSIFIED":
            out.append(f"{n}: no risk-policy class (READ_ONLY_TOOLS / TAINT_POLICY / GATED_BY_DESIGN / policy_decl)")
        if r["module"] == "?":
            out.append(f"{n}: inventory cannot tell which module runs it")
        if r.get("egress_declared") is False:
            out.append(f"{n}: no explicit egress class (BUILTIN_EGRESS / policy_decl); it defaults to cloud")
        if r.get("domain_declared") is False:
            out.append(f"{n}: no explicit autonomy domain (TOOL_DOMAINS / policy_decl); it defaults to exec")
        if r["surface"] in ("?", ""):
            out.append(f"{n}: no 'runs on' text (tools_doc.RUNS_ON / policy_decl)")
    from hub.tools import policy_decl
    out += [f"declaration: {p}" for p in policy_decl.check_all()]
    return out


def main(argv: list[str]) -> int:
    _isolate_db()
    data = rows()
    if "--json" in argv:
        print(json.dumps(data, indent=1))
    elif "--summary" in argv:
        print(json.dumps(summary(data), indent=1))
    else:
        print(render_markdown(data))
    found = problems(data)
    for p in found:
        print("PROBLEM: " + p, file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
