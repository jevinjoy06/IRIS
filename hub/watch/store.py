"""Watch store: schema, validation, caps, CRUD. Validation errors (``WatchError``) go back to the model verbatim.

Targets (full URLs / literal sandbox paths) are stored but never logged, audited or returned by the tool API; only
``target_display`` (host or file name) is shown. Everything here is CPU/DB only.
"""
from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import logging
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

from hub import clock as hub_clock
from hub import memory
from hub.watch import select

log = logging.getLogger("iris.watch")

KINDS = ("web", "feed", "file", "folder")
NOTIFY = ("digest", "card", "interrupt")
CONDITIONS = ("any_change", "contains", "not_contains", "number_below", "number_above", "new_items", "new_files")
MAX_ACTIVE = 25
MAX_TOTAL = 50
TOOL_CREATED_PER_DAY = 5
MIN_WEB_S = 15 * 60
MIN_FILE_S = 60
MAX_INTERVAL_S = 7 * 86400
DEFAULT_INTERVAL_S = {"web": 3600, "feed": 3600, "file": 300, "folder": 300}
DEFAULT_DAYS, MAX_DAYS = 30, 90
RETENTION_DAYS, RETENTION_ROWS = 30, 50
FIRST_CHECK_DELAY_S = 5

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS watches (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('web','feed','file','folder')),
  label TEXT NOT NULL, target TEXT NOT NULL,
  target_display TEXT NOT NULL,
  selector TEXT, anchor TEXT, depth INTEGER NOT NULL DEFAULT 0,
  condition_json TEXT NOT NULL DEFAULT '{"type":"any_change"}', condition_state INTEGER NOT NULL DEFAULT 0,
  interval_s INTEGER NOT NULL, notify TEXT NOT NULL DEFAULT 'card' CHECK (notify IN ('digest','card','interrupt')),
  auto_summary INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL CHECK (status IN ('proposed','active','paused','error','expired','deleted')),
  pause_reason TEXT, created_via TEXT NOT NULL CHECK (created_via IN ('ui','tool')),
  created_taint TEXT NOT NULL DEFAULT 'none' CHECK (created_taint IN ('none','low','strict')),
  task_id TEXT, created_at TEXT NOT NULL, expires_at TEXT,
  next_check_at TEXT NOT NULL, last_check_at TEXT, last_ok_at TEXT, last_change_at TEXT,
  fail_count INTEGER NOT NULL DEFAULT 0, last_error TEXT, etag TEXT, last_modified TEXT, last_hash TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_watches_due ON watches(status, next_check_at)",
    """CREATE TABLE IF NOT EXISTS watch_snapshots (watch_id TEXT PRIMARY KEY, hash TEXT NOT NULL, body TEXT NOT NULL,
  taken_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS watch_changes (id INTEGER PRIMARY KEY AUTOINCREMENT, watch_id TEXT NOT NULL,
  ts TEXT NOT NULL, old_hash TEXT, new_hash TEXT NOT NULL, added INTEGER NOT NULL, removed INTEGER NOT NULL,
  diff TEXT NOT NULL, excerpt TEXT NOT NULL, condition_hit INTEGER NOT NULL, surface TEXT, summary TEXT,
  summary_at TEXT, summary_taint TEXT, taint TEXT NOT NULL CHECK (taint IN ('low','strict')))""",
    "CREATE INDEX IF NOT EXISTS idx_watch_changes ON watch_changes(watch_id, ts)",
    """CREATE TABLE IF NOT EXISTS watch_daily (day TEXT PRIMARY KEY, checks INTEGER NOT NULL DEFAULT 0,
  bytes INTEGER NOT NULL DEFAULT 0, summaries INTEGER NOT NULL DEFAULT 0, auto_summaries INTEGER NOT NULL DEFAULT 0)""",
)


class WatchError(Exception):
    """Expected, user/model-safe failure."""


class NotFound(WatchError):
    pass


