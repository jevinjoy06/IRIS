"""Read side of the hub's conversation log: sessions, merged transcripts, search,
tail, markdown/JSON export and purge.

Everything here takes a ``sqlite3.Connection`` so the same code serves the REST
API (``hub/api_logs.py``, the hub's own connection) and the CLI
(``python -m hub log``, a read-only connection that works with the hub down).

The data model (hub/memory.py) is split: ``turns`` holds what was said and every
tool result; ``activity`` holds the agent's timeline (steps, thoughts, outcomes,
confirmations). ``build_transcript`` joins them into one chronological list.

All text leaving this module passes through ``logs.redact`` (tokens, bearer
headers, the configured IRIS_TOKEN, long secret-looking strings).
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from hub import logs

# Tool results are truncated by default. Tools that return file/clipboard/page
# bodies get a much smaller preview; the full text is one explicit request away.
RESULT_PREVIEW_CHARS = 1200
CONTENT_TOOL_PREVIEW_CHARS = 300
CONTENT_TOOLS = frozenset({
    "file_read", "clipboard_read", "web_fetch", "fetch_url", "read_file", "file_list", "look",
    "gmail_read", "calendar_read", "email_read", "screen_text",
})
TEXT_PREVIEW_CHARS = 300  # snippet length in session list / search

_ISO_TAIL = re.compile(r"Z$")


# --------------------------------------------------------------------------- helpers

def connect_readonly(db_path: Path | str) -> sqlite3.Connection:
    """Open the hub database read-only (no writes, no migrations, hub may be down)."""
    p = Path(db_path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"database not found: {p}")
    conn = sqlite3.connect(f"{p.as_uri()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _ts(value: str | None) -> float:
    """ISO timestamp -> epoch seconds (0.0 if unparseable)."""
    if not value:
        return 0.0
    try:
        dt = datetime.fromisoformat(_ISO_TAIL.sub("+00:00", value))
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def _activity_has_session(conn: sqlite3.Connection) -> bool:
    return any(r[1] == "session_id" for r in conn.execute("PRAGMA table_info(activity)"))


def _like(q: str) -> str:
    esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{esc}%"


def _json(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return default


def _clip(text: str | None, n: int) -> str:
    """Untrusted text -> one safe, clipped line (see logs.oneline)."""
    return logs.oneline(text, n)


def _md(text, n: int | None = None) -> str:
    """oneline + no backticks, for inline markdown (cannot open/close code spans)."""
    return logs.oneline(text, n).replace("`", "'")


def snippet(text: str, q: str, width: int = 140) -> str:
    """A window of ``text`` around the first match of ``q`` (redacted)."""
    text = logs.redact(text or "").replace("\n", " ")
    i = text.lower().find(q.lower()) if q else -1
    if i < 0:
        return _clip(text, width)
    start = max(0, i - width // 3)
    out = text[start:start + width]
    return ("…" if start else "") + out + ("…" if start + width < len(text) else "")


def _dur(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m"
    return f"{seconds / 3600:.1f}h"


# --------------------------------------------------------------------------- tasks per session

def _session_activity(conn: sqlite3.Connection, session_id: str,
                      first_ts: str | None, last_ts: str | None) -> list[dict]:
    """Activity rows belonging to a session: stamped with its id, plus (for rows
    written before session_id existed) whole user tasks that started inside the
    session's time window."""
    rows: list[sqlite3.Row] = []
    has = _activity_has_session(conn)
    if has:
        rows = conn.execute("SELECT * FROM activity WHERE session_id = ? ORDER BY ts",
                            (session_id,)).fetchall()
    taken_tasks = {r["task_id"] for r in rows if r["task_id"]}
    if first_ts and last_ts:
        where_null = "AND session_id IS NULL" if has else ""
        cand = conn.execute(
            f"""SELECT task_id, data FROM activity WHERE kind = 'task_started'
                AND ts >= ? AND ts <= ? {where_null}""",
            (first_ts, last_ts)).fetchall()
        legacy = [c["task_id"] for c in cand
                  if c["task_id"] and c["task_id"] not in taken_tasks
                  and (_json(c["data"], {}) or {}).get("source", "user") == "user"]
        for tid in legacy:
            rows.extend(conn.execute(
                "SELECT * FROM activity WHERE task_id = ? ORDER BY ts", (tid,)).fetchall())
    out = [dict(r) for r in rows]
    for r in out:
        r["data"] = _json(r.get("data"), {}) or {}
        if "session_id" not in r:
            r["session_id"] = None
    out.sort(key=lambda r: _ts(r["ts"]))
    return out


