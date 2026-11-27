"""Edge-device registry: who is paired, when it was last seen, which consent windows are open, what it reported.

Trust model (docs/specs/edge-device.md, docs/security/edge-device-review.md):

* Identity is the OAuth grant (``iris-edge`` client, scope ``edge`` only). The registry key is ``grant_id`` taken from the
  verified access token, NEVER from a request field, so one paired device cannot act as, overwrite, or read another.
* ``home_id`` (the "which house" binding) and the display name are set by the OWNER (writer credential), never by the device.
* Everything a device sends is untrusted input: strict schemas, size and rate caps, charset-restricted names, and every
  stored event carries ``untrusted_source = "private"`` (taint STRICT) so any later path to a model fences it.
* Consent is hub-authoritative: a stream kind (audio / presence / sensors) is accepted only while the owner has an open,
  time-boxed window for that device and kind. The device's own report of its window is informational.
* Revoking the grant (``python -m hub auth revoke``) kills the device's next request at once (the token resolves through
  ``grant_valid``); the registry then treats the device as revoked and purges its buffered events.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from hub import memory

TAINT = "private"                 # taint level of every device-originated value (STRICT)
CONSENT_KINDS = ("audio", "presence", "sensors")
MAX_CONSENT_MINUTES = 24 * 60
ONLINE_TTL = 60.0                 # no heartbeat/event for this long => offline (3 missed 20 s heartbeats)
EVENTS_KEPT = 500                 # per device ring
MAX_BATCH = 20
MAX_TEXT = 500                    # transcript text cap
MAX_BODY_BYTES = 16 * 1024
HEARTBEAT_LIMIT = (6, 60.0)       # per device, per 60 s
EVENT_LIMIT = (60, 60.0)          # events per device per 60 s (a batch of N counts N)
MAX_DEVICES = 50
CLOCK_SKEW = 60.0                 # an event stamped further than this in the future is refused

_SAFE_NAME = re.compile(r"[A-Za-z0-9._ -]{1,64}")
_SAFE_KEY = re.compile(r"[a-z][a-z0-9_]{0,31}")
_SAFE_HOME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_SAFE_FW = re.compile(r"[A-Za-z0-9._+-]{1,32}")

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS edge_devices (
        grant_id TEXT PRIMARY KEY, name TEXT NOT NULL, home_id TEXT, fw_version TEXT, caps TEXT NOT NULL DEFAULT '{}',
        registered REAL NOT NULL, last_seen REAL, last_state TEXT NOT NULL DEFAULT '{}', quarantined_at REAL,
        offline_notified INTEGER NOT NULL DEFAULT 0, dropped_no_consent INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS edge_consent (
        grant_id TEXT NOT NULL, kind TEXT NOT NULL, until REAL NOT NULL, opened_at REAL NOT NULL, opened_by TEXT,
        PRIMARY KEY (grant_id, kind))""",
    """CREATE TABLE IF NOT EXISTS edge_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, grant_id TEXT NOT NULL, kind TEXT NOT NULL, ts_hub REAL NOT NULL,
        ts_device REAL, late INTEGER NOT NULL DEFAULT 0, payload TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS edge_events_g ON edge_events(grant_id, id)",
]


class EdgeError(Exception):
    def __init__(self, code: str, message: str = "", status: int = 400):
        super().__init__(message or code)
        self.code, self.status = code, status


_ready: set[str] = set()
_now = time.time          # injectable for tests
_windows: dict[tuple[str, str], deque] = {}


def now() -> float:
    return _now()


def reset_state() -> None:
    _ready.clear()
    _windows.clear()


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    path = str(memory._db_path())
    conn = memory._connect()
    try:
        if path not in _ready or not Path(path).exists():
            for stmt in SCHEMA:
                conn.execute(stmt)
            conn.commit()
            _ready.add(path)
        yield conn
    finally:
        try:
            conn.commit()
        except sqlite3.Error:
            pass
        conn.close()


def _hit(grant_id: str, bucket: str, cost: int, limit: tuple[int, float]) -> bool:
    """Sliding window per (device, bucket). A batch costs one slot per item."""
    t = now()
    w = _windows.setdefault((grant_id, bucket), deque())
    while w and t - w[0] > limit[1]:
        w.popleft()
    if len(w) + cost > limit[0]:
        return False
    w.extend([t] * cost)
    return True


# --- validation of device-supplied values -------------------------------------------------------------

def clean_name(v: object) -> str:
    if not isinstance(v, str) or _SAFE_NAME.fullmatch(v) is None:
        raise EdgeError("invalid_name", "name must be 1-64 of A-Z a-z 0-9 . _ - and space", 422)
    return v


def clean_home(v: object) -> str | None:
    if v is None:
        return None
    if not isinstance(v, str) or _SAFE_HOME.fullmatch(v) is None:
        raise EdgeError("invalid_home", "home_id must be 1-32 of a-z 0-9 _ -", 422)
    return v


def _num(v: object, lo: float, hi: float, what: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        raise EdgeError("invalid_value", f"{what} must be a finite number in [{lo}, {hi}]", 422)
    return float(v)


def clean_caps(caps: object) -> dict:
    """Capabilities: a flat object of safe keys to bool / small int / short safe string. Anything else is refused."""
    if caps is None:
        return {}
    if not isinstance(caps, dict) or len(caps) > 16:
        raise EdgeError("invalid_caps", "caps must be an object with at most 16 keys", 422)
    out: dict = {}
    for k, v in caps.items():
        if not isinstance(k, str) or _SAFE_KEY.fullmatch(k) is None:
            raise EdgeError("invalid_caps", "bad caps key", 422)
        if isinstance(v, bool) or (isinstance(v, int) and 0 <= v <= 1_000_000):
            out[k] = v
        elif isinstance(v, str) and _SAFE_FW.fullmatch(v):
            out[k] = v
        else:
            raise EdgeError("invalid_caps", f"caps[{k}] must be a bool, small int or short token", 422)
    return out


def clean_fw(v: object) -> str | None:
    if v is None:
        return None
    if not isinstance(v, str) or _SAFE_FW.fullmatch(v) is None:
        raise EdgeError("invalid_fw_version", "fw_version must be a short token", 422)
    return v


def _only(ev: dict, keys: set) -> None:
    extra = set(ev) - keys
    if extra:
        raise EdgeError("invalid_event", f"unexpected field(s): {sorted(map(str, extra))[:3]}", 422)


def _key(v: object, what: str) -> str:
    if not isinstance(v, str) or _SAFE_KEY.fullmatch(v) is None:
        raise EdgeError("invalid_event", f"{what} must match [a-z][a-z0-9_]{{0,31}}", 422)
    return v


def clean_event(ev: object) -> tuple[str, str, dict, float | None, bool]:
    """-> (consent_kind, event_kind, payload, ts_device, late). Strict allow-list; unknown shapes are refused."""
    if not isinstance(ev, dict):
        raise EdgeError("invalid_event", "event must be an object", 422)
    kind = ev.get("kind")
    ts = ev.get("ts")
    ts_dev = None if ts is None else _num(ts, 0, 4_102_444_800, "ts")
    late = ev.get("late", False)
    if not isinstance(late, bool):
        raise EdgeError("invalid_event", "late must be a boolean", 422)
    allowed = {"kind", "ts", "late"}
    if kind == "presence":
        _only(ev, allowed | {"room", "occupied"})
        room = _key(ev.get("room"), "room")
        if not isinstance(ev.get("occupied"), bool):
            raise EdgeError("invalid_event", "occupied must be a boolean", 422)
        return "presence", kind, {"room": room, "occupied": ev["occupied"]}, ts_dev, late
    if kind == "sensor":
        _only(ev, allowed | {"name", "value", "unit"})
        name = _key(ev.get("name"), "name")
        unit = ev.get("unit", "")
        if not isinstance(unit, str) or not re.fullmatch(r"[A-Za-z0-9%/ .]{0,8}", unit):
            raise EdgeError("invalid_event", "bad unit", 422)
        v = ev.get("value")
        value = v if isinstance(v, bool) else _num(v, -1e9, 1e9, "value")
        return "sensors", kind, {"name": name, "value": value, "unit": unit}, ts_dev, late
    if kind == "audio":
        _only(ev, allowed | {"event", "score", "text"})
        e = ev.get("event")
        if e not in ("wake", "speech_start", "speech_end", "transcript"):
            raise EdgeError("invalid_event", "audio event must be wake|speech_start|speech_end|transcript", 422)
        payload: dict = {"event": e}
        if "score" in ev:
            payload["score"] = _num(ev["score"], 0, 1, "score")
        if e == "transcript":
            text = ev.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
                raise EdgeError("invalid_event", f"transcript text must be 1-{MAX_TEXT} chars", 422)
            payload["text"] = "".join(c for c in text if c.isprintable())[:MAX_TEXT]
        elif "text" in ev:
            raise EdgeError("invalid_event", "text only on transcript events", 422)
        return "audio", kind, payload, ts_dev, late
    raise EdgeError("invalid_event", "kind must be presence|sensor|audio", 422)


def clean_state(st: object) -> dict:
    if st is None:
        return {}
    if not isinstance(st, dict):
        raise EdgeError("invalid_state", "state must be an object", 422)
    _only_keys = {"muted", "listening", "speaking", "temp_c", "consent_open", "battery_pct"}
    extra = set(st) - _only_keys
    if extra:
        raise EdgeError("invalid_state", f"unexpected field(s): {sorted(map(str, extra))[:3]}", 422)
    out: dict = {}
    for k in ("muted", "listening", "speaking"):
        if k in st:
            if not isinstance(st[k], bool):
                raise EdgeError("invalid_state", f"{k} must be a boolean", 422)
            out[k] = st[k]
    if "temp_c" in st:
        out["temp_c"] = _num(st["temp_c"], -50, 150, "temp_c")
    if "battery_pct" in st:
        out["battery_pct"] = _num(st["battery_pct"], 0, 100, "battery_pct")
    if "consent_open" in st:
        co = st["consent_open"]
        if not isinstance(co, list) or len(co) > len(CONSENT_KINDS) or any(c not in CONSENT_KINDS for c in co):
            raise EdgeError("invalid_state", "consent_open must be a list of audio|presence|sensors", 422)
        out["consent_open"] = sorted(set(co))
    return out


# --- device-facing operations -----------------------------------------------------------------

def _publish(payload: dict) -> None:
    try:
        from hub import events
        events.publish("signals", payload)
    except Exception:  # noqa: BLE001 - the bus is best effort
        pass


def _log(name: str, **fields) -> None:
    try:
        from hub import logs
        logs.event(name, **fields)
    except Exception:  # noqa: BLE001
        pass


def register(grant_id: str, grant_name: str, name: object, fw: object, caps: object) -> dict:
    """Create or refresh THIS grant's registry row. The key is the verified grant id; there is no way to name another."""
    if name is not None:
        nm = clean_name(name)
    else:
        nm = grant_name if _SAFE_NAME.fullmatch(grant_name or "") else "edge-device"
    fwv, cp = clean_fw(fw), clean_caps(caps)
    t = now()
    with db() as conn:
        row = conn.execute("SELECT quarantined_at FROM edge_devices WHERE grant_id=?", (grant_id,)).fetchone()
        if row is not None and row["quarantined_at"]:
            raise EdgeError("quarantined", "device is quarantined by the owner", 403)
        if row is None:
            if conn.execute("SELECT COUNT(*) FROM edge_devices").fetchone()[0] >= MAX_DEVICES:
                raise EdgeError("too_many_devices", "device registry is full", 429)
            conn.execute("INSERT INTO edge_devices(grant_id, name, fw_version, caps, registered, last_seen) VALUES (?,?,?,?,?,?)",
                         (grant_id, nm, fwv, json.dumps(cp), t, t))
        else:
            conn.execute("UPDATE edge_devices SET name=COALESCE(?, name), fw_version=?, caps=?, last_seen=?, offline_notified=0 "
                         "WHERE grant_id=?", (nm if name is not None else None, fwv, json.dumps(cp), t, grant_id))
    _log("edge.registered", grant=grant_id[:8])
    return {"device_id": grant_id, "registered": True, "online_ttl_s": ONLINE_TTL, "consent": consent_for(grant_id)}