def init_tables(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA:
        conn.execute(stmt)


@contextlib.contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    conn = memory._connect()
    try:
        init_tables(conn)
        yield conn
        conn.commit()
    finally:
        conn.close()


# ----------------------------------------------------------------------------------------------------------- time
def now_dt() -> datetime:
    n = hub_clock.get().now()
    return n.astimezone(timezone.utc) if n.tzinfo else n.replace(tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def day_key(dt: datetime | None = None) -> str:
    return iso(dt or now_dt())[:10]


# ------------------------------------------------------------------------------------------------- validation
_EVERY = re.compile(r"^\s*(\d{1,5})\s*([smhd])\s*$", re.I)
_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_interval(every: object, kind: str) -> int:
    if every in (None, ""):
        return DEFAULT_INTERVAL_S[kind]
    if isinstance(every, str) and every.strip().lower() == "daily":
        sec = 86400
    else:
        m = _EVERY.match(str(every))
        if not m:
            raise WatchError("every must look like '15m', '1h', '6h', '2d' or 'daily'")
        sec = int(m.group(1)) * _UNIT[m.group(2).lower()]
    lo = MIN_WEB_S if kind in ("web", "feed") else MIN_FILE_S
    if sec < lo:
        raise WatchError(f"every must be at least {lo // 60} minute(s) for a {kind} watch")
    if sec > MAX_INTERVAL_S:
        raise WatchError("every may be at most 7 days")
    return sec


def clean_label(label: object, fallback: str) -> str:
    from hub.mcp.sanitize import clean_text
    s = clean_text(label, 40).replace("\n", " ") if isinstance(label, str) else ""
    return s or clean_text(fallback, 40) or "watch"


def validate_url(target: object) -> tuple[str, str]:
    """-> (url, display). https only, port 443, a real DNS name (no IP literal, no userinfo, never the hub)."""
    from hub import net_guard
    if not isinstance(target, str) or not target.strip():
        raise WatchError("target must be an https URL")
    url = target.strip()
    if len(url) > 2048 or re.search(r"[\x00-\x20\x7f-\x9f]", url):
        raise WatchError("target is not a plain https URL")
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        raise WatchError("target is not a valid URL") from None
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host:
        raise WatchError("only https URLs can be watched")
    if "@" in u.netloc:
        raise WatchError("URLs with a username or password cannot be watched")
    if port not in (None, 443):
        raise WatchError("only the standard https port (443) can be watched")
    if not host.isascii() or "." not in host:
        raise WatchError("target host must be a plain ASCII DNS name")
    try:
        ipaddress.ip_address(host.strip("[]"))
        raise WatchError("IP addresses cannot be watched; use the site's host name")
    except ValueError:
        pass
    if net_guard.host_is_loopbackish(host) or net_guard.is_hub_loopback(host, 443):
        raise WatchError("that address is IRIS's own machine; it cannot be watched")
    first = next((p for p in u.path.split("/") if p), "")
    return url, host + (f"/{first[:30]}" if first else "")


def validate_path(kind: str, target: object) -> tuple[str, str]:
    from hub.tools import file_system
    if not isinstance(target, str) or not target.strip():
        raise WatchError("target must be a path in the file sandbox")
    try:
        p: Path = file_system._safe_path(target.strip())
    except (PermissionError, ValueError, OSError) as e:
        raise WatchError(str(e)[:200]) from None
    if file_system.is_protected(p):
        raise WatchError("that location is protected and cannot be watched")
    if kind == "file" and not p.is_file():
        raise WatchError("target is not an existing file")
    if kind == "folder" and not p.is_dir():
        raise WatchError("target is not an existing folder")
    return str(p), p.name or str(p)[:40]


def validate_condition(cond: object, kind: str) -> dict:
    if cond in (None, "", {}):
        return {"type": "any_change"}
    if not isinstance(cond, dict):
        raise WatchError("condition must be an object like {\"type\": \"contains\", \"value\": \"open\"}")
    t = cond.get("type", "any_change")
    v = cond.get("value")
    if t not in CONDITIONS:
        raise WatchError(f"condition.type must be one of {', '.join(CONDITIONS)}")
    if t == "new_items" and kind != "feed":
        raise WatchError("new_items is only for feed watches")
    if t == "new_files" and kind != "folder":
        raise WatchError("new_files is only for folder watches")
    if t in ("number_below", "number_above"):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(v) > 1e15:
            raise WatchError(f"{t} needs a numeric value")
        return {"type": t, "value": v}
    if t in ("contains", "not_contains"):
        if not isinstance(v, str) or not (1 <= len(v) <= 80):
            raise WatchError(f"{t} needs a 1-80 character text value")
        return {"type": t, "value": v}
    return {"type": t}


# ---------------------------------------------------------------------------------------------------------- CRUD
def _public(r: sqlite3.Row) -> dict:
    d = {k: r[k] for k in r.keys() if k not in ("target", "etag", "last_modified", "last_hash", "condition_json")}
    d["condition"] = json.loads(r["condition_json"] or "{}")
    return d


def _audit(verb: str, row: dict, via: str) -> None:
    try:
        from hub.autonomy import audit
        audit.record("iris" if via == "tool" else "user", f"watch:{verb}", "watch", row["id"],
                     detail={"kind": row["kind"], "display": row["target_display"]})
    except Exception:  # noqa: BLE001 - the audit log must not break the feature, but say so
        log.warning("watch audit write failed for %s", verb, exc_info=True)


def add(*, kind: str, target: object, label: object = None, selector: object = None, anchor: object = None,
        condition: object = None, every: object = None, notify: object = None, days: object = None,
        created_via: str = "ui", taint: str = "none", task_id: str | None = None) -> dict:
    if kind not in KINDS:
        raise WatchError(f"kind must be one of {', '.join(KINDS)}")
    if created_via not in ("ui", "tool"):
        raise WatchError("bad created_via")
    if selector and anchor:
        raise WatchError("use either selector or anchor, not both")
    if (selector or anchor) and kind != "web":
        raise WatchError("selector and anchor are only for web watches")
    if kind in ("web", "feed"):
        tgt, display = validate_url(target)
    else:
        tgt, display = validate_path(kind, target)
    sel = anc = None
    try:
        if selector:
            select.parse_selector(str(selector))
            sel = str(selector).strip()
        anc = select.validate_anchor(anchor) if anchor else None
    except select.SelectorError as e:
        raise WatchError(str(e)) from None
    cond = validate_condition(condition, kind)
    interval = parse_interval(every, kind)
    nt = "card" if notify in (None, "") else notify
    if nt not in NOTIFY:
        raise WatchError(f"notify must be one of {', '.join(NOTIFY)}")
    if days in (None, ""):
        days = DEFAULT_DAYS
    if isinstance(days, bool) or not isinstance(days, int) or not (1 <= days <= MAX_DAYS):
        raise WatchError(f"days must be a whole number from 1 to {MAX_DAYS}")
    lab = clean_label(label, display)
    if taint not in ("none", "low", "strict"):
        taint = "strict"
    status = "proposed" if (created_via == "tool" and taint != "none") else "active"
    now = now_dt()
    wid = "w_" + uuid.uuid4().hex[:10]
    with connect() as conn:
        live = conn.execute("SELECT status, COUNT(*) n FROM watches WHERE status IN ('proposed','active','paused','error') "
                            "GROUP BY status").fetchall()
        counts = {r["status"]: r["n"] for r in live}
        if sum(counts.values()) >= MAX_TOTAL:
            raise WatchError(f"you already have {MAX_TOTAL} watches; delete one first")
        if status == "active" and counts.get("active", 0) >= MAX_ACTIVE:
            raise WatchError(f"you already have {MAX_ACTIVE} active watches; pause or delete one first")
        if created_via == "tool":
            n = conn.execute("SELECT COUNT(*) FROM watches WHERE created_via='tool' AND created_at >= ?",
                             (day_key(now) + "T00:00:00Z",)).fetchone()[0]
            if n >= TOOL_CREATED_PER_DAY:
                raise WatchError(f"at most {TOOL_CREATED_PER_DAY} watches can be created by the assistant per day")
        conn.execute(
            "INSERT INTO watches (id, kind, label, target, target_display, selector, anchor, condition_json, interval_s, "
            "notify, status, created_via, created_taint, task_id, created_at, expires_at, next_check_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (wid, kind, lab, tgt, display, sel, anc, json.dumps(cond), interval, nt, status, created_via, taint,
             task_id, iso(now), iso(now + timedelta(days=days)), iso(now + timedelta(seconds=FIRST_CHECK_DELAY_S))))
        row = _public(conn.execute("SELECT * FROM watches WHERE id=?", (wid,)).fetchone())
    _audit("add" if status == "active" else "propose", row, created_via)
    return row


def get(wid: str, *, with_target: bool = False) -> dict:
    with connect() as conn:
        r = conn.execute("SELECT * FROM watches WHERE id=? AND status!='deleted'", (wid,)).fetchone()
    if r is None:
        raise NotFound("no such watch")
    d = _public(r)
    if with_target:
        d.update(target=r["target"], etag=r["etag"], last_modified=r["last_modified"], last_hash=r["last_hash"])
    return d


def list_watches(status: str | None = None) -> list[dict]:
    with connect() as conn:
        if status:
            rows = conn.execute("SELECT * FROM watches WHERE status=? ORDER BY created_at", (status,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM watches WHERE status!='deleted' ORDER BY created_at").fetchall()
    return [_public(r) for r in rows]


def set_status(wid: str, action: str, *, via: str, confirm_label: str | None = None) -> dict:
    """pause | resume | delete. Resuming a ``proposed`` watch (owner only) needs the label typed back."""
    cur = get(wid)
    if action == "delete":
        new = "deleted"
    elif action == "pause":
        if cur["status"] not in ("active", "error", "proposed"):
            raise WatchError(f"a {cur['status']} watch cannot be paused")
        new = "paused" if cur["status"] != "proposed" else "proposed"
    elif action == "resume":
        if cur["status"] == "proposed":
            if via == "tool":
                raise WatchError("a drafted watch can only be enabled by the owner in the Watches list")
            if (confirm_label or "") != cur["label"]:
                raise WatchError("type the watch label exactly to enable a drafted watch")
        elif cur["status"] not in ("paused", "error"):
            raise WatchError(f"a {cur['status']} watch cannot be resumed")
        new = "active"
    else:
        raise WatchError("action must be pause, resume or delete")
    with connect() as conn:
        if new == "active":
            n = conn.execute("SELECT COUNT(*) FROM watches WHERE status='active'").fetchone()[0]
            if n >= MAX_ACTIVE:
                raise WatchError(f"you already have {MAX_ACTIVE} active watches; pause or delete one first")
        conn.execute("UPDATE watches SET status=?, pause_reason=NULL, fail_count=CASE WHEN ?='active' THEN 0 ELSE fail_count END, "
                     "next_check_at=? WHERE id=?",
                     (new, new, iso(now_dt() + timedelta(seconds=FIRST_CHECK_DELAY_S)), wid))
    cur = {**cur, "status": new}
    _audit({"deleted": "delete", "paused": "pause", "active": "enable", "proposed": "pause"}[new], cur, via)
    return cur


def update(wid: str, patch: dict, *, via: str = "ui") -> dict:
    cur = get(wid)
    sets: dict[str, Any] = {}
    if "label" in patch:
        sets["label"] = clean_label(patch["label"], cur["target_display"])
    if "interval" in patch:
        sets["interval_s"] = parse_interval(patch["interval"], cur["kind"])
    if "notify" in patch:
        if patch["notify"] not in NOTIFY:
            raise WatchError(f"notify must be one of {', '.join(NOTIFY)}")
        sets["notify"] = patch["notify"]
    if "auto_summary" in patch:
        sets["auto_summary"] = 1 if patch["auto_summary"] else 0
    if "expires_at" in patch:
        v = patch["expires_at"]
        if v is None:
            sets["expires_at"] = None
        elif parse_iso(v) is None:
            raise WatchError("expires_at must look like 2026-12-31T00:00:00Z")
        else:
            sets["expires_at"] = v
    if sets:
        with connect() as conn:
            conn.execute(f"UPDATE watches SET {', '.join(k + '=?' for k in sets)} WHERE id=?", (*sets.values(), wid))
    if patch.get("status") in ("active", "paused"):
        set_status(wid, "resume" if patch["status"] == "active" else "pause", via=via,
                   confirm_label=patch.get("confirm_label"))
    return get(wid)


def recent_changes(wid: str, limit: int = 20, *, with_text: bool = True) -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM watch_changes WHERE watch_id=? ORDER BY id DESC LIMIT ?", (wid, limit)).fetchall()
    out = []
    for r in rows:
        d = {"id": r["id"], "ts": r["ts"], "added": r["added"], "removed": r["removed"],
             "condition_hit": bool(r["condition_hit"]), "taint": r["taint"], "surface": r["surface"]}
        if with_text:
            d.update(excerpt=r["excerpt"], diff=r["diff"], summary=r["summary"], summary_taint=r["summary_taint"],
                     untrusted=True)
        out.append(d)
    return out


def purge(now: datetime | None = None) -> None:
    """Retention: changes keep 30 days / 50 rows per watch; deleted watches (and snapshots) go after 7 days."""
    now = now or now_dt()
    with connect() as conn:
        conn.execute("DELETE FROM watch_changes WHERE ts < ?", (iso(now - timedelta(days=RETENTION_DAYS)),))
        for (wid,) in conn.execute("SELECT DISTINCT watch_id FROM watch_changes").fetchall():
            conn.execute("DELETE FROM watch_changes WHERE watch_id=? AND id NOT IN "
                         "(SELECT id FROM watch_changes WHERE watch_id=? ORDER BY id DESC LIMIT ?)",
                         (wid, wid, RETENTION_ROWS))
        gone = [r[0] for r in conn.execute("SELECT id FROM watches WHERE status='deleted' AND "
                                           "COALESCE(last_check_at, created_at) < ?",
                                           (iso(now - timedelta(days=7)),)).fetchall()]
        for wid in gone:
            for t, col in (("watch_snapshots", "watch_id"), ("watch_changes", "watch_id"), ("watches", "id")):
                conn.execute(f"DELETE FROM {t} WHERE {col}=?", (wid,))


def jitter(wid: str) -> float:
    """Deterministic +-10% per watch id."""
    h = int(hashlib.sha256(wid.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return 1.0 + (h * 0.2 - 0.1)