_PERM_KINDS = ("confirmation_requested", "confirmation_resolved")
_LEGACY_STATE = {"approved": "approved", "declined": "denied", "timed_out": "timeout",
                 "unanswered": "denied"}


def permission_summary(acts: list[dict]) -> dict:
    """Counts of permission prompts: {prompts, approved, denied, timeout, auto_scope, pending}.
    Understands the confirmation_requested/resolved kinds and (for rows written
    before them) the older thought-based confirmation rows. Tolerates neither."""
    new_req = {a["data"].get("confirm_id") or a["id"] for a in acts
               if a["kind"] == "confirmation_requested"}
    out = {"prompts": 0, "approved": 0, "denied": 0, "timeout": 0, "auto_scope": 0, "pending": 0}
    resolved: set = set()
    for a in acts:
        d = a["data"]
        if a["kind"] == "confirmation_resolved":
            dec = d.get("decision") or "denied"
            out[dec if dec in out else "denied"] += 1
            resolved.add(d.get("confirm_id"))
        elif a["kind"] == "thought" and isinstance(d.get("confirmation"), dict) and not new_req:
            st = d["confirmation"].get("state")
            if st == "asked":
                out["prompts"] += 1
            elif st in _LEGACY_STATE:
                out[_LEGACY_STATE[st]] += 1
    out["prompts"] += len(new_req)
    out["pending"] = len([c for c in new_req if c not in resolved])
    return out


def _permission_headline(tool: str | None, reasons: list, decision: str | None,
                         latency, scope) -> str:
    text = f"asked to run {tool or 'a tool'}"
    if reasons:
        text += " - reason: " + ", ".join(str(r) for r in reasons[:4])
    lat = f"{float(latency):.1f} s" if isinstance(latency, (int, float)) else None
    if decision == "approved":
        text += " - approved" + (f" after {lat}" if lat else "")
    elif decision == "denied":
        text += " - denied" + (f" after {lat}" if lat else "")
    elif decision == "timeout":
        text += " - no answer" + (f" after {lat}" if lat else "") + " (timed out)"
    elif decision == "auto_scope":
        text += " - auto-approved" + (f" (scope: {scope})" if scope else "")
    else:
        text += " - waiting for your answer"
    return text


def _task_summaries(acts: list[dict]) -> dict[str, dict]:
    tasks: dict[str, dict] = {}
    for a in acts:
        tid = a.get("task_id")
        if not tid:
            continue
        t = tasks.setdefault(tid, {"task_id": tid, "goal": None, "outcome": None,
                                   "status": "running", "steps": 0, "failed_steps": 0,
                                   "started_at": a["ts"], "ended_at": None,
                                   "served_by": None, "fell_back_from": None})
        if a["kind"] == "task_started":
            t["goal"] = a["title"]
            t["source"] = a["data"].get("source")
        elif a["kind"] == "step_result":
            t["steps"] += 1
            if a["ok"] == 0 and not a["data"].get("declined"):  # a refusal is not a malfunction
                t["failed_steps"] += 1
        elif a["kind"] in ("task_finished", "task_failed"):
            t["status"] = "finished" if a["kind"] == "task_finished" else "failed"
            t["outcome"] = a["data"].get("outcome") or (
                "done" if a["kind"] == "task_finished" and a["ok"] != 0 else "failed")
            t["ended_at"] = a["ts"]
            t["served_by"] = a["data"].get("model")
            t["fell_back_from"] = a["data"].get("fell_back_from")
    return tasks


# --------------------------------------------------------------------------- sessions list

