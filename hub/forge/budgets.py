"""Forge budgets, usage and incident bookkeeping (design 6.9, UD-F12). Persistent, per tool and per UTC day.

    forge_usage(name, day, calls, sandbox_s, hops, bytes_out, violations, declined)   one row per tool per day
    forge_state(name, fail_streak, approved_calls, violations, first_call_at, last_violation_at)
    forge_incidents(id, ts, name, hash, kind, detail)

The tables live in the SAME database as the forge store (they use the store's connection) and are created by this
module's own guarded migration (``forge_budget_meta.version``): ``store.py`` is owned by another chunk and its
migration list is not extended here. Nothing in this module reads or writes any other database.

Defaults (UD-F12): 50 calls per tool per day (``limits.calls_per_day`` of the manifest), 600 forge sandbox seconds per
day across all tools (setting ``forge_sandbox_s_per_day``, ADMIN_ONLY). Hops and bytes per tool per day are derived caps
(see ``MAX_HOPS_PER_DAY_FACTOR`` / ``MAX_BYTES_PER_TOOL_DAY``).

The class is pure bookkeeping: it never trips the breaker or suspends a tool itself (``hub.forge.bridge`` does, so the
lifecycle and breaker stay the single place for those actions).
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Callable

from hub.forge import lifecycle as lc
from hub.forge import store as fs

DEFAULT_SANDBOX_S_PER_DAY = 600
MAX_HOPS_PER_DAY_FACTOR = 10          # hops per tool per day <= calls_per_day * broker_calls... capped by this factor
MAX_BYTES_PER_TOOL_DAY = 8 * 1024 * 1024
FAIL_STREAK_TRIP = 3                  # consecutive runtime failures (the skills MAX_FAILURES rule)
DECLINED_PER_DAY_TRIP = 3             # MORE than this many declined hop cards in a day trips the breaker
VIOLATION_WINDOW_S = 24 * 3600

_SCHEMA_VERSION = 1
_DDL = (
    "CREATE TABLE IF NOT EXISTS forge_budget_meta (k TEXT PRIMARY KEY, v INTEGER NOT NULL)",
    """CREATE TABLE IF NOT EXISTS forge_usage (
        name TEXT NOT NULL, day TEXT NOT NULL, calls INTEGER NOT NULL DEFAULT 0, sandbox_s REAL NOT NULL DEFAULT 0,
        hops INTEGER NOT NULL DEFAULT 0, bytes_out INTEGER NOT NULL DEFAULT 0,
        violations INTEGER NOT NULL DEFAULT 0, declined INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (name, day))""",
    """CREATE TABLE IF NOT EXISTS forge_state (
        name TEXT PRIMARY KEY, fail_streak INTEGER NOT NULL DEFAULT 0, approved_calls INTEGER NOT NULL DEFAULT 0,
        violations INTEGER NOT NULL DEFAULT 0, first_call_at REAL, last_violation_at REAL)""",
    """CREATE TABLE IF NOT EXISTS forge_incidents (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, name TEXT NOT NULL, hash TEXT,
        kind TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{}')""",
    "CREATE INDEX IF NOT EXISTS forge_incidents_name ON forge_incidents(name, id)",
)


def _default_get(key: str) -> Any:
    from hub import settings
    return settings.get(key)


@dataclass(frozen=True)
class Reservation:
    """What the budgets say about one planned call (``Budgets.check``)."""
    ok: bool
    reason: str = ""       # coarse code: calls_per_day | sandbox_s_per_day | hops_per_day | bytes_per_day