def _require_registered(conn: sqlite3.Connection, grant_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM edge_devices WHERE grant_id=?", (grant_id,)).fetchone()
    if row is None:
        raise EdgeError("not_registered", "call /edge/v1/register first", 409)
    if row["quarantined_at"]:
        raise EdgeError("quarantined", "device is quarantined by the owner", 403)
    return row


def heartbeat(grant_id: str, state: object) -> dict:
    st = clean_state(state)
    if not _hit(grant_id, "hb", 1, HEARTBEAT_LIMIT):
        raise EdgeError("rate_limited", "heartbeats are limited to 6/min", 429)
    t = now()
    with db() as conn:
        row = _require_registered(conn, grant_id)
        was_offline = bool(row["offline_notified"])
        merged = {**json.loads(row["last_state"] or "{}"), **st}
        conn.execute("UPDATE edge_devices SET last_seen=?, last_state=?, offline_notified=0 WHERE grant_id=?",
                     (t, json.dumps(merged), grant_id))
    if was_offline:
        _publish({"type": "edge_online", "device_id": grant_id})
    consent = consent_for(grant_id)
    out: dict = {"ok": True, "consent": consent}
    if "consent_open" in st and sorted(consent["open"]) != st["consent_open"]:
        out["consent_mismatch"] = sorted(consent["open"])    # informational: the hub's windows are the authority
    return out


def _in_window(win: tuple[float, float] | None, t: float, ts_dev: float | None, late: bool) -> bool:
    """Is this event covered by an open consent window? The hub's clock decides for live events; an event the device
    stamped (and every ``late`` replay) must also have been CAPTURED inside the window, so audio recorded while the
    window was closed can never be laundered through a later window by uploading it afterwards."""
    if win is None:
        return False
    opened_at, until = win
    if late and ts_dev is None:
        return False                                      # a replay with no capture time cannot be shown to be consented
    if ts_dev is None:
        return True
    return opened_at <= ts_dev <= min(until, t + CLOCK_SKEW) and ts_dev <= t + CLOCK_SKEW


def ingest(grant_id: str, events: object) -> dict:
    if not isinstance(events, list) or not 1 <= len(events) <= MAX_BATCH:
        raise EdgeError("invalid_batch", f"events must be a list of 1-{MAX_BATCH}", 422)
    parsed = [clean_event(e) for e in events]            # validate the WHOLE batch before storing any of it
    if not _hit(grant_id, "ev", len(parsed), EVENT_LIMIT):
        raise EdgeError("rate_limited", "event rate limit exceeded", 429)
    t = now()
    accepted = dropped = 0
    with db() as conn:
        _require_registered(conn, grant_id)
        windows = {r["kind"]: (r["opened_at"], r["until"]) for r in
                   conn.execute("SELECT kind, opened_at, until FROM edge_consent WHERE grant_id=? AND until>?", (grant_id, t))}
        for ckind, kind, payload, ts_dev, late in parsed:
            if not _in_window(windows.get(ckind), t, ts_dev, late):
                dropped += 1
                continue
            payload["untrusted_source"] = TAINT
            conn.execute("INSERT INTO edge_events(grant_id, kind, ts_hub, ts_device, late, payload) VALUES (?,?,?,?,?,?)",
                         (grant_id, kind, t, ts_dev, int(late), json.dumps(payload)))
            accepted += 1
        if dropped:
            conn.execute("UPDATE edge_devices SET dropped_no_consent=dropped_no_consent+? WHERE grant_id=?", (dropped, grant_id))
        conn.execute("UPDATE edge_devices SET last_seen=?, offline_notified=0 WHERE grant_id=?", (t, grant_id))
        conn.execute("DELETE FROM edge_events WHERE grant_id=? AND id <= "
                     "(SELECT COALESCE(MAX(id),0) FROM edge_events WHERE grant_id=?) - ?", (grant_id, grant_id, EVENTS_KEPT))
    if dropped:
        _log("edge.dropped_no_consent", grant=grant_id[:8], n=dropped)
    return {"accepted": accepted, "dropped_no_consent": dropped}


# --- consent windows (owner) --------------------------------------------------------------------

def open_consent(grant_id: str, kinds: object, minutes: object, by: str | None) -> dict:
    if not isinstance(kinds, list) or not kinds or any(k not in CONSENT_KINDS for k in kinds):
        raise EdgeError("invalid_kinds", f"kinds must be a non-empty list of {list(CONSENT_KINDS)}", 422)
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= MAX_CONSENT_MINUTES:
        raise EdgeError("invalid_minutes", f"minutes must be 1-{MAX_CONSENT_MINUTES}", 422)
    t = now()
    with db() as conn:
        _require_registered(conn, grant_id)
        for k in sorted(set(kinds)):
            cur = conn.execute("SELECT opened_at FROM edge_consent WHERE grant_id=? AND kind=? AND until>?", (grant_id, k, t)).fetchone()
            opened = cur["opened_at"] if cur else t           # extending a live window keeps its start; a gap is never covered
            conn.execute("INSERT OR REPLACE INTO edge_consent(grant_id, kind, until, opened_at, opened_by) VALUES (?,?,?,?,?)",
                         (grant_id, k, t + minutes * 60, opened, by))
    _log("edge.consent_open", grant=grant_id[:8], kinds=",".join(sorted(set(kinds))), minutes=minutes)
    return consent_for(grant_id)


def close_consent(grant_id: str, kinds: object = None) -> dict:
    with db() as conn:
        if kinds is None:
            conn.execute("DELETE FROM edge_consent WHERE grant_id=?", (grant_id,))
        else:
            if not isinstance(kinds, list) or any(k not in CONSENT_KINDS for k in kinds):
                raise EdgeError("invalid_kinds", "bad kinds", 422)
            for k in kinds:
                conn.execute("DELETE FROM edge_consent WHERE grant_id=? AND kind=?", (grant_id, k))
    _log("edge.consent_close", grant=grant_id[:8])
    return consent_for(grant_id)


def consent_for(grant_id: str) -> dict:
    t = now()
    with db() as conn:
        rows = conn.execute("SELECT kind, until FROM edge_consent WHERE grant_id=? AND until>? ORDER BY kind", (grant_id, t)).fetchall()
    return {"open": [r["kind"] for r in rows], "until": {r["kind"]: r["until"] for r in rows}}


# --- owner views ----------------------------------------------------------------------------------

def _revoked(conn: sqlite3.Connection, grant_id: str) -> bool:
    g = conn.execute("SELECT revoked_at FROM oauth_grants WHERE id=?", (grant_id,)).fetchone()
    return g is None or g["revoked_at"] is not None


def _view(conn: sqlite3.Connection, row: sqlite3.Row, t: float) -> dict:
    revoked = _revoked(conn, row["grant_id"])
    seen = row["last_seen"]
    online = bool(seen) and t - seen <= ONLINE_TTL and not revoked and not row["quarantined_at"]
    state = "revoked" if revoked else "quarantined" if row["quarantined_at"] else "online" if online else "offline"
    return {"device_id": row["grant_id"], "name": row["name"], "home_id": row["home_id"], "fw_version": row["fw_version"],
            "caps": json.loads(row["caps"] or "{}"), "state": state, "online": online, "last_seen": seen,
            "last_state": json.loads(row["last_state"] or "{}"), "dropped_no_consent": row["dropped_no_consent"],
            "registered": row["registered"], "untrusted_source": TAINT}


def list_devices() -> list[dict]:
    sweep()
    t = now()
    with db() as conn:
        return [_view(conn, r, t) for r in conn.execute("SELECT * FROM edge_devices ORDER BY registered").fetchall()]


def get_device(grant_id: str) -> dict | None:
    sweep()
    with db() as conn:
        row = conn.execute("SELECT * FROM edge_devices WHERE grant_id=?", (grant_id,)).fetchone()
        v = _view(conn, row, now()) if row else None
    if v:
        v["consent"] = consent_for(grant_id)
    return v


def recent_events(grant_id: str, limit: int = 50) -> list[dict]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM edge_events WHERE grant_id=? ORDER BY id DESC LIMIT ?",
                            (grant_id, max(1, min(limit, 200)))).fetchall()
    return [{"id": r["id"], "kind": r["kind"], "ts_hub": r["ts_hub"], "ts_device": r["ts_device"], "late": bool(r["late"]),
             **json.loads(r["payload"])} for r in rows]


