"""W6-05 IRIS self tools: she can answer "is everything ok?", "cancel that reminder" and "undo that" herself.

``iris_security_report``, ``models_status``, ``confirm_stats``, ``backup_check`` (read), ``schedule_cancel``,
``undo_last`` (gated), ``stopwatch`` (low_ok, in-memory) and ``automation_propose`` (gated, Labs ``self_automations``).

Rules that carry the safety argument:

* Hub internals are read only through their public functions (``killswitch.status``, ``grants.list_grants``,
  ``approvals.list_approvals``, ``models.health``, ``confirm_stats.compute``, ``backup.list_backups`` ...). A probe that
  fails reports ``unknown`` (never a guess, never a stack trace).
* Results are plain-English and structured so the model can read them out: an ``overall`` verdict, ``findings`` and a
  ``needs_owner`` list of things only the owner can decide. Nothing here approves, resumes, re-enables or changes a
  setting; "needs the owner" always means "show a card / tell the owner", never "do it".
* ``iris_security_report`` never prints a secret: the token is reduced to a strength CLASS (``not_set`` | ``weak`` |
  ``fair`` | ``strong``), never its value, length or source. No device names, addresses, grant scopes or rule text.
* Admin data and non-owner principals: only an attended, typed, user-initiated turn is the "owner view" (per-area
  findings, tool names, counts). Voice, unattended, autonomous or context-less calls get the coarse ``summary`` view
  (overall verdict and counts only), because a voice can be anyone in the room and a background task is not the owner.
* ``schedule_cancel`` and ``undo_last`` are ``gated`` (the owner's card is the control). The inverse of an undo is run by
  ``hub.autonomy.undo.run``, which sends it through the gate again as an ordinary attended-user call and, when the gate
  asks, through a proactive Approve card; this module never answers a card (catalog 4.14). Protected schedules are never
  cancelled here. Stored goal text and journal arguments are never echoed (they can hold hostile text).
* ``automation_propose`` is hidden and refused unless Labs is on (``self_automations``), refused under ANY taint, in
  voice turns and in unattended tasks, and only stores a PENDING proposal (rendered back as a sentence). Accepting is an
  owner REST action; this module neither imports nor names it.
* No network, no process, no file write. ``stopwatch`` keeps a few named stopwatches in memory (lost on restart).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from hub import clock, text_safety
from hub.tools import policy_decl

log = logging.getLogger("iris.tools.iris_tools")

MAX_SINCE_S = 30 * 86400
MAX_TOP = 5
MAX_STOPWATCHES = 8
MAX_LAPS = 50
MAX_TEXT = 500
BACKUP_FRESH_H = 36.0
BACKUP_STALE_H = 72.0
_BACKUP_NAME = re.compile(r"^iris-(\d{8})-(\d{6})\.db$")
_ID = re.compile(r"[0-9]{1,18}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,39}")
SCHEDULE_KINDS = ("schedule", "alarm")

TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "iris_security_report",
        "description": ("Check IRIS's own safety and health and answer 'is everything ok?', 'am I secure?', 'is anything "
                        "wrong with you?', 'security check'. Covers the access token (strength only, never the value), who "
                        "can reach the hub, the pause/kill switches, automatic permissions and rules, waiting approvals, "
                        "connected devices, Labs and backups. Returns an overall verdict, findings, and a needs_owner list "
                        "of things only the owner can decide: read those out and tell the owner. Never approve or change "
                        "anything yourself."),
        "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {
        "name": "models_status",
        "description": ("Which AI models IRIS is using right now and whether they are healthy: the model for each job "
                        "(fast, agent, code, vision), which are loaded in memory, which model answered last, and whether "
                        "Ollama is reachable. Use for 'which model are you using?', 'why are you slow?', 'are your "
                        "models loaded?', 'is Ollama up?'."),
        "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {
        "name": "confirm_stats",
        "description": ("How often IRIS asked the owner to confirm things and how it went: asked, approved, denied, "
                        "timed out, and which tools ask most. Use for 'how often do you ask me?', 'why do you keep asking "
                        "for approval?', 'did I miss any approvals?'. Report cards that went unanswered to the owner."),
        "parameters": {"type": "object", "properties": {
            "since": {"type": "string", "description": "Window like 90m, 24h or 7d (default 24h, max 30d)"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "backup_check",
        "description": ("Are IRIS's backups fresh? Reports the newest daily backup of IRIS's own database (age, how many "
                        "are kept) and whether the Windows File History service is on. Use for 'is my data backed up?', "
                        "'when was the last backup?'. If backups are stale or missing, tell the owner."),
        "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {
        "name": "schedule_cancel",
        "description": ("Cancel one of IRIS's scheduled tasks or reminders: 'cancel that reminder', 'stop the daily "
                        "check', 'never mind the 5pm reminder'. First call schedule_list to find the id (use kind "
                        "'alarm' for an alarm id). Asks the owner to confirm. Protected schedules cannot be cancelled "
                        "here. Tell the owner what you cancelled."),
        "parameters": {"type": "object", "properties": {
            "id": {"type": "string", "description": "Schedule or alarm id from schedule_list (digits)"},
            "kind": {"type": "string", "enum": list(SCHEDULE_KINDS), "description": "schedule (default) or alarm"}},
            "required": ["id"]}}},
    {"type": "function", "function": {
        "name": "undo_last",
        "description": ("Undo the last thing IRIS did when that action can be reversed: 'undo that', 'put it back', "
                        "'take that back', 'revert that'. Optionally a specific journal_id. Irreversible actions (sent "
                        "email, deleted files) cannot be undone and the answer says so. The reversal itself still asks "
                        "the owner to approve when it needs to, and an undo requested by voice is confirmed on screen."),
        "parameters": {"type": "object", "properties": {
            "journal_id": {"type": "integer", "description": "Specific action id; omit for the most recent"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "stopwatch",
        "description": ("Start, lap, check or stop a stopwatch: 'start a stopwatch', 'time how long this takes', 'lap', "
                        "'how long has it been?', 'stop the stopwatch'. Several can run under different names "
                        "(default name 'default'). Kept in memory only; a hub restart clears them."),
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["start", "lap", "status", "stop", "reset"]},
            "name": {"type": "string", "description": "Stopwatch name (default 'default')"}},
            "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "automation_propose",
        "description": ("Suggest a new automation for the owner to review, e.g. 'every weekday at 8 remind me to check my "
                        "calendar'. Only creates a PENDING proposal shown to the owner as a sentence; nothing runs until "
                        "the owner accepts it in Settings. Needs Labs 'Self-written automations'. Refused while outside "
                        "content (web, email, files, voice) is in play."),
        "parameters": {"type": "object", "properties": {
            "description": {"type": "string", "description": "What the automation should do and when (plain words)"}},
            "required": ["description"]}}},
]
TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)
# Security posture, approval history and backup state are point-in-time and sensitive: never into fact extraction.
TRANSIENT_NAMES = TOOL_NAMES

_READ = ("iris_security_report", "models_status", "confirm_stats", "backup_check")
for _n in sorted(TOOL_NAMES):
    if _n in _READ:
        policy_decl.declare(_n, policy_decl.ToolPolicy(
            policy="read_only", egress="local", domain="observe",
            runs_on="hub machine (reads its own state; models_status asks local Ollama)", result_taint="-"))
    elif _n == "stopwatch":
        policy_decl.declare(_n, policy_decl.ToolPolicy(
            policy="low_ok", egress="local", domain="notify", runs_on="hub machine (in-memory stopwatches)"))
    else:
        policy_decl.declare(_n, policy_decl.ToolPolicy(
            policy="gated", egress="local", domain="automation",
            runs_on="hub machine (its own schedules, undo journal and proposals)"))


# ---------------------------------------------------------------------------------------------------- helpers
def _clean(value: object, limit: int = 120) -> str:
    s = re.sub(r"[\x00-\x1f\x7f-\x9f  ]+", " ", text_safety.strip(value)).strip()
    return s if len(s) <= limit else s[:limit - 1] + "..."


def _ctx() -> Any:
    try:
        from hub.autonomy import plans
        return plans.current_context()
    except Exception:  # noqa: BLE001 - cannot tell: not the owner
        return None


def _owner_present() -> bool:
    """Attended, user-initiated, not autonomous (typed or spoken). No context at all is NOT present (fail closed)."""
    c = _ctx()
    return bool(c and c.attended and c.initiator == "user" and not c.autonomous)


def _owner_view() -> bool:
    """Detail level for admin data: only a present owner on a typed turn; a voice can be anyone in the room."""
    c = _ctx()
    return _owner_present() and not bool(getattr(c, "voice", False))


def _taint() -> str:
    try:
        from hub.autonomy import taintscope
        return taintscope.creator_level.get()
    except Exception:  # noqa: BLE001
        return "strict"


def _safe(fn: Callable[[], Any], default: Any = None) -> Any:
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - one broken probe must not hide the rest
        log.debug("self probe failed: %s", type(e).__name__)
        return default


def _finding(area: str, status: str, note: str, owner: bool = False) -> dict:
    return {"area": area, "status": status, "note": note, **({"needs_owner": True} if owner else {})}


_RANK = {"ok": 0, "info": 0, "unknown": 1, "attention": 2, "problem": 3}


def _overall(findings: list[dict]) -> str:
    worst = max((_RANK.get(f["status"], 1) for f in findings), default=0)
    return {0: "ok", 1: "attention", 2: "attention", 3: "problem"}[worst]


def _now() -> datetime:
    return clock.get().now().astimezone(timezone.utc)


# ---------------------------------------------------------------------------------------- iris_security_report
def token_strength(token: str | None) -> str:
    """Strength CLASS of the access token. The value, its length and its source are never reported."""
    t = (token or "").strip()
    if not t:
        return "not_set"
    if len(t) < 32 or len(set(t)) < 8:
        return "weak"
    if len(t) >= 43 and len(set(t)) >= 16:
        return "strong"
    return "fair"


def _f_token() -> dict:
    cls = token_strength(os.environ.get("IRIS_TOKEN"))
    if cls == "strong":
        return _finding("access_token", "ok", "The access token is strong.")
    if cls == "not_set":
        return _finding("access_token", "attention",
                        "No access token is set, so only this machine can use IRIS; other devices cannot connect.", True)
    return _finding("access_token", "problem" if cls == "weak" else "attention",
                    f"The access token is {cls}. The owner should generate a new one (python scripts/setup.py --force).", True)


def _f_exposure() -> dict:
    from hub import net_bind
    hosts = _safe(lambda: set(net_bind.bound_hosts()), None)
    if not hosts:
        return _finding("network_exposure", "unknown", "I cannot tell which addresses the hub is listening on.")
    wide = {"0.0.0.0", "::", ""}
    lo = {"127.0.0.1", "::1", "localhost"}
    if hosts & wide:
        return _finding("network_exposure", "problem", "The hub is listening on every network interface.", True)
    if hosts <= lo:
        return _finding("network_exposure", "ok", "The hub only listens on this machine.")
    if all(h in lo or net_bind.is_tailscale_ip(h) for h in hosts):
        return _finding("network_exposure", "ok", "The hub listens on this machine and on the private Tailscale network.")
    return _finding("network_exposure", "attention", "The hub listens on a local network address as well as this machine.", True)


def _f_switches() -> list[dict]:
    out = []
    from hub import kill
    st = _safe(kill.status, None)
    if st is None:
        out.append(_finding("kill_switch", "unknown", "I cannot read the kill switch."))
    elif st.get("killed"):
        out.append(_finding("kill_switch", "attention",
                            "The kill switch is on: autonomy, proactive features and connectors are paused. Only the owner "
                            "can resume them.", True))
    elif (st.get("autonomy") or {}).get("paused"):
        out.append(_finding("autonomy", "attention", "Autonomy is paused. Only the owner can resume it.", True))
    else:
        out.append(_finding("autonomy", "ok", "Autonomy is running normally and the kill switch is off."))
    from hub import settings
    if _safe(lambda: bool(settings.get("allow_autonomous_exec")), False):
        out.append(_finding("autonomous_exec", "attention",
                            "Background tasks are allowed to run commands without asking. The owner may want to review that.", True))
    from hub.connectors import egress
    lo = _safe(egress.local_only, None)
    if lo:
        out.append(_finding("local_only", "info", "Local-only mode is on: nothing leaves this machine."))
    return out


def _f_grants_rules() -> list[dict]:
    out = []
    from hub.autonomy import grants, triggers
    g = _safe(lambda: len(grants.list_grants()), None)
    if g is None:
        out.append(_finding("permissions", "unknown", "I cannot read the standing permissions."))
    elif g:
        out.append(_finding("permissions", "info", f"{g} standing permission(s) let me act without asking in set cases."))
    else:
        out.append(_finding("permissions", "ok", "No standing permissions: I ask each time."))
    rules = _safe(lambda: triggers.list_rules(), None)
    if rules is None:
        out.append(_finding("automation_rules", "unknown", "I cannot read the automation rules."))
    else:
        tripped = sum(1 for r in rules if r.get("status") == "tripped")
        enabled = sum(1 for r in rules if r.get("status") == "enabled")
        if tripped:
            out.append(_finding("automation_rules", "attention",
                                f"{tripped} automation rule(s) were stopped by their safety limit and need the owner to look at them.", True))
        else:
            out.append(_finding("automation_rules", "ok", f"{enabled} automation rule(s) enabled, none tripped."))
    return out


def _f_approvals() -> dict:
    from hub.autonomy import approvals
    n = _safe(lambda: len(approvals.list_approvals("pending", 500)), None)
    if n is None:
        return _finding("approvals", "unknown", "I cannot read the waiting approvals.")
    if n:
        return _finding("approvals", "attention", f"{n} approval(s) are waiting for the owner to answer.", True)
    return _finding("approvals", "ok", "Nothing is waiting for approval.")


def _f_devices() -> dict:
    from hub import devices
    n = _safe(lambda: len(devices.list_connected()), None)
    if n is None:
        return _finding("devices", "unknown", "I cannot list connected devices.")
    return _finding("devices", "info", f"{n} device(s) connected right now.")


def _f_labs() -> dict:
    from hub import labs
    on = _safe(labs.enabled, None)
    if on is None:
        return _finding("labs", "unknown", "I cannot tell whether Labs is on.")
    return _finding("labs", "info", "Labs (experimental features) is " + ("on." if on else "off."))


def _f_backup() -> dict:
    b = _backup_summary()
    return _finding("backups", b["status"], b["note"], b["status"] in ("attention", "problem"))


def _security_report(args: dict) -> dict:
    findings = [_f_token(), _f_exposure(), *_f_switches(), *_f_grants_rules(), _f_approvals(), _f_devices(), _f_labs(),
                _f_backup()]
    overall = _overall(findings)
    need = [f for f in findings if f.get("needs_owner")]
    if _owner_view():
        return {"ok": True, "view": "owner", "overall": overall, "findings": findings,
                "needs_owner": [f["note"] for f in need],
                "say": ("Summarise in a sentence or two. List what needs the owner's attention and say that only the "
                        "owner can act on it. Do not change settings, approve or resume anything yourself.")}
    return {"ok": True, "view": "summary", "overall": overall, "needs_attention_count": len(need),
            "say": ("Give only the overall verdict. For details ask the owner to open the security view on a typed "
                    "session; details are not shared by voice or in background tasks.")}


# ------------------------------------------------------------------------------------------------ models_status
async def _models_status(args: dict) -> dict:
    from hub import models
    info = await models.health()
    roles = info.get("roles") if isinstance(info.get("roles"), dict) else {}
    loaded = info.get("loaded") if isinstance(info.get("loaded"), list) else []
    loaded_names = {str(m.get("name")) for m in loaded if isinstance(m, dict)}
    role_rows = []
    for role in sorted(roles)[:8]:
        chain = [_clean(m, 80) for m in (roles[role] or [])][:5]
        role_rows.append({"role": _clean(role, 20), "models": chain,
                          "primary_loaded": bool(chain and chain[0] in loaded_names)})
    served = info.get("served_by") if isinstance(info.get("served_by"), dict) else {}
    served_rows = {}
    for role, v in list(served.items())[:8]:
        if isinstance(v, dict):
            served_rows[_clean(role, 20)] = _clean(v.get("model"), 80)
    loaded_rows = []
    for m in loaded[:8]:
        if isinstance(m, dict):
            vram = m.get("vram")
            loaded_rows.append({"name": _clean(m.get("name"), 80),
                                "vram_gb": round(vram / 1e9, 1) if isinstance(vram, (int, float)) else None,
                                "context_length": m.get("context_length") if isinstance(m.get("context_length"), int) else None})
    ok = bool(info.get("ok"))
    needs = [] if ok else ["Ollama did not answer, so IRIS may not be able to think. The owner should check that Ollama is running."]
    return {"ok": True, "ollama_reachable": ok, "roles": role_rows, "loaded": loaded_rows,
            "installed_count": len(info.get("installed") or []), "last_served_by": served_rows,
            "residency_routing": bool(info.get("residency_routing")),
            "error": _clean(info.get("error"), 120) if info.get("error") else None,
            "needs_owner": needs}


# ------------------------------------------------------------------------------------------------ confirm_stats
def _confirm_stats(args: dict) -> dict:
    from hub import memory
    from hub.agent import confirm_stats
    raw = args.get("since") or "24h"
    try:
        seconds = confirm_stats.parse_since(str(raw)[:12])
    except ValueError:
        return {"ok": False, "error": "since must look like 90m, 24h or 7d"}
    seconds = min(seconds, MAX_SINCE_S)
    db = memory._db_path()      # same resolver kill.state_path uses
    if not db.is_file():
        return {"ok": False, "error": "no activity history yet"}
    try:
        s = confirm_stats.compute(db, seconds)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"could not read the confirmation history ({type(e).__name__})"}
    asked = int(s["asked"])
    out: dict[str, Any] = {"ok": True, "view": "owner" if _owner_view() else "summary", "window_hours": round(seconds / 3600, 1),
                           "asked": asked, "approved": int(s["approved"]), "denied": int(s["denied"]),
                           "timed_out": int(s["timeout"]), "unanswered": int(s["unresolved"]),
                           "auto_approved_by_task_scope": int(s["auto_scope"])}
    needs = []
    if s["unresolved"] or s["timeout"]:
        needs.append(f"{int(s['unresolved']) + int(s['timeout'])} approval card(s) went unanswered; the owner may still want to look.")
    if asked >= 20 and s["approved"] / asked >= 0.95:
        needs.append("Nearly every ask was approved; the owner could grant a standing permission to ask less often.")
    out["needs_owner"] = needs
    if _owner_view():
        top = sorted(s["by_tool"].items(), key=lambda kv: -kv[1])[:MAX_TOP]
        out["top_tools"] = [{"tool": _clean(t, 64), "asked": n, "approved": int(s["approved_by_tool"].get(t, 0))} for t, n in top]
        reasons = sorted(s["by_reason"].items(), key=lambda kv: -kv[1])[:MAX_TOP]
        out["top_reasons"] = [{"reason": _clean(r, 64), "asked": n} for r, n in reasons]
    return out


# -------------------------------------------------------------------------------------------------- backup_check
def _file_history() -> str:
    """Windows File History service start type via the registry (no process). on | off | unknown."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\fhsvc") as k:
            start = int(winreg.QueryValueEx(k, "Start")[0])
        return "off" if start == 4 else "on"
    except Exception:  # noqa: BLE001 - not Windows or no access
        return "unknown"