class Budgets:
    def __init__(self, store: fs.Store, *, settings_get: Callable[[str], Any] | None = None) -> None:
        self.store = store
        self._get = settings_get or _default_get
        self._migrate()

    # ------------------------------------------------------------------ plumbing
    def _migrate(self) -> None:
        with self.store._lock:
            db = self.store._db
            db.execute("CREATE TABLE IF NOT EXISTS forge_budget_meta (k TEXT PRIMARY KEY, v INTEGER NOT NULL)")
            row = db.execute("SELECT v FROM forge_budget_meta WHERE k='version'").fetchone()
            have = row[0] if row else 0
            if have >= _SCHEMA_VERSION:
                return
            db.execute("BEGIN IMMEDIATE")
            try:
                for stmt in _DDL:
                    db.execute(stmt)
                db.execute("INSERT INTO forge_budget_meta(k, v) VALUES('version', ?) "
                           "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (_SCHEMA_VERSION,))
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise

    def day(self, now: float | None = None) -> str:
        t = self.store.now() if now is None else now
        return time.strftime("%Y-%m-%d", time.gmtime(t))

    def _sandbox_cap(self) -> float:
        try:
            v = self._get("forge_sandbox_s_per_day")
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                return float(v)
        except Exception:  # noqa: BLE001 - an unreadable setting never raises the cap
            pass
        return float(DEFAULT_SANDBOX_S_PER_DAY)

    def _row(self, name: str, day: str) -> dict:
        r = self.store._db.execute("SELECT * FROM forge_usage WHERE name=? AND day=?", (name, day)).fetchone()
        return dict(r) if r else {"name": name, "day": day, "calls": 0, "sandbox_s": 0.0, "hops": 0, "bytes_out": 0,
                                  "violations": 0, "declined": 0}

    # ------------------------------------------------------------------ queries
    def today(self, name: str) -> dict:
        with self.store._lock:
            return self._row(name, self.day())

    def sandbox_s_today(self) -> float:
        with self.store._lock:
            r = self.store._db.execute("SELECT COALESCE(SUM(sandbox_s),0) FROM forge_usage WHERE day=?",
                                       (self.day(),)).fetchone()
            return float(r[0])

    def check(self, name: str, limits: Any) -> Reservation:
        """May one more call of ``name`` start today? ``limits`` is the manifest ``Limits``."""
        with self.store._lock:
            u = self._row(name, self.day())
            calls_cap = int(getattr(limits, "calls_per_day", 50))
            hops_cap = calls_cap * max(1, min(int(getattr(limits, "broker_calls", 10)), MAX_HOPS_PER_DAY_FACTOR))
            if u["calls"] >= calls_cap:
                return Reservation(False, "calls_per_day")
            if self.sandbox_s_today() >= self._sandbox_cap():
                return Reservation(False, "sandbox_s_per_day")
            if u["hops"] >= hops_cap:
                return Reservation(False, "hops_per_day")
            if u["bytes_out"] >= MAX_BYTES_PER_TOOL_DAY:
                return Reservation(False, "bytes_per_day")
            return Reservation(True)

    def reserve(self, name: str, limits: Any) -> Reservation:
        """Atomic check-and-reserve (SA-F3 F-6): in ONE transaction, check every cap and, when they all pass, count the
        call. Parallel callers cannot both pass at ``calls == cap-1``. ``release`` refunds a reservation that never
        reached the sandbox (declined card, refusal); ``charge(..., reserved=True)`` books the finished call."""
        with self.store._lock:
            db = self.store._db
            db.execute("BEGIN IMMEDIATE")
            try:
                r = self.check(name, limits)
                if r.ok:
                    day = self.day()
                    db.execute("INSERT INTO forge_usage(name, day, calls) VALUES(?,?,1) "
                               "ON CONFLICT(name, day) DO UPDATE SET calls=calls+1", (name, day))
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
            return r

    def release(self, name: str) -> None:
        """Refund one reserved call (it never ran)."""
        with self.store._lock:
            db = self.store._db
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("UPDATE forge_usage SET calls=MAX(0, calls-1) WHERE name=? AND day=?", (name, self.day()))
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise

    def usage_stats(self, name: str) -> lc.UsageStats:
        """For ``Lifecycle.transition(..., usage=)`` promotion gates (approved calls, violations, first call)."""
        with self.store._lock:
            r = self.store._db.execute("SELECT * FROM forge_state WHERE name=?", (name,)).fetchone()
            if not r:
                return lc.UsageStats()
            return lc.UsageStats(int(r["approved_calls"]), int(r["violations"]), r["first_call_at"])

    def fail_streak(self, name: str) -> int:
        with self.store._lock:
            r = self.store._db.execute("SELECT fail_streak FROM forge_state WHERE name=?", (name,)).fetchone()
            return int(r[0]) if r else 0

    # ------------------------------------------------------------------ writes
    def charge(self, name: str, *, sandbox_s: float = 0.0, hops: int = 0, bytes_out: int = 0,
               ok: "bool | None" = False, started: bool = True, reserved: bool = False, count_approved: bool = True) -> int:
        """Book one finished call. ``ok`` resets the failure streak and counts as an approved call (unless
        ``count_approved`` is False: a dry run is not promotion evidence); a failed call extends the streak; ``ok=None``
        (a cancelled call) books the cost only. ``reserved``: the call was already counted by ``reserve``.
        Returns the streak after this call."""
        now, day = self.store.now(), self.day()
        with self.store._lock:
            db = self.store._db
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    "INSERT INTO forge_usage(name, day, calls, sandbox_s, hops, bytes_out) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(name, day) DO UPDATE SET calls=calls+excluded.calls, sandbox_s=sandbox_s+excluded.sandbox_s, "
                    "hops=hops+excluded.hops, bytes_out=bytes_out+excluded.bytes_out",
                    (name, day, 1 if (started and not reserved) else 0, max(0.0, float(sandbox_s)), max(0, int(hops)), max(0, int(bytes_out))))
                db.execute("INSERT OR IGNORE INTO forge_state(name) VALUES(?)", (name,))
                if ok is None:
                    pass
                elif ok and not count_approved:
                    db.execute("UPDATE forge_state SET fail_streak=0 WHERE name=?", (name,))
                elif ok:
                    db.execute("UPDATE forge_state SET fail_streak=0, approved_calls=approved_calls+1, "
                               "first_call_at=COALESCE(first_call_at, ?) WHERE name=?", (now, name))
                elif started:
                    db.execute("UPDATE forge_state SET fail_streak=fail_streak+1, first_call_at=COALESCE(first_call_at, ?) "
                               "WHERE name=?", (now, name))
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
            return self.fail_streak(name)

    def note_violation(self, name: str) -> bool:
        """A guard violation by ``name``. Returns True when ANOTHER tool also violated within 24 h (the caller then
        pauses the whole forge, design 6.9)."""
        now, day = self.store.now(), self.day()
        with self.store._lock:
            db = self.store._db
            other = db.execute("SELECT 1 FROM forge_state WHERE name<>? AND last_violation_at IS NOT NULL AND "
                               "last_violation_at>?", (name, now - VIOLATION_WINDOW_S)).fetchone()
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT INTO forge_usage(name, day, violations) VALUES(?,?,1) "
                           "ON CONFLICT(name, day) DO UPDATE SET violations=violations+1", (name, day))
                db.execute("INSERT OR IGNORE INTO forge_state(name) VALUES(?)", (name,))
                db.execute("UPDATE forge_state SET violations=violations+1, last_violation_at=?, "
                           "first_call_at=COALESCE(first_call_at, ?) WHERE name=?", (now, now, name))
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
            return other is not None

    def note_declined(self, name: str) -> int:
        """One declined hop card; returns today's count."""
        day = self.day()
        with self.store._lock:
            self.store._db.execute(
                "INSERT INTO forge_usage(name, day, declined) VALUES(?,?,1) "
                "ON CONFLICT(name, day) DO UPDATE SET declined=declined+1", (name, day))
            return int(self._row(name, day)["declined"])

    def incident(self, name: str, hash_: str | None, kind: str, detail: dict | None = None) -> None:
        with self.store._lock:
            self.store._db.execute("INSERT INTO forge_incidents(ts, name, hash, kind, detail) VALUES(?,?,?,?,?)",
                                   (self.store.now(), name, hash_, kind[:60], json.dumps(detail or {}, default=str)[:2000]))

    def incidents(self, name: str | None = None, limit: int = 100) -> list[dict]:
        with self.store._lock:
            q, a = "SELECT * FROM forge_incidents", ()
            if name:
                q, a = q + " WHERE name=?", (name,)
            return [dict(r) for r in self.store._db.execute(q + " ORDER BY id DESC LIMIT ?", a + (int(limit),)).fetchall()]
