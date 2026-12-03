"""Generate docs/TOOLS.md from the live tool registry and the risk policy tables.

    python scripts/tools_doc.py            # rewrite docs/TOOLS.md
    python scripts/tools_doc.py --check    # exit 1 if docs/TOOLS.md is stale

The table is derived (names, descriptions, risk class, taint behavior) so it cannot
drift; only the "runs where" and "result taint" columns come from the small maps
below, and tests/test_tool_policy.py fails if a registered tool is missing from them.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = ROOT / "docs" / "TOOLS.md"

HUB = "hub machine"
TARGET = "target device (hub or any connected device via its agent)"
RUNS_ON = {
    "file_read": HUB, "file_write": HUB, "file_list": HUB, "file_search": HUB,
    "web_search": HUB, "web_fetch": HUB, "web_browse": HUB + " (headless Chromium)",
    "web_screenshot": HUB + " (headless Chromium)", "github": HUB + " (gh CLI)",
    "memory_write": HUB, "memory_recall": HUB, "memory_forget": HUB,
    "execute_command": TARGET, "run_python": HUB,
    "clipboard_read": HUB, "clipboard_write": HUB, "system_info": HUB, "notify": HUB,
    "timer_set": HUB, "timer_list": HUB, "timer_cancel": HUB, "watch_process": HUB, "watch_add": HUB, "plan_propose": HUB, "checkpoint_list": HUB, "checkpoint_rollback": HUB, "watch_list": HUB, "watch_remove": HUB, "schedule": HUB, "alarm_set": HUB, "alarm_list": HUB, "alarm_cancel": HUB, "ask_user": "the client the user is on",
    "window_list": HUB, "window_focus": HUB, "app_open": HUB, "look": HUB + " screen (or a saved web screenshot)",
    "media_control": TARGET, "volume": TARGET, "open_url": TARGET, "window_action": TARGET,
    "lock_screen": TARGET,
    "calendar_agenda": HUB + " (Google API)", "email_unread": HUB + " (Google API)",
    "email_search": HUB + " (Google API)",
    "process_list": TARGET, "process_stop": TARGET, "network_info": TARGET, "battery_info": TARGET,
    "power_action": TARGET, "set_setting": TARGET, "screenshot_save": TARGET,
    "docs_write": HUB + " (inside the file sandbox)", "pdf_text": HUB, "git_local": HUB + " (git CLI)",
    "http_request": HUB + " (SSRF-guarded)",
    "research_topic": HUB + " (subject policy gate)", "research_self": HUB + " (subject policy gate)",
    "math_cas": "hub (sympy child process)", "calculate": "hub (pure)", "convert": "hub (pure)", "date_math": "hub (pure)", "timezone_convert": "hub (pure)",
    **{t: HUB + " (inside the file sandbox)" for t in (
        "file_move", "file_copy", "file_rename", "file_delete", "zip_create", "zip_extract", "file_hash",
        "disk_usage", "find_duplicates")},
}
# What taint a tool's RESULT puts on the session ('-' = none).
RESULT_TAINT = {
    "research_topic": "web", "research_self": "web", "web_search": "web", "web_fetch": "web", "web_browse": "web", "web_screenshot": "web",
    "github": "private", "calendar_agenda": "private", "email_unread": "private",
    "email_search": "private", "pdf_text": "private", "git_local": "private", "http_request": "web", "file_read": "file/private (any file but one IRIS wrote, unchanged, in clean context)",
    "file_search": "file/private (same; a hit on a name too)",
}
# Study tools (NF-01/03/04)
RUNS_ON.update({
    **{t: HUB for t in ("course_info", "course_add_syllabus", "course_save_syllabus", "study_report", "cards_import",
                        "cards_draft", "cards_review", "cards_approve", "quiz_start", "quiz_step", "quiz_stop")},
    "study_start": TARGET, "study_stop": TARGET, "course_dates_to_calendar": HUB + " (Google API)",
})
RESULT_TAINT.update({t: "file (syllabus / card text)" for t in ("course_info", "course_add_syllabus", "cards_review", "quiz_start", "quiz_step", "quiz_stop")})
# Scenes (NF-08)
RUNS_ON.update({t: HUB for t in ("scene_draft_from_text", "scene_list", "scene_run")})
RUNS_ON.update({t: HUB for t in ("handoff_to", "handoff_status")})   # R2-01 H1
RUNS_ON.update({t: HUB for t in ("capture", "capture_list")})   # R2-02 Q2
RUNS_ON.update({"lecture_summarize": HUB})   # R2-04 P1
RESULT_TAINT.update({"lecture_summarize": "file (notes / OCR / transcript)"})
RESULT_TAINT.update({"describe_feed": "stream (strict)", "watch_feed": "stream (strict, list only)"})   # live ingest
# R2-03 M2 mail drafts, R2-05 A2 planner, R2-07 L2 screen explain, R2-09 D2 machine health
RUNS_ON.update({t: HUB for t in ("mail_draft_create", "mail_drafts_list", "mail_draft_discard", "assignments_list",
                                 "assignment_update", "screen_explain")})
RUNS_ON.update({t: HUB + " (Google API)" for t in ("mail_draft_reply", "mail_drafts_push", "mail_batch_send",
                                                   "plan_week", "plan_week_apply")})
RUNS_ON.update({"machine_health": TARGET})
RUNS_ON.update({t: "client viewer (hub only picks the entry)" for t in ("live_view", "live_cams_list")})   # live view
RUNS_ON.update({t: HUB + " (guarded fetch of public feeds; frames in RAM only)" for t in (
    "list_feeds", "snapshot_feed", "describe_feed", "watch_feed")})   # live ingest
RUNS_ON.update({"explain_action": HUB})   # R16 (reads the journal/audit log; result text is allow-pattern composed)
RESULT_TAINT.update({t: "private" for t in ("mail_draft_reply", "mail_drafts_list", "assignments_list", "plan_week",
                                            "screen_explain")})
# Google connector tools (hub/connectors/google/policy.py is the single source of truth)
from hub.connectors.google import policy as _gpolicy  # noqa: E402

RUNS_ON.update({t: HUB + " (Google API)" for t in sorted(_gpolicy.ALL_TOOLS)})
RESULT_TAINT.update({t: "private" for t in sorted(_gpolicy.TAINTING)})
# City conditions connector (hub/connectors/city): public read-only conditions, results are untrusted web text.
from hub.connectors.city import TOOL_DEFINITIONS as _CITY_DEFS  # noqa: E402

RUNS_ON.update({d["function"]["name"]: HUB + " (public TxDOT / NWS / Code Maroon / GTFS, allowlisted hosts)"
                for d in _CITY_DEFS})
RESULT_TAINT.update({d["function"]["name"]: "private" for d in _CITY_DEFS})
# Weather connector (hub/connectors/weather): Open-Meteo, the place name leaves the machine; results are untrusted text.
from hub.connectors.weather import TOOL_DEFINITIONS as _WEATHER_DEFS  # noqa: E402

RUNS_ON.update({d["function"]["name"]: HUB + " (Open-Meteo: sends the place or rounded coordinates)"
                for d in _WEATHER_DEFS})
RESULT_TAINT.update({d["function"]["name"]: "private" for d in _WEATHER_DEFS})
# Canvas connector (hub/connectors/canvas): read-only school data, results are private (teacher-authored text).
from hub.connectors.canvas import TOOL_DEFINITIONS as _CANVAS_DEFS  # noqa: E402

RUNS_ON.update({d["function"]["name"]: HUB + " (the one configured Canvas host, read-only)" for d in _CANVAS_DEFS})
RESULT_TAINT.update({d["function"]["name"]: "private" for d in _CANVAS_DEFS})
# Goal loop (R08, hub/tools/goal_tools.py): extension tools, listed here so the doc shows their risk class.
from hub.tools.goal_tools import DEFINITIONS as _GOAL_DEFS  # noqa: E402

RUNS_ON.update({d["function"]["name"]: HUB + (" (own goal only)" if d["function"]["name"] == "goal_checkpoint" else "")
                for d in _GOAL_DEFS})
# Marks that depend on what the result quotes (hub/tools/result_taint.py: PROVENANCE and the newer SELF cases).
RESULT_TAINT.update({
    "alarm_list": "private (alarms named after a calendar event)", "alarm_set": "private (named after a calendar event)",
    "capture_list": "file (captures posted over the API)", "mail_batch_send": "private (provider errors)",
    "mail_drafts_push": "private (same)", "timer_list": "file/private (set while outside text was in context)",
    "timer_cancel": "file/private (same)", "watch_list": "web/file/private (change excerpts; drafted watches)",
    "scene_run": "as the failed step", "file_delete": "file (a deleted link's target)",
    "forge_search": "file/private (imported or tainted drafts)", "forge_list": "file/private (same)",
    "forge_test": "file/private (same)",
})
UNKNOWN = "?"


def _hub_marked(tool: str) -> str | None:
    """The level the hub itself puts on this tool's results (hub/tools/result_taint.py ALWAYS / ON_SUCCESS)."""
    from hub.tools import result_taint
    return result_taint.ALWAYS.get(tool) or result_taint.ON_SUCCESS.get(tool)