def update_device(grant_id: str, name: object = None, home_id: object = None, set_home: bool = False) -> dict:
    with db() as conn:
        if conn.execute("SELECT 1 FROM edge_devices WHERE grant_id=?", (grant_id,)).fetchone() is None:
            raise EdgeError("not_found", "no such edge device", 404)
        if name is not None:
            conn.execute("UPDATE edge_devices SET name=? WHERE grant_id=?", (clean_name(name), grant_id))
        if set_home:
            conn.execute("UPDATE edge_devices SET home_id=? WHERE grant_id=?", (clean_home(home_id), grant_id))
    return get_device(grant_id) or {}


def which_house(max_age: float = 300.0) -> dict:
    """Presence per house for 'which house is anyone in': house -> {occupied, rooms, last_seen, devices}.

    Only devices that are online, not revoked/quarantined, bound to a home by the owner, and have an open presence window
    contribute; the newest in-window ``presence`` event per (device, room) wins. Values are untrusted (taint STRICT) and
    must be rendered fenced if they ever reach a prompt."""
    t = now()
    out: dict[str, dict] = {}
    with db() as conn:
        for row in conn.execute("SELECT * FROM edge_devices WHERE home_id IS NOT NULL").fetchall():
            v = _view(conn, row, t)
            house = out.setdefault(row["home_id"], {"occupied": False, "rooms": {}, "last_seen": None, "devices": 0,
                                                    "untrusted_source": TAINT})
            house["devices"] += 1
            if v["last_seen"] and (house["last_seen"] is None or v["last_seen"] > house["last_seen"]):
                house["last_seen"] = v["last_seen"]
            if not v["online"]:
                continue
            if conn.execute("SELECT 1 FROM edge_consent WHERE grant_id=? AND kind='presence' AND until>?",
                            (row["grant_id"], t)).fetchone() is None:
                continue
            seen: set[str] = set()
            # effective time: a replayed (late) event counts at its capture time, never at its upload time, so an old
            # "occupied" cannot overwrite a fresher live reading or make a house look occupied now
            for ev in conn.execute("SELECT payload FROM edge_events WHERE grant_id=? AND kind='presence' AND "
                                   "(CASE WHEN late=1 AND ts_device IS NOT NULL THEN ts_device ELSE ts_hub END)>? "
                                   "ORDER BY (CASE WHEN late=1 AND ts_device IS NOT NULL THEN ts_device ELSE ts_hub END) DESC, id DESC",
                                   (row["grant_id"], t - max_age)):
                p = json.loads(ev["payload"])
                if p["room"] in seen:
                    continue
                seen.add(p["room"])
                house["rooms"][p["room"]] = p["occupied"]
                house["occupied"] = house["occupied"] or p["occupied"]
    return out