def list_sessions(conn: sqlite3.Connection, *, limit: int = 30, offset: int = 0,
                  q: str | None = None) -> dict:
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    has_sessions = _has_table(conn, "sessions")
    params: list[Any] = []
    where = ""
    if q and q.strip():
        like = _like(q.strip())
        sess_clause = ("OR t.session_id IN (SELECT session_id FROM sessions WHERE "
                       "label LIKE ? ESCAPE '\\' OR summary LIKE ? ESCAPE '\\')"
                       if has_sessions else "")
        where = ("WHERE t.session_id IN (SELECT session_id FROM turns WHERE content LIKE ? "
                 f"ESCAPE '\\') {sess_clause}")
        params += [like] + ([like, like] if has_sessions else [])
    join = "LEFT JOIN sessions s ON s.session_id = t.session_id" if has_sessions else ""
    sel_s = ("s.label AS label, s.status AS status, s.summary AS summary, "
             "s.last_active_at AS last_active_at" if has_sessions else
             "NULL AS label, NULL AS status, NULL AS summary, NULL AS last_active_at")
    total = conn.execute(f"SELECT COUNT(DISTINCT t.session_id) FROM turns t {where}",
                         params).fetchone()[0]
    rows = conn.execute(
        f"""SELECT t.session_id AS session_id, COUNT(*) AS n, MIN(t.created_at) AS first_ts,
                   MAX(t.created_at) AS last_ts,
                   SUM(CASE WHEN t.role='user' THEN 1 ELSE 0 END) AS users,
                   SUM(CASE WHEN t.role='assistant' THEN 1 ELSE 0 END) AS replies,
                   SUM(CASE WHEN t.role='tool' THEN 1 ELSE 0 END) AS tools,
                   {sel_s},
                   (SELECT content FROM turns WHERE session_id = t.session_id AND role='user'
                    ORDER BY id LIMIT 1) AS preview
            FROM turns t {join} {where}
            GROUP BY t.session_id
            ORDER BY COALESCE(MAX(t.created_at), '') DESC
            LIMIT ? OFFSET ?""",
        params + [limit, offset]).fetchall()
    sessions = []
    for r in rows:
        acts = _session_activity(conn, r["session_id"], r["first_ts"], r["last_ts"])
        tasks = _task_summaries(acts)
        outcomes: dict[str, int] = {}
        for t in tasks.values():
            key = t["outcome"] or "running"
            outcomes[key] = outcomes.get(key, 0) + 1
        last_active = max(filter(None, [r["last_ts"], r["last_active_at"]]), default=r["last_ts"])
        sessions.append({
            "session_id": r["session_id"],
            "label": logs.redact(r["label"]),
            "preview": snippet(r["preview"] or "", "", TEXT_PREVIEW_CHARS),
            "status": r["status"],
            "started_at": r["first_ts"],
            "last_active": last_active,
            "duration_s": round(max(0.0, _ts(last_active) - _ts(r["first_ts"])), 1),
            "messages": (r["users"] or 0) + (r["replies"] or 0),
            "user_messages": r["users"] or 0,
            "tool_calls": r["tools"] or 0,
            "tasks": len(tasks),
            "failed_steps": sum(t["failed_steps"] for t in tasks.values()),
            "outcomes": outcomes,
            "permissions": permission_summary(acts),
        })
    return {"sessions": sessions, "total": total, "limit": limit, "offset": offset}


def resolve_session_id(conn: sqlite3.Connection, ident: str) -> str | None:
    """Full id, unique prefix, or 'last'."""
    ident = (ident or "").strip()
    if not ident:
        return None
    if ident == "last":
        r = conn.execute("SELECT session_id FROM turns GROUP BY session_id "
                         "ORDER BY MAX(created_at) DESC LIMIT 1").fetchone()
        return r[0] if r else None
    r = conn.execute("SELECT 1 FROM turns WHERE session_id = ? LIMIT 1", (ident,)).fetchone()
    if r:
        return ident
    if len(ident) >= 4:
        rows = conn.execute("SELECT DISTINCT session_id FROM turns WHERE session_id LIKE ? "
                            "ESCAPE '\\' LIMIT 2", (_like(ident)[1:],)).fetchall()
        if len(rows) == 1:
            return rows[0][0]
    return None


# --------------------------------------------------------------------------- transcript

