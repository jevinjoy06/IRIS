"""Explain an autonomous action (autonomy v2, R16, design 5.13): "why did you do that?" answered from the record.

    explain("last" | "journal:12" | "audit:340" | "<nudge id>", device=None) -> {"ok", "text", "ref", "facts"}

Deterministic assembly from the side-effect journal, approvals, grants, trigger fires and the audit log: WHAT was done,
WHO started it (you / goal G / rule R on event E / IRIS on its own), WHAT allowed it (your approval and when, a standing
grant and its scope and expiry, the dial level and gate step, or your presence), the TAINT at the time, the RESULT and
whether it can still be UNDONE. Two sentences. No model, no network, no writes.

Security: tool arguments, goal titles, rule names, nudge text and anything else a third party can influence NEVER reach the
answer verbatim. Every name that is spoken or returned to the model must fully match a strict allow-pattern (the same
approach and the same pattern as ``hub.agent.why``); a value that does not match is replaced by a generic phrase. Targets
are single tokens (no spaces), so a sentence of injected instructions cannot ride along. This module composes with
``hub.agent.why`` (the per-turn "why was that slow / why did you ask" explainer) and does not duplicate it.

The gate step shown is a replay of the pure ``gate.decide`` against the stored call and the CURRENT dial (the journal does
not store the live decision); it is labelled as such. The replay uses no providers, so it can never consume a grant.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from hub import clock as hub_clock
from hub import settings
from hub.agent import why as turn_why
from hub.autonomy import approvals, audit, domains, gate, grants, journal

log = logging.getLogger("iris.autonomy.explain")

RECENT_MIN = 30
_ID = re.compile(r"[A-Za-z0-9_-]{1,40}")
_WORD = re.compile(r"[a-z_.]{1,30}")
_TARGET = re.compile(r"[A-Za-z0-9_.@+-]{1,40}")
_TOOL = turn_why._SAFE_NAME
_TARGET_KEYS = ("path", "source", "destination", "new_name", "name", "title", "to", "recipient", "app", "setting")

# tool -> verb phrase (the object is appended when a safe target exists)
_VERBS = {
    "file_move": "moved", "file_rename": "renamed", "file_copy": "copied", "file_delete": "deleted", "file_write": "wrote",
    "app_open": "opened", "window_action": "changed the window", "media_control": "controlled media",
    "volume": "changed the volume", "set_setting": "changed the setting", "clipboard_write": "wrote to the clipboard",
    "memory_write": "saved a memory", "schedule": "scheduled a task", "alarm_set": "set an alarm",
    "alarm_cancel": "cancelled an alarm", "timer_cancel": "cancelled a timer", "notify": "sent you a notification", "mail_send": "sent an email",
    "gmail_send": "sent an email", "execute_command": "ran a command", "web_fetch": "fetched a web page",
}


def _safe(rx: re.Pattern, value: Any) -> str | None:
    return value if isinstance(value, str) and rx.fullmatch(value) else None


def _now() -> datetime:
    return hub_clock.get().now().astimezone(timezone.utc)


def _hhmm(ts: str | None) -> str | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(hub_clock.get().local_now().tzinfo).strftime("%H:%M")
    except ValueError:
        return None


def _conn() -> sqlite3.Connection:
    conn = journal._conn()
    return conn


def _table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


# ----------------------------------------------------------------------------------------------- the pieces

def _target(args: Any) -> str | None:
    if not isinstance(args, Mapping):
        return None
    for key in _TARGET_KEYS:
        v = args.get(key)
        if isinstance(v, str) and v:
            leaf = re.split(r"[\\/]", v.rstrip("\\/"))[-1]
            if _safe(_TARGET, leaf):
                return leaf
    return None


# past tense -> infinitive, for "<who> asked me to <verb>" (the other callers keep the past tense: "I moved ...")
_INFINITIVE = {"moved": "move", "renamed": "rename", "copied": "copy", "deleted": "delete", "wrote": "write",
               "opened": "open", "changed": "change", "controlled": "control", "saved": "save", "scheduled": "schedule",
               "set": "set", "cancelled": "cancel", "sent": "send", "ran": "run", "fetched": "fetch", "used": "use",
               "took": "take"}


def _what(row: Mapping, infinitive: bool = False) -> str:
    tool = _safe(_TOOL, row.get("tool"))
    verb = _VERBS.get(tool or "") or (f"used the {tool} tool" if tool else "took an action")
    if infinitive:
        first, _, rest = verb.partition(" ")
        verb = (_INFINITIVE.get(first, first) + (" " + rest if rest else ""))
    target = _target(row.get("args"))
    return f'{verb} "{target}"' if target else verb


def _who(row: Mapping, conn: sqlite3.Connection) -> str:
    if row.get("initiator") == "user":
        return "You asked me to"
    if row.get("goal_id"):
        gid = _safe(_ID, row["goal_id"])
        return f"Goal {gid} asked me to" if gid else "One of your goals asked me to"
    if row.get("rule_id"):
        rid = _safe(_ID, row["rule_id"])
        who = f"Rule {rid}" if rid else "One of your rules"
        event = _rule_event(conn, row["rule_id"], row.get("started_at"))
        return f"{who}, on {event}, asked me to" if event else f"{who} asked me to"
    return "I, on my own (a schedule or routine),"


def _rule_event(conn: sqlite3.Connection, rule_id: str, started_at: str | None) -> str | None:
    if not _table(conn, "trigger_fires"):
        return None
    r = conn.execute("SELECT event_source FROM trigger_fires WHERE rule_id=? AND outcome='fired' AND ts<=? "
                     "ORDER BY id DESC LIMIT 1", (rule_id, started_at or "9999")).fetchone()
    src = _safe(_WORD, r["event_source"]) if r else None
    return f"a {src} event" if src else None


def _scope_sentence(g: Mapping) -> str:
    kind = _safe(_WORD, g.get("scope_kind")) or "restricted"
    scope = g.get("scope") if isinstance(g.get("scope"), Mapping) else {}
    raw = next((v for v in scope.values() if isinstance(v, str)), None)
    detail = raw if isinstance(raw, str) and re.fullmatch(r"[A-Za-z0-9_.\-/*\\:~ ]{1,60}", raw) else None
    return f"{kind.replace('_', ' ')} scope {detail}" if detail else f"{kind.replace('_', ' ')} scope"


def _allowed(row: Mapping, conn: sqlite3.Connection, facts: dict) -> str:
    aid = row.get("approval_id")
    if row.get("plan_id"):
        try:
            from hub.autonomy import plans
            info = plans.explain_info(row["plan_id"], aid)
            if info:
                at = _hhmm(info.get("decided_at"))
                facts["plan_id"] = info["plan_id"]
                where = f" (step {info['step']} of {info['of']})" if info.get("step") else ""
                return f"plan {info['plan_id']} you approved" + (f" at {at}" if at else "") + where
        except Exception:  # noqa: BLE001 - fall through to the plain approval wording
            log.debug("plan explain failed", exc_info=True)
    if aid:
        try:
            ap = approvals.get(str(aid))
            by = _safe(re.compile(r"[A-Za-z0-9_.@-]{1,30}"), ap.get("decided_by")) or "you"
            at = _hhmm(ap.get("decided_at"))
            facts["approval_id"] = _safe(_ID, str(aid))
            kind = "a parked approval" if ap.get("mode") == "park" else "an approval"
            return f"{kind} from {by}" + (f" at {at}" if at else "")
        except Exception:  # noqa: BLE001
            return "an approval I can no longer look up"
    g = _grant_for(row, conn)
    if g:
        facts["grant_id"] = _safe(_ID, g["id"])
        expires = (g.get("expires_at") or "")[:10]
        when = f", expires {expires}" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", expires) else ""
        return f"standing grant {_safe(_ID, g['id']) or ''} ({_scope_sentence(g)}{when})"
    if row.get("initiator") == "user":
        return "you being present when you asked"
    try:
        call = gate.build_call(row["tool"], row.get("args") or {}, row.get("device"))
        ctx = gate.GateContext(attended=False, initiator=row.get("initiator") or "iris",
                               taint=row.get("taint") or "none", goal_id=row.get("goal_id"))
        dial = domains.parse_dial(settings.get("autonomy_dial"))
        d = gate.decide(call, ctx, gate.GateState(dial=dial))
        facts["gate_step"], facts["level"] = d.step, d.level
        if d.verdict is gate.Verdict.ALLOW:
            lvl = f"level L{d.level} " if d.level is not None else ""
            return f"the {_safe(_WORD, d.domain) or 'autonomy'} dial {lvl}(gate step {d.step}, as the settings stand now)"
    except Exception:  # noqa: BLE001
        log.debug("gate replay failed", exc_info=True)
    return "no approval or grant I can find"


def _grant_for(row: Mapping, conn: sqlite3.Connection) -> dict | None:
    if not _table(conn, "grant_uses") or not row.get("args_hash"):
        return None
    lo = _ts_minus(row.get("started_at"), 60)
    r = conn.execute("SELECT grant_id FROM grant_uses WHERE args_hash=? AND ts>=? AND ts<=? ORDER BY id DESC LIMIT 1",
                     (row["args_hash"], lo, _ts_plus(row.get("started_at"), 5))).fetchone()
    if r is None:
        return None
    try:
        return grants.get(r["grant_id"])
    except Exception:  # noqa: BLE001
        return None


def _ts_minus(ts: str | None, seconds: int) -> str:
    return _shift(ts, -seconds)


def _ts_plus(ts: str | None, seconds: int) -> str:
    return _shift(ts, seconds)


def _shift(ts: str | None, seconds: int) -> str:
    try:
        return (datetime.fromisoformat(ts or "") + timedelta(seconds=seconds)).isoformat(timespec="seconds")
    except ValueError:
        return ts or ""


def _undo_phrase(row: Mapping, facts: dict) -> str:
    from hub.autonomy import undo
    st = undo.status(row)
    facts["undo"] = st["state"]
    facts["undo_until"] = st.get("until")
    if st["state"] == "undoable":
        at = _hhmm(st.get("until"))
        return "I can undo it" + (f" until {at}" if at else "") + " if you say undo that"
    return {"undone": "it has since been undone", "too_late": "it is too late to undo it",
            "irreversible": "it cannot be undone", "not_done": "there is nothing to undo",
            "no_inverse": "I have no way to undo it"}.get(st["state"], "it cannot be undone")


_RESULT = {"done": "it completed", "failed": "it failed", "unknown": "I am not sure whether it completed",
           "undone": "it completed and was later undone", "undo_failed": "it completed but undoing it failed",
           "intent": "it was still running when I last looked"}


def _journal_text(row: dict, conn: sqlite3.Connection) -> tuple[str, dict]:
    facts: dict[str, Any] = {"journal_id": row["id"], "tool": _safe(_TOOL, row["tool"]), "initiator": row["initiator"],
                             "goal_id": _safe(_ID, row.get("goal_id") or ""), "rule_id": _safe(_ID, row.get("rule_id") or ""),
                             "taint": row.get("taint") or "none", "status": row["status"]}
    at = _hhmm(row.get("started_at"))
    who = _who(row, conn)
    s1 = f"{who} {_what(row, infinitive=who.endswith(' to'))}" + (f" at {at}." if at else ".")
    taint = row.get("taint") or "none"
    tainted = "" if taint == "none" else f" while untrusted content ({_safe(_WORD, taint) or 'unknown'} taint) was in context"
    s2 = (f"That was allowed by {_allowed(row, conn, facts)}{tainted}; {_RESULT.get(row['status'], 'its result is unclear')}, "
          f"and {_undo_phrase(row, facts)}.")
    return f"{s1} {s2}", facts


def _nudge_text(conn: sqlite3.Connection, nid: str) -> dict | None:
    if not _table(conn, "nudges"):
        return None
    r = conn.execute("SELECT * FROM nudges WHERE id=?", (nid,)).fetchone()
    return _nudge_answer(dict(r)) if r else None


def _nudge_answer(r: dict) -> dict:
    try:
        why = json.loads(r.get("why_json") or "{}")
    except json.JSONDecodeError:
        why = {}
    why = why if isinstance(why, dict) else {}
    kind = _safe(_WORD, r.get("kind")) or "proactive"
    at = _hhmm(r.get("delivered_at") or r.get("created_at"))
    bits = []
    for key, label in (("severity", "its severity was"), ("presence_state", "you were"), ("route", "it was routed to")):
        v = _safe(_WORD, why.get(key) if key in why else r.get(key))
        if v:
            bits.append(f"{label} {v.replace('_', ' ')}")
    text = f"I showed you a {kind.replace('_', ' ')} nudge" + (f" at {at}" if at else "") + "."
    text += " " + (("That happened because " + ", ".join(bits) + ".") if bits else "I don't have the details of why.")
    return {"ok": True, "text": text, "ref": str(r["id"])[:40], "facts": {"nudge_id": _safe(_ID, str(r["id"]))}}


# --------------------------------------------------------------------------------------------------- lookups

def _row_by(conn: sqlite3.Connection, where: str, params: tuple) -> dict | None:
    return journal._row(conn.execute(f"SELECT * FROM side_effects WHERE {where}", params).fetchone())


def _recent_row(conn: sqlite3.Connection, device: str | None, within_min: float | None) -> dict | None:
    sql, params = "SELECT * FROM side_effects", []
    where = []
    if within_min is not None:
        where.append("started_at>=?")
        params.append(_shift(_now().isoformat(timespec="seconds"), -int(within_min * 60)))
    if device:
        where.append("(device IS NULL OR device='' OR device=?)")
        params.append(device)
    if where:
        sql += " WHERE " + " AND ".join(where)
    return journal._row(conn.execute(sql + " ORDER BY id DESC LIMIT 1", params).fetchone())


def last_nudge(conn: sqlite3.Connection | None = None, device: str | None = None) -> dict | None:
    own = conn is None
    conn = conn or _conn()
    try:
        if not _table(conn, "nudges"):
            return None
        sql, params = "SELECT * FROM nudges WHERE delivered_at IS NOT NULL", []
        if device:
            sql += " AND (device IS NULL OR device='' OR device=?)"
            params.append(device)
        r = conn.execute(sql + " ORDER BY delivered_at DESC LIMIT 1", params).fetchone()
        return dict(r) if r else None
    finally:
        if own:
            conn.close()


def decline_reason(plan_json: Any) -> str | None:
    """Honest reason for a goal whose plan has steps the owner declined (None when there are none). Only safe tool names
    and step numbers are used: the step text and approval summaries came from model / third-party text."""
    try:
        data = json.loads(plan_json) if isinstance(plan_json, str) else (plan_json or {})
        steps = data.get("steps", []) if isinstance(data, dict) else []
    except (json.JSONDecodeError, TypeError):
        return None
    bits = []
    for i, st in enumerate(steps, start=1):
        if isinstance(st, dict) and st.get("declined_ids"):
            tools = [t for t in (_safe(_TOOL, x) for x in st.get("declined_tools", [])) if t]
            bits.append(f"step {i}" + (f" (the {', '.join(tools[:2])} tool)" if tools else ""))
    if not bits:
        return None
    return (f"you declined {' and '.join(bits)}, so I did not do it and it is not done; "
            "no check I run can override your no")


def _goal_text(conn: sqlite3.Connection, gid: str) -> dict | None:
    if not _table(conn, "goals"):
        return None
    r = conn.execute("SELECT id, status, plan_json FROM goals WHERE id=?", (gid,)).fetchone()
    if r is None:
        return None
    status = _safe(_WORD, r["status"]) or "unknown"
    why = decline_reason(r["plan_json"])
    text = f"Goal {_safe(_ID, r['id'])} is {status}" + (f": {why}." if why else ".")
    return {"ok": True, "text": text, "ref": f"goal:{_safe(_ID, r['id'])}", "facts": {"goal_id": _safe(_ID, r["id"]),
                                                                                    "status": status,
                                                                                    "declined": bool(why)}}


def explain(ref: str = "last", *, device: str | None = None, within_min: float | None = None) -> dict:
    """The explanation for ``ref``. Never raises; ``ok`` False with a plain sentence when there is nothing to explain."""
    ref = (ref or "last").strip() if isinstance(ref, str) else "last"
    conn = _conn()
    try:
        row = None
        if ref == "last":
            row = _recent_row(conn, device, within_min)
            if row is None:
                nudge = last_nudge(conn, device)
                if nudge is not None and within_min is None:
                    return _nudge_answer(nudge)
        elif ref.isdigit() or ref.startswith(("journal:", "je:")):
            row = _row_by(conn, "id=?", (int(ref.split(":")[-1]),)) if ref.split(":")[-1].isdigit() else None
        elif ref.startswith("goal:") and _ID.fullmatch(ref[5:]):
            out = _goal_text(conn, ref[5:])
            if out is not None:
                return out
        elif ref.startswith("audit:") and ref[6:].isdigit():
            seq = int(ref[6:])
            row = _row_by(conn, "intent_seq=? OR result_seq=? OR undo_seq=?", (seq, seq, seq))
            if row is None:
                return _audit_only(conn, seq)
        elif _ID.fullmatch(ref):
            out = _nudge_text(conn, ref)
            if out is not None:
                return out
        if row is None:
            return {"ok": False, "text": "I don't have a record of doing that.", "ref": ref[:40], "facts": {}}
        text, facts = _journal_text(row, conn)
        return {"ok": True, "text": text, "ref": f"journal:{row['id']}", "facts": facts}
    except Exception:  # noqa: BLE001 - an explainer must never break a turn
        log.exception("explain failed")
        return {"ok": False, "text": "I couldn't look that up.", "ref": str(ref)[:40], "facts": {}}
    finally:
        conn.close()


def _audit_only(conn: sqlite3.Connection, seq: int) -> dict:
    r = conn.execute("SELECT * FROM audit_log WHERE seq=?", (seq,)).fetchone()
    if r is None:
        return {"ok": False, "text": "I don't have a record of that.", "ref": f"audit:{seq}", "facts": {}}
    action = _safe(re.compile(r"[a-z_:.]{1,40}"), r["action"]) or "an action"
    at = _hhmm(r["ts"])
    actor = {"user": "you", "iris": "I", "system": "the system"}.get(r["actor"], "someone")
    return {"ok": True, "text": f"The audit log shows {actor} recorded {action.replace('_', ' ')}" + (f" at {at}." if at else "."),
            "ref": f"audit:{seq}", "facts": {"audit_seq": seq}}


def explain_recent(device: str | None = None) -> dict | None:
    """Voice "why did you do that": the latest journal row on this device within 30 minutes, else the last delivered
    nudge's why, else ``None`` (the caller says it has no record)."""
    out = explain("last", device=device, within_min=RECENT_MIN)
    if out["ok"]:
        return out
    nudge = last_nudge(device=device)
    return _nudge_answer(nudge) if nudge else None

# Registered in runtime.COMPONENTS so /api/autonomy/status lists it; reached via hub.agent.repair (typed phrases).
COMPONENT = {"name": "explain"}