def _backup_summary() -> dict:
    from hub import backup
    files = _safe(backup.list_backups, None)
    if files is None:
        return {"status": "unknown", "note": "I cannot read the backup folder.", "count": None, "age_hours": None}
    if not files:
        return {"status": "attention", "note": "There is no backup of IRIS's database yet.", "count": 0, "age_hours": None}
    m = _BACKUP_NAME.match(files[-1].name)
    age = None
    if m:
        try:
            when = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").astimezone()
            age = max(0.0, (_now() - when.astimezone(timezone.utc)).total_seconds() / 3600)
        except ValueError:
            age = None
    if age is None:
        return {"status": "unknown", "note": "I found backups but cannot read their dates.", "count": len(files), "age_hours": None}
    if age <= BACKUP_FRESH_H:
        status, note = "ok", f"The newest backup is {age:.0f} hour(s) old."
    elif age <= BACKUP_STALE_H:
        status, note = "attention", f"The newest backup is {age:.0f} hours old; the daily backup may have missed a day."
    else:
        status, note = "problem", f"The newest backup is about {age / 24:.0f} days old."
    return {"status": status, "note": note, "count": len(files), "age_hours": round(age, 1)}


def _backup_check(args: dict) -> dict:
    b = _backup_summary()
    fh = _file_history()
    needs = [b["note"]] if b["status"] in ("attention", "problem") else []
    return {"ok": True, "status": b["status"], "summary": b["note"], "backups_kept": b["count"],
            "newest_age_hours": b["age_hours"], "windows_file_history_service": fh,
            "off_machine_copy": "not checked: backups live on this machine only unless the owner copies them elsewhere",
            "needs_owner": needs}