def _result_preview(tool: str | None, raw: str, full: bool) -> tuple[str, bool]:
    raw = logs.redact(raw or "")
    if full:
        return raw, False
    limit = CONTENT_TOOL_PREVIEW_CHARS if tool in CONTENT_TOOLS else RESULT_PREVIEW_CHARS
    if len(raw) <= limit:
        return raw, False
    return raw[:limit] + "…", True


def _result_ok(raw: str) -> bool | None:
    d = _json(raw)
    if isinstance(d, dict) and "ok" in d:
        return bool(d["ok"])
    return None


def _event_flags(a: dict) -> tuple[str, str]:
    """(tag, level) for a non-step activity row. level: info | warn | error."""
    kind, title, data = a["kind"], a.get("title") or "", a["data"]
    if data.get("confirmation"):
        st = data["confirmation"].get("state")
        return "confirmation", ("info" if st in ("asked", "approved") else "warn")
    if kind == "task_started":
        return "task_started", "info"
    if kind == "plan":
        return "plan", "info"
    if kind in ("task_finished", "task_failed"):
        outcome = data.get("outcome") or ("done" if kind == "task_finished" else "failed")
        lvl = {"done": "info", "partial": "warn", "declined": "warn"}.get(outcome, "error")
        return "task_finished", lvl
    if kind == "proactive":
        return "proactive", "info"
    if kind == "signal":
        return "signal", "info"
    if title.startswith("Retrying"):
        return "retry", "warn"
    if title.startswith("Continuing on"):
        return "fallback", "warn"
    if title.startswith("Still working"):
        return "waiting", "info"
    return "thought", "info"


_KEEP_DATA = ("steps", "duration_s", "reason", "model", "fell_back_from", "source",
              "procedures_used", "confirmation", "outcome")