def _declared_text(tool: str, field: str) -> str | None:
    """A per-family declaration's text (hub/tools/policy_decl.py), consulted after the maps above."""
    from hub.tools import policy_decl
    decl = policy_decl.get(tool)
    return getattr(decl, field) if decl is not None else None


def _declared(tool: str) -> str | None:
    text = _declared_text(tool, "result_taint")
    return None if text == "-" else text           # a family's "-" must not hide a mark the hub adds


def _first_sentence(text: str) -> str:
    text = " ".join(str(text).split())
    for i, ch in enumerate(text):
        if ch in ".!" and (i + 1 == len(text) or text[i + 1] == " ") and i > 25:
            return text[: i + 1]
    return text


def _asks(tool: str) -> str:
    from hub.agent import risk
    from hub.tools import policy_decl
    if tool in ("lock_screen", "file_delete", "process_stop", "power_action", "course_save_syllabus",
                "course_dates_to_calendar", "cards_approve"):
        return "always"
    if tool in ("file_move", "file_copy", "file_rename", "zip_extract", "docs_write"):
        return "unless entirely inside the scratch folder"
    if tool == "scene_run":
        return "first run, and again after any edit (full step list shown); each step then passes its own gate"
    if tool in _gpolicy.WRITE_TOOLS:
        return "always (every call; outbound/sharing/RSVP use the strict card)"
    if tool == "zip_create":
        return "no (only ever writes a new file; never overwrites)"
    if tool == "http_request":
        return "unless a GET/HEAD to a host already in the request/search context"
    if tool == "set_setting":
        return "no (dark_mode / do_not_disturb are instantly reversible)"
    if tool == "window_action":
        return "action=close"
    if tool == "open_url":
        return "unless the site was named in the request"
    if tool in risk.ACTION_TOOLS:
        return "when risk is destructive/outbound/spend (declared or detected)"
    if tool in risk.GATED_BY_DESIGN:
        return "no"
    decl = policy_decl.get(tool)
    if decl is not None and decl.static_assess is not None:
        return "when the call's arguments make it risky (derived from the arguments, never model-declared)"
    return "no"