# ---------------------------------------------------------------------------------------------- schedule_cancel
def _schedule_cancel(args: dict) -> dict:
    if not _owner_present():
        return {"ok": False, "error": "I only cancel schedules when you ask me directly in a conversation."}
    raw = str(args.get("id") if args.get("id") is not None else "").strip()
    kind = str(args.get("kind") or "schedule").strip().lower()
    if kind not in SCHEDULE_KINDS:
        return {"ok": False, "error": "kind must be schedule or alarm"}
    if not _ID.fullmatch(raw):
        return {"ok": False, "error": "id must be the number from schedule_list"}
    sid = int(raw)
    if kind == "alarm":
        from hub import alarms
        res = alarms.cancel(sid)
        if not res.get("ok"):
            return {"ok": False, "error": "I could not find an active alarm with that id."}
        return {"ok": True, "cancelled": {"kind": "alarm", "id": sid}, "say": "Alarm cancelled."}
    from hub import scheduler
    rows = _safe(lambda: scheduler.list_schedules(include_disabled=True), None)
    if rows is None:
        return {"ok": False, "error": "I could not read the schedules."}
    row = next((r for r in rows if r.get("id") == sid), None)
    if row is None:
        return {"ok": False, "error": "I could not find a schedule with that id."}
    if row.get("protected"):
        return {"ok": False, "needs_owner": True,
                "error": "That schedule is protected, so I will not cancel it. Only the owner can remove it in Settings."}
    if not scheduler.delete(sid):
        return {"ok": False, "error": "I could not find a schedule with that id."}
    return {"ok": True, "cancelled": {"kind": "schedule", "id": sid},
            "say": "Cancelled. It will not run again."}