def build_transcript(conn: sqlite3.Connection, session_id: str, *, full: bool = False) -> dict | None:
    """One chronological list merging turns and the activity of the session's tasks."""
    turns = [dict(r) for r in conn.execute(
        "SELECT id, role, content, tool_name, created_at FROM turns WHERE session_id = ? "
        "ORDER BY id", (session_id,)).fetchall()]
    if not turns:
        return None
    sess = None
    if _has_table(conn, "sessions"):
        row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        sess = dict(row) if row else None
    first_ts, last_ts = turns[0]["created_at"], turns[-1]["created_at"]
    # An answer/summary can land a moment after the last turn row; widen the legacy window.
    window_end = (datetime.fromtimestamp(_ts(last_ts) + 2, timezone.utc).isoformat()
                  if last_ts else last_ts)
    acts = _session_activity(conn, session_id, first_ts, window_end)
    tasks = _task_summaries(acts)

    items: list[dict] = []
    order = 0

    def add(item: dict) -> dict:
        nonlocal order
        order += 1
        item["_k"] = (_ts(item["ts"]), order)
        items.append(item)
        return item

    # --- tool steps from activity (call + result pairing, FIFO per task+tool)
    open_steps: dict[tuple, list[dict]] = {}
    perm_items: dict[str, dict] = {}
    has_new_perm = any(a["kind"] == "confirmation_requested" for a in acts)
    tool_items: list[dict] = []
    pending_meta: list[dict] = []
    for a in acts:
        k, d = a["kind"], a["data"]
        if k == "step_started":
            it = add({"type": "tool", "ts": a["ts"], "tool": a["tool"], "task_id": a["task_id"],
                      "args": logs.redact_obj(d.get("args") or {}), "title": a["title"],
                      "ok": None, "declined": False, "duration_s": None, "summary": None,
                      "device": a["device"], "result": None, "result_chars": 0,
                      "result_truncated": False, "turn_id": None, "ended_at": None})
            open_steps.setdefault((a["task_id"], a["tool"]), []).append(it)
            tool_items.append(it)
        elif k == "step_result":
            q = open_steps.get((a["task_id"], a["tool"]))
            it = q.pop(0) if q else add({
                "type": "tool", "ts": a["ts"], "tool": a["tool"], "task_id": a["task_id"],
                "args": {}, "title": a["tool"], "device": a["device"], "result": None,
                "result_chars": 0, "result_truncated": False, "turn_id": None})
            if not q and q is not None:
                open_steps.pop((a["task_id"], a["tool"]), None)
            if it not in tool_items:
                tool_items.append(it)
            it.update(ok=None if a["ok"] is None else bool(a["ok"]),
                      declined=bool(d.get("declined")), duration_s=d.get("duration_s"),
                      summary=logs.redact(a["title"]), ended_at=a["ts"])
        elif k == "thought" and d.get("turn_meta"):
            pending_meta.append({"ts": a["ts"], **d["turn_meta"]})
        elif k == "thought" and d.get("confirmation") and has_new_perm:
            continue  # superseded by confirmation_requested/resolved rows
        elif k in _PERM_KINDS:
            cid = d.get("confirm_id") or a["id"]
            it = perm_items.get(cid)
            if it is None:
                it = add({"type": "event", "ts": a["ts"], "kind": k, "tag": "permission",
                          "level": "warn", "title": "", "detail": None,
                          "task_id": a["task_id"], "ok": None, "outcome": None, "data": {},
                          "confirm_id": cid, "tool": a["tool"] or d.get("tool"),
                          "risk": d.get("risk"), "reasons": list(d.get("reasons") or []),
                          "decision": None, "scope": None, "latency_s": None})
                perm_items[cid] = it
            if k == "confirmation_requested":
                it["detail"] = logs.redact(d.get("preview") or a["detail"])
                it["risk"] = d.get("risk") or it["risk"]
                it["reasons"] = list(d.get("reasons") or it["reasons"])
                it["tool"] = a["tool"] or d.get("tool") or it["tool"]
            else:
                it.update(decision=d.get("decision"), scope=d.get("scope"),
                          latency_s=d.get("latency_s"))
            it["title"] = logs.redact(_permission_headline(
                it["tool"], it["reasons"], it["decision"], it["latency_s"], it["scope"]))
            it["level"] = ("info" if it["decision"] in ("approved", "auto_scope") else "warn")
        else:
            tag, level = _event_flags(a)
            add({"type": "event", "ts": a["ts"], "kind": k, "tag": tag, "level": level,
                 "title": logs.redact(a["title"]), "detail": logs.redact(a["detail"]),
                 "task_id": a["task_id"], "ok": None if a["ok"] is None else bool(a["ok"]),
                 "outcome": d.get("outcome"),
                 "data": logs.redact_obj({kk: d[kk] for kk in _KEEP_DATA if kk in d})})

    # --- turns: messages, and attach tool results to their steps
    metas = sorted(pending_meta, key=lambda m: _ts(m["ts"]))
    for t in turns:
        role = t["role"]
        if role == "tool":
            raw = t["content"] or ""
            match = next((it for it in tool_items
                          if it["turn_id"] is None and it["tool"] == t["tool_name"]
                          and it["result"] is None), None)
            preview, truncated = _result_preview(t["tool_name"], raw, full)
            if match is None:
                ok = _result_ok(raw)
                match = add({"type": "tool", "ts": t["created_at"], "tool": t["tool_name"],
                             "task_id": None, "args": {}, "title": t["tool_name"], "ok": ok,
                             "declined": False, "duration_s": None, "summary": None,
                             "device": None, "ended_at": t["created_at"]})
                tool_items.append(match)
            match.update(result=preview, result_chars=len(raw), result_truncated=truncated,
                         turn_id=t["id"])
            if match["ok"] is None:
                match["ok"] = _result_ok(raw)
            continue
        text = logs.redact(t["content"] or "")
        item = {"type": role, "ts": t["created_at"], "turn_id": t["id"], "text": text,
                "interrupted": role == "assistant" and text.startswith("Okay, stopped.")}
        if role == "assistant":
            ts = _ts(t["created_at"])
            m = next((m for m in reversed(metas) if _ts(m["ts"]) <= ts + 0.01), None)
            if m is not None:
                metas.remove(m)
                item["meta"] = {"triage": m.get("triage"), "served_by": m.get("served_by"),
                                "turn": m.get("turn")}
        add(item)

    items.sort(key=lambda i: i["_k"])
    for n, it in enumerate(items, 1):
        it.pop("_k", None)
        it["seq"] = n
        # a tool whose result row is the only record keeps its ts; fine.

    tool_calls = [i for i in items if i["type"] == "tool"]
    first, last = turns[0]["created_at"], turns[-1]["created_at"]
    out = {
        "session_id": session_id,
        "label": logs.redact(sess.get("label")) if sess else None,
        "summary": logs.redact(sess.get("summary")) if sess else None,
        "status": sess.get("status") if sess else None,
        "started_at": first,
        "last_active": (sess or {}).get("last_active_at") or last,
        "duration_s": round(max(0.0, _ts(last) - _ts(first)), 1),
        "counts": {
            "messages": sum(1 for i in items if i["type"] in ("user", "assistant")),
            "tool_calls": len(tool_calls),
            "failed_tool_calls": sum(1 for i in tool_calls if i["ok"] is False and not i.get("declined")),
            "tasks": len(tasks),
            "events": sum(1 for i in items if i["type"] == "event"),
            "permission_prompts": permission_summary(acts)["prompts"],
        },
        "permissions": permission_summary(acts),
        "tasks": list(tasks.values()),
        "items": items,
        "full": full,
    }
    return out