# --- offline / compromise handling ----------------------------------------------------------------

def sweep() -> list[str]:
    """Emit one ``edge_offline`` signal per device that went quiet, and purge everything buffered from revoked grants
    (a compromised device's data is not kept). Cheap; called on every owner read. Returns the newly offline ids."""
    t = now()
    went: list[str] = []
    with db() as conn:
        for row in conn.execute("SELECT * FROM edge_devices").fetchall():
            if _revoked(conn, row["grant_id"]):
                conn.execute("DELETE FROM edge_consent WHERE grant_id=?", (row["grant_id"],))
                conn.execute("DELETE FROM edge_events WHERE grant_id=?", (row["grant_id"],))
                continue
            stale = row["last_seen"] is None or t - row["last_seen"] > ONLINE_TTL
            if stale and not row["offline_notified"] and not row["quarantined_at"]:
                conn.execute("UPDATE edge_devices SET offline_notified=1 WHERE grant_id=?", (row["grant_id"],))
                went.append(row["grant_id"])
    for gid in went:
        _publish({"type": "edge_offline", "device_id": gid})
        _log("edge.offline", grant=gid[:8])
    return went


def quarantine(grant_id: str, reason: str = "owner_quarantined") -> dict:
    """Owner marks a device compromised: close every consent window, drop its buffered events, revoke its grant (its
    sockets and tokens die now). The registry row stays for the audit trail (state = quarantined/revoked)."""
    from hub.oauth import service
    with db() as conn:
        if conn.execute("SELECT 1 FROM edge_devices WHERE grant_id=?", (grant_id,)).fetchone() is None:
            raise EdgeError("not_found", "no such edge device", 404)
        conn.execute("UPDATE edge_devices SET quarantined_at=? WHERE grant_id=?", (now(), grant_id))
        conn.execute("DELETE FROM edge_consent WHERE grant_id=?", (grant_id,))
        conn.execute("DELETE FROM edge_events WHERE grant_id=?", (grant_id,))
    service.revoke_grant(grant_id, reason)
    _publish({"type": "edge_quarantined", "device_id": grant_id})
    _log("edge.quarantined", grant=grant_id[:8])
    return get_device(grant_id) or {}