# ------------------------------------------------------------------------------------------------------ undo_last
_undo_dispatch: Callable[..., Awaitable[Any]] | None = None     # test seam; production uses the registry choke point


async def _undo_last(args: dict, origin_device_id: str | None) -> dict:
    if not _owner_present():
        return {"ok": False, "error": "I only undo things when you ask me directly in a conversation."}
    if _taint() != "none":
        return {"ok": False, "error": "I will not undo anything while outside content is in front of me; ask again in a fresh request."}
    jid = args.get("journal_id")
    if jid in (None, ""):
        row_id = None
    elif isinstance(jid, bool) or not isinstance(jid, (int, str)) or not _ID.fullmatch(str(jid)):
        return {"ok": False, "error": "journal_id must be a number"}
    else:
        row_id = int(jid)
    from hub.agent import risk
    from hub.autonomy import undo
    c = _ctx()
    out = await undo.run(row_id, ws=None, device=origin_device_id, voice=bool(getattr(c, "voice", False)),
                         confirmer=risk.card_confirmer(), dispatch=_undo_dispatch)
    res = {"ok": bool(out.get("ok")), "state": out.get("state"), "say": _clean(out.get("text"), 300),
           "journal_id": out.get("journal_id")}
    if out.get("state") in ("declined", "denied", "changed"):
        res["needs_owner"] = True
    return res