# --------------------------------------------------------------------------- search / tail

def search(conn: sqlite3.Connection, q: str, *, limit: int = 40) -> list[dict]:
    q = (q or "").strip()
    if not q:
        return []
    limit = max(1, min(int(limit), 200))
    like = _like(q)
    hits: list[dict] = []
    for r in conn.execute(
            """SELECT id, session_id, role, tool_name, content, created_at FROM turns
               WHERE content LIKE ? ESCAPE '\\' ORDER BY id DESC LIMIT ?""", (like, limit)):
        hits.append({"source": "turn", "id": r["id"], "session_id": r["session_id"],
                     "role": r["role"], "tool": r["tool_name"], "ts": r["created_at"],
                     "snippet": snippet(r["content"], q)})
    has = _activity_has_session(conn)
    sel = "session_id" if has else "NULL AS session_id"
    for r in conn.execute(
            f"""SELECT id, {sel}, task_id, kind, title, detail, ts FROM activity
                WHERE title LIKE ? ESCAPE '\\' OR detail LIKE ? ESCAPE '\\'
                ORDER BY ts DESC LIMIT ?""", (like, like, limit)):
        hits.append({"source": "activity", "id": r["id"], "session_id": r["session_id"],
                     "task_id": r["task_id"], "kind": r["kind"], "ts": r["ts"],
                     "snippet": snippet(f"{r['title']} {r['detail'] or ''}", q)})
    hits.sort(key=lambda h: _ts(h["ts"]), reverse=True)
    return hits[:limit]


def parse_cursor(since: str | None) -> tuple[int, int] | None:
    """'T.A' (turn id . activity rowid). None means 'no cursor yet'."""
    if since is None or str(since).strip() == "":
        return None
    parts = str(since).split(".")
    try:
        return int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        return None


def tail(conn: sqlite3.Connection, since: str | None = None, *, limit: int = 100) -> dict:
    """New turns/activity since a cursor. Without a cursor: returns only the
    current cursor plus the latest few records so the caller can start polling."""
    limit = max(1, min(int(limit), 500))
    has = _activity_has_session(conn)
    max_t = conn.execute("SELECT COALESCE(MAX(id), 0) FROM turns").fetchone()[0]
    max_a = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM activity").fetchone()[0]
    cur = parse_cursor(since)
    seed = cur is None
    t_since, a_since = cur if cur else (max(0, max_t - 5), max(0, max_a - 10))
    sel = "session_id" if has else "NULL AS session_id"
    items: list[dict] = []
    for r in conn.execute(
            "SELECT id, session_id, role, tool_name, content, created_at FROM turns "
            "WHERE id > ? ORDER BY id LIMIT ?", (t_since, limit)):
        items.append({"source": "turn", "id": r["id"], "session_id": r["session_id"],
                      "role": r["role"], "tool": r["tool_name"], "ts": r["created_at"],
                      "text": snippet(r["content"], "", TEXT_PREVIEW_CHARS)})
    for r in conn.execute(
            f"SELECT rowid AS rid, id, {sel}, task_id, kind, title, tool, ok, ts FROM activity "
            "WHERE rowid > ? ORDER BY rowid LIMIT ?", (a_since, limit)):
        items.append({"source": "activity", "id": r["rid"], "session_id": r["session_id"],
                      "task_id": r["task_id"], "kind": r["kind"], "tool": r["tool"],
                      "ok": None if r["ok"] is None else bool(r["ok"]), "ts": r["ts"],
                      "text": logs.redact(r["title"])})
    items.sort(key=lambda i: _ts(i["ts"]))
    if items and not seed:
        nt = max([i["id"] for i in items if i["source"] == "turn"], default=t_since)
        na = max([i["id"] for i in items if i["source"] == "activity"], default=a_since)
    else:
        nt, na = (max_t, max_a) if seed or not items else (t_since, a_since)
    latest = conn.execute("SELECT session_id FROM turns ORDER BY id DESC LIMIT 1").fetchone()
    return {"cursor": f"{nt}.{na}", "items": items[-limit:],
            "latest_session_id": latest[0] if latest else None}