_UNDER_TAINT = {
    "read_only": "free / free",
    "low_ok": "free / asks",
    "arg": "free if args are safe / asks",
    "action": "asks unless args are safe (see policy) / asks",
    "gated": "asks / asks",
    "connector_auto": "free / free",
}


def rows() -> list[dict]:
    from hub.agent import risk
    from hub.connectors.registry import registry as _conn_registry
    _conn_registry.discover()          # connector tools (city_*) are classified from their manifests
    from hub.tools import registry
    out = []
    for t in list(registry.TOOL_DEFINITIONS) + list(_CITY_DEFS) + list(_WEATHER_DEFS) + list(_CANVAS_DEFS) + list(_GOAL_DEFS):
        f = t["function"]
        name = f["name"]
        cls = risk.policy_class(name) or UNKNOWN
        taint = _UNDER_TAINT.get(cls, UNKNOWN)
        if name in ("execute_command",):
            taint = "free if classified read-only / asks"
        if name in ("run_python", "schedule", "app_open", "file_write", "web_fetch") and cls == "action":
            taint = {"run_python": "asks / asks", "schedule": "asks / asks",
                     "app_open": "free for a plain app name / asks",
                     "file_write": "free inside the scratch dir / asks",
                     "web_fetch": "free for a plain https URL on a known host / asks"}[name]
        if name == "http_request":
            taint = "free for a plain GET (no headers/body) to a known host / asks"
        if name in ("web_browse", "web_screenshot", "open_url"):
            taint = "free for a plain https URL on a known host / asks"
        if name == "volume":
            taint = "free if set <= 80 or steps <= 5 / asks"
        if name == "window_action":
            taint = "free unless action=close / asks"
        out.append({
            "name": name,
            "what": _first_sentence(f.get("description", "")),
            "runs": RUNS_ON.get(name) or _declared_text(name, "runs_on") or UNKNOWN,
            "asks": _asks(name),
            "taint_policy": f"{cls}: {taint}" if cls != UNKNOWN else UNKNOWN,
            "result": (RESULT_TAINT.get(name) or _declared(name) or _hub_marked(name) or "-"),
        })
    return out