# ------------------------------------------------------------------------------------------------------ stopwatch
_STOPWATCHES: dict[str, dict] = {}


def _fmt(seconds: float) -> str:
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return (f"{h}h {m:02d}m {sec:02d}s" if h else f"{m}m {sec:02d}s") + f" ({seconds:.1f} s)"


def _stopwatch(args: dict) -> dict:
    action = str(args.get("action") or "").strip().lower()
    name = str(args.get("name") or "default").strip() or "default"
    if action not in ("start", "lap", "status", "stop", "reset"):
        return {"ok": False, "error": "action must be start, lap, status, stop or reset"}
    if not _NAME.fullmatch(name):
        return {"ok": False, "error": "name must be 1-40 letters, digits, spaces, dots, dashes or underscores"}
    now = clock.get().monotonic()
    sw = _STOPWATCHES.get(name)
    if action == "start":
        if sw is not None and sw["running"]:
            return {"ok": False, "error": f"stopwatch '{name}' is already running", "elapsed": _fmt(now - sw["t0"] + sw["acc"])}
        if sw is None and len(_STOPWATCHES) >= MAX_STOPWATCHES:
            return {"ok": False, "error": f"at most {MAX_STOPWATCHES} stopwatches; reset one first"}
        if sw is None:
            _STOPWATCHES[name] = {"t0": now, "acc": 0.0, "running": True, "laps": []}
        else:
            sw.update(t0=now, running=True)
        return {"ok": True, "name": name, "state": "running", "elapsed": _fmt(_STOPWATCHES[name]["acc"])}
    if sw is None:
        return {"ok": False, "error": f"no stopwatch named '{name}' (start one first)"}
    elapsed = sw["acc"] + ((now - sw["t0"]) if sw["running"] else 0.0)
    if action == "reset":
        del _STOPWATCHES[name]
        return {"ok": True, "name": name, "state": "reset"}
    if action == "lap":
        if not sw["running"]:
            return {"ok": False, "error": f"stopwatch '{name}' is stopped"}
        if len(sw["laps"]) >= MAX_LAPS:
            return {"ok": False, "error": f"at most {MAX_LAPS} laps"}
        prev = sw["laps"][-1]["at"] if sw["laps"] else 0.0
        sw["laps"].append({"at": elapsed})
        return {"ok": True, "name": name, "lap": len(sw["laps"]), "lap_time": _fmt(elapsed - prev), "elapsed": _fmt(elapsed)}
    if action == "stop":
        if sw["running"]:
            sw.update(acc=elapsed, running=False)
        return {"ok": True, "name": name, "state": "stopped", "elapsed": _fmt(elapsed), "laps": len(sw["laps"])}
    return {"ok": True, "name": name, "state": "running" if sw["running"] else "stopped", "elapsed": _fmt(elapsed),
            "laps": [_fmt(x["at"]) for x in sw["laps"][-10:]]}