def get_turn(conn: sqlite3.Connection, turn_id: int) -> dict | None:
    r = conn.execute("SELECT id, session_id, role, tool_name, content, created_at FROM turns "
                     "WHERE id = ?", (turn_id,)).fetchone()
    if r is None:
        return None
    return {"id": r["id"], "session_id": r["session_id"], "role": r["role"],
            "tool": r["tool_name"], "ts": r["created_at"],
            "content": logs.redact(r["content"] or "")}


# --------------------------------------------------------------------------- export

def _fmt_clock(ts: str | None) -> str:
    t = _ts(ts)
    return datetime.fromtimestamp(t).strftime("%H:%M:%S") if t else "--:--:--"


def _fmt_args(args: dict) -> str:
    if not args:
        return ""
    return ", ".join(f"{k}={_clip(str(v), 80)!r}" for k, v in list(args.items())[:4])


def _tool_headline(it: dict) -> str:
    status = {True: "ok", False: "failed", None: "no result"}[it["ok"]]
    if it.get("declined"):
        status = "declined"
    bits = [_md(it["tool"] or "tool", 60), status]
    if it.get("duration_s") is not None:
        bits.append(f"{it['duration_s']:.1f} s")
    if it["ok"] is False and not it.get("declined") and it.get("summary"):
        bits.append(_clip(it["summary"], 80))
    return " · ".join(bits)


def to_markdown(tr: dict) -> str:
    """Readable transcript. Re-redacted as a last line of defence."""
    lines = [f"# IRIS conversation: {_md(tr.get('label') or tr['session_id'][:8], 120)}", ""]
    lines.append(f"- Session: `{_md(tr['session_id'], 80)}`")
    lines.append(f"- Started: {tr['started_at']}  ({_dur(tr['duration_s'])})")
    c = tr["counts"]
    lines.append(f"- {c['messages']} messages, {c['tool_calls']} tool calls "
                 f"({c['failed_tool_calls']} failed), {c['tasks']} tasks")
    if tr.get("summary"):
        lines.append(f"- Summary: {_md(tr['summary'], 400)}")
    lines.append("")
    for it in tr["items"]:
        clock = _fmt_clock(it["ts"])
        t = it["type"]
        if t == "user":
            lines += [f"**You** · {clock}", "", _quote(it["text"]), ""]
        elif t == "assistant":
            meta = it.get("meta") or {}
            tail_ = " · ".join(_md(x, 60) for x in (meta.get("triage"), meta.get("served_by")) if x)
            lines += [f"**IRIS** · {clock}" + (f" · _{tail_}_" if tail_ else ""), "",
                      _quote(it["text"]), ""]
        elif t == "tool":
            lines.append(f"- `{clock}` tool: **{_tool_headline(it)}**")
            a = _fmt_args(it.get("args") or {})
            if a:
                lines.append(f"  - args: {a}")
            if it.get("result"):
                body = _md(it["result"], 600)
                lines.append(f"  - result: `{body}`" + (" (truncated)" if it.get("result_truncated") else ""))
            lines.append("")
        else:
            mark = {"error": "[!] ", "warn": "[~] "}.get(it["level"], "")
            lines.append(f"- `{clock}` {mark}{_md(it['tag'], 30)}: {_md(it['title'], 300)}"
                         + (f" - {_md(it['detail'], 200)}" if it.get("detail") else ""))
    return logs.redact("\n".join(lines).rstrip() + "\n")