def render() -> str:
    lines = [
        "# IRIS tool matrix",
        "",
        "Generated by `python scripts/tools_doc.py` from the live registry and `hub/agent/risk.py`;"
        " do not edit by hand (`tests/test_tool_policy.py` fails when it is stale).",
        "",
        "- **Asks (normal)**: needs the user's approval even when nothing suspicious is in context, in a turn you"
        " are watching. Your own guard rules can add a card or refuse a call.",
        "- **While tainted (low / strict)**: behavior once outside text is in the task or the recent session:"
        " *low* = web results, the clipboard, file, window and process names, the content of any file except one"
        " IRIS itself wrote (unchanged, with no outside text in context) and requests made by voice; *strict* = email,"
        " calendar and other private account data, GitHub, Office and PDF documents, files in download or inbox"
        " folders, live video and unknown sources.",
        "- **Work nobody is watching** (scheduled tasks, goals, triggers, actions IRIS starts itself) is decided by"
        " `hub/autonomy/gate.py`, and is not limited to read-only tools. With the default autonomy levels and no"
        " outside text, looking (including read-only shell commands), notifications and timers, web fetching and"
        " browsing and writing in the scratch folder run without a card; desktop actions, your files, other shell"
        " commands and Python, and memory changes ask; creating schedules, alarms and routines is refused. Deleting,"
        " sending and spending ask every time. Outside text applies the taint rules first, and in these runs most tool"
        " output counts as outside text. Raising a level or granting a standing permission loosens the defaults. A"
        " proactive suggestion you accept is stricter: with no outside text, everything except read-only tools and"
        " `notify` asks (unless the `allow_autonomous_exec` setting is on).",
        "- **Result taint**: the source a tool's output marks the session with (the tool itself, or the table in"
        " `hub/tools/result_taint.py`). Most error results are marked too. In a turn you are watching, the output of"
        " a shell command or Python snippet and recalled memory are not marked.",
        "",
        "| Tool | What it does | Runs where | Asks (normal) | While tainted (low / strict) | Result taint |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows():
        cells = [f"`{r['name']}`", r["what"], r["runs"], r["asks"], r["taint_policy"], r["result"]]
        lines.append("| " + " | ".join(c.replace("|", "\\|") for c in cells) + " |")
    lines += ["", "Policy classes: `read_only` (READ_ONLY_TOOLS), `low_ok` / `arg` (TAINT_POLICY), `action`"
              " (ACTION_TOOLS, carries a `risk` param), `gated` (GATED_BY_DESIGN).", ""]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    text = render()
    if "--check" in argv:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current.replace("\r\n", "\n") != text:
            print("docs/TOOLS.md is stale: run python scripts/tools_doc.py")
            return 1
        return 0
    OUT.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