# ---------------------------------------------------------------------------------------------- automation_propose
async def _default_complete(system: str, user: str) -> str:
    import json
    from hub import models
    out = await models.chat_json("fast", user, system=system, timeout=45, background=True)
    return out if isinstance(out, str) else json.dumps(out)


_completer: Callable[[str, str], Awaitable[str]] | None = None     # test seam for the fast-model call


def hidden() -> bool:
    """True while Labs (feature ``self_automations``) is off. Mirrors ``labs.hides_tool`` so a direct call is refused too."""
    from hub import labs
    return labs.hides_tool("automation_propose") or not labs.enabled()


async def _automation_propose(args: dict) -> dict:
    if hidden():
        return {"ok": False, "error": "automation_propose is part of Labs (self-written automations), which is switched off. "
                                      "Turn it on in Settings > Labs."}
    c = _ctx()
    if not _owner_present() or bool(getattr(c, "voice", False)):
        return {"ok": False, "error": "I only propose automations in a typed conversation with you, not by voice or in the background."}
    if _taint() != "none":
        return {"ok": False, "error": "I will not propose an automation while outside content (web, email, files) is in front of me; "
                                      "ask again in a fresh request."}
    text = args.get("description")
    if not isinstance(text, str) or not text.strip():
        return {"ok": False, "error": "describe what the automation should do"}
    if len(text) > MAX_TEXT:
        return {"ok": False, "error": f"keep the description under {MAX_TEXT} characters"}
    from hub.autonomy import proposals
    try:
        comp = await proposals.compile_nl(text, _completer or _default_complete, taint="none",
                                          provenance={"via": "iris_tool", "by": "iris"})
    except proposals.ProposalError as e:
        return {"ok": False, "error": _clean(str(e), 200)}
    return {"ok": True, "status": "pending", "proposal_id": comp.id, "sentence": _clean(comp.sentence, 400),
            "needs_owner": True,
            "say": ("I have drafted that as a proposal. Read the sentence back to the owner and say it will not run until "
                    "they accept it in Settings. Do not accept it yourself.")}


# ------------------------------------------------------------------------------------------------------ dispatch
async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    args = args if isinstance(args, dict) else {}
    try:
        if name == "iris_security_report":
            return await asyncio.to_thread(_security_report, args)
        if name == "models_status":
            return await _models_status(args)
        if name == "confirm_stats":
            return await asyncio.to_thread(_confirm_stats, args)
        if name == "backup_check":
            return await asyncio.to_thread(_backup_check, args)
        if name == "schedule_cancel":
            return await asyncio.to_thread(_schedule_cancel, args)
        if name == "undo_last":
            return await _undo_last(args, origin_device_id)
        if name == "stopwatch":
            return _stopwatch(args)
        if name == "automation_propose":
            return await _automation_propose(args)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - never leak internals, a path or a secret to the model
        log.warning("%s failed (%s)", name, type(e).__name__)
        return {"ok": False, "error": f"{name} failed ({type(e).__name__})"}
    return {"ok": False, "error": f"unknown tool: {name}"}