def _quote(text: str) -> str:
    """Every line of untrusted text gets its own '> ' prefix, so a '#', '---' or
    ``` inside it stays quoted text and cannot become structure of the export."""
    safe = logs.redact(text or "")
    return "\n".join("> " + ln for ln in safe.splitlines() or [""])


def to_json(tr: dict) -> str:
    return json.dumps(logs.redact_obj(tr), indent=2, ensure_ascii=False, default=str)


# --------------------------------------------------------------------------- purge

def purge(conn: sqlite3.Connection, older_than: timedelta, *, dry_run: bool = True) -> dict:
    """Delete turns/activity/sessions older than ``older_than`` (by last activity).
    Dry-run by default: reports what would go. ``conn`` must be writable for a real run."""
    cutoff = (datetime.now(timezone.utc) - older_than).isoformat()
    old = [r[0] for r in conn.execute(
        "SELECT session_id FROM turns GROUP BY session_id HAVING MAX(created_at) < ?", (cutoff,))]
    has = _activity_has_session(conn)
    counts = {"sessions": len(old), "turns": 0, "activity": 0, "cutoff": cutoff}
    for sid in old:
        counts["turns"] += conn.execute("SELECT COUNT(*) FROM turns WHERE session_id = ?",
                                        (sid,)).fetchone()[0]
    counts["activity"] = conn.execute("SELECT COUNT(*) FROM activity WHERE ts < ?",
                                      (cutoff,)).fetchone()[0]
    if dry_run:
        counts["dry_run"] = True
        return counts
    with conn:
        for sid in old:
            conn.execute("DELETE FROM turns WHERE session_id = ?", (sid,))
            if _has_table(conn, "sessions"):
                conn.execute("DELETE FROM sessions WHERE session_id = ?", (sid,))
            if has:
                conn.execute("DELETE FROM activity WHERE session_id = ?", (sid,))
        conn.execute("DELETE FROM activity WHERE ts < ?", (cutoff,))
    counts["dry_run"] = False
    return counts


def purge_label(conn: sqlite3.Connection, label: str, *, dry_run: bool = True) -> dict:
    """Delete every conversation whose session label starts with ``label`` (e.g. LIVE-TEST):
    its turns, session row and activity. Dry-run by default."""
    if not _has_table(conn, "sessions") or not label.strip():
        return {"sessions": 0, "turns": 0, "activity": 0, "dry_run": dry_run}
    sids = [r[0] for r in conn.execute(
        "SELECT session_id FROM sessions WHERE label LIKE ? ESCAPE '\\'", (_like(label.strip())[1:],))]
    has = _activity_has_session(conn)
    counts = {"sessions": len(sids), "turns": 0, "activity": 0}
    for sid in sids:
        counts["turns"] += conn.execute("SELECT COUNT(*) FROM turns WHERE session_id = ?", (sid,)).fetchone()[0]
        if has:
            counts["activity"] += conn.execute("SELECT COUNT(*) FROM activity WHERE session_id = ?",
                                               (sid,)).fetchone()[0]
    counts["dry_run"] = dry_run
    if dry_run:
        return counts
    with conn:
        for sid in sids:
            conn.execute("DELETE FROM turns WHERE session_id = ?", (sid,))
            conn.execute("DELETE FROM sessions WHERE session_id = ?", (sid,))
            if has:
                conn.execute("DELETE FROM activity WHERE session_id = ?", (sid,))
    return counts


_AGE = re.compile(r"^\s*(\d+)\s*([dhwm]?)\s*$", re.I)


def parse_age(text: str) -> timedelta:
    """'30d' / '12h' / '2w' / '3m' (months = 30 days); bare number = days."""
    m = _AGE.match(text or "")
    if not m:
        raise ValueError(f"bad age {text!r}; use e.g. 30d, 12h, 2w")
    n, unit = int(m.group(1)), (m.group(2) or "d").lower()
    return {"d": timedelta(days=n), "h": timedelta(hours=n), "w": timedelta(weeks=n),
            "m": timedelta(days=30 * n)}[unit]
