"""Forge store: SQLite tables (forge_tools, forge_versions, forge_events, risk tables), content-addressed versions,
quotas, retention, integrity-on-read.

* A version is keyed by its content hash (manifest + code + tests). Putting the same bytes twice is a no-op; any
  change is a NEW row that starts at ``draft`` (hash pin, FG-I6/FG-I12). The store never accepts a tier from callers.
* Tier changes go only through ``hub.forge.lifecycle`` (it alone calls the underscore methods below).
* Every read re-hashes the stored bundle. A mismatch (tampered row) auto-suspends the version with reason
  ``tampered`` and returns a BLOCKED view with no code or manifest content.
* The path is injected (temp DB in tests); this module never opens the real DB by itself and has no import-time I/O.
* SA-F1 #13: every version row and every tool row carries an HMAC SEAL over (name, hash, tier, tier_by, tier_at,
  prev_tier, ever_approved, carry_risk, checker identity, parent_hash / name, active_hash). A row whose seal does not
  verify is treated as tampered (suspended, ``row_tampered``). LIMIT: the per-store random key lives in the same DB file
  (``forge_meta``), so this detects accidental or partial offline edits, not an attacker who can rewrite the whole
  file; the file itself is protected by the gate's protected-paths set.
* SA-F1 #5: risk state is materialised (``forge_risk_floor``, ``forge_risk_log``) and never pruned; the audit table
  ``forge_events`` has retention that never deletes risk-relevant kinds.
* SA-F1 #14: ``now()`` never goes backwards (high-water mark persisted in ``forge_meta``), drafts purge on the 30-day
  rule independent of quotas, and a quota hit purges the OLDEST unapproved draft instead of blocking.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
from dataclasses import dataclass, replace
from typing import Any

from hub.forge import manifest as mf

TIERS = ("draft", "quarantined", "approved_per_call", "approved_for_task", "trusted",
         "suspended", "retired", "rejected", "superseded")
APPROVED_TIERS = ("approved_per_call", "approved_for_task", "trusted")
DAY = 86400.0
DRAFT_RETENTION_S = 30 * DAY      # UD-F16: drafts and rejects are kept 30 days; every approved version is kept
RETIRE_UNDO_S = 30 * DAY
EVENT_RETENTION_S = 180 * DAY     # audit rows older than this are pruned ...
MAX_EVENTS = 20_000               # ... and the audit table is capped at this many rows ...
# ... except kinds that matter for risk or incident history, which are never deleted.
# F6-1: ``tier`` rows are the approval / demotion / reject history (who, what, when) and are protected too: never pruned by age,
# by the row cap or by a forward clock jump. They are tiny (one row per owner decision / transition).
PROTECTED_EVENT_KINDS = ("risk_raise", "risk_set", "tampered", "row_tampered", "tool_tampered", "tier")
_SEP = "\x1f"
_PURGEABLE = "tier IN ('draft','rejected') AND ever_approved=0"

_MIGRATIONS = (
    """
    CREATE TABLE forge_tools (
        name TEXT PRIMARY KEY,
        created_at REAL NOT NULL,
        active_hash TEXT
    );
    CREATE TABLE forge_versions (
        hash TEXT PRIMARY KEY,
        name TEXT NOT NULL REFERENCES forge_tools(name),
        parent_hash TEXT,
        tier TEXT NOT NULL,
        tier_by TEXT NOT NULL,
        tier_at REAL NOT NULL,
        tier_reason TEXT NOT NULL DEFAULT '',
        prev_tier TEXT,
        ever_approved INTEGER NOT NULL DEFAULT 0,
        manifest_json TEXT NOT NULL,
        code BLOB NOT NULL,
        tests BLOB NOT NULL,
        provenance_json TEXT NOT NULL,
        created_at REAL NOT NULL
    );
    CREATE INDEX forge_versions_name ON forge_versions(name);
    CREATE TABLE forge_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        name TEXT NOT NULL,
        hash TEXT,
        kind TEXT NOT NULL,
        actor TEXT NOT NULL DEFAULT '',
        from_tier TEXT,
        to_tier TEXT,
        reason TEXT NOT NULL DEFAULT '',
        detail TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX forge_events_name ON forge_events(name, id);
    """,
    # 2: SA-F1 (seals, checker evidence, carried risk, materialised risk floor, persisted clock)
    """
    CREATE TABLE forge_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    ALTER TABLE forge_versions ADD COLUMN carry_risk TEXT NOT NULL DEFAULT '[]';
    ALTER TABLE forge_versions ADD COLUMN checker_version INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE forge_versions ADD COLUMN checker_digest TEXT NOT NULL DEFAULT '';
    ALTER TABLE forge_versions ADD COLUMN seal TEXT NOT NULL DEFAULT '';
    ALTER TABLE forge_tools ADD COLUMN seal TEXT NOT NULL DEFAULT '';
    CREATE TABLE forge_risk_floor (
        name TEXT PRIMARY KEY,
        floor TEXT NOT NULL DEFAULT '[]',
        updated_at REAL NOT NULL
    );
    CREATE TABLE forge_risk_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        name TEXT NOT NULL,
        hash TEXT,
        kind TEXT NOT NULL,
        actor TEXT NOT NULL,
        risks TEXT NOT NULL
    );
    CREATE INDEX forge_risk_log_name ON forge_risk_log(name, id);
    """,
)


class StoreError(RuntimeError):
    pass


class TierMoved(StoreError):
    """F6-1: the version's tier is no longer the one the caller based its decision on (compare-and-swap failed)."""


class QuotaError(StoreError):
    pass


@dataclass(frozen=True)
class Quotas:
    max_tools: int = 50
    max_versions_per_tool: int = 20
    max_versions_total: int = 200


@dataclass(frozen=True)
class Version:
    hash: str
    name: str
    tier: str
    tier_by: str
    tier_at: float
    tier_reason: str
    prev_tier: str | None
    ever_approved: bool
    parent_hash: str | None
    created_at: float
    manifest_json: str            # "" when blocked
    code: bytes                   # b"" when blocked
    tests: bytes                  # b"" when blocked
    provenance: mf.Provenance
    integrity_ok: bool = True
    carry_risk: tuple = ()        # effective risk of the predecessor at creation (FG-62/63), never lowered by a revision
    checker_version: int = 0      # static-checker version that last accepted this exact bundle (0 = never)
    checker_digest: str = ""      # rules digest of that checker

    @property
    def blocked(self) -> bool:
        return not self.integrity_ok

    @property
    def manifest(self) -> mf.ToolManifest:
        if not self.integrity_ok:
            raise StoreError("version failed its integrity check")
        return mf.from_stored(self.manifest_json, self.provenance)


class _SystemClock:
    def time(self) -> float:
        import time
        return time.time()


class Store:
    def __init__(self, path: str = ":memory:", *, clock: Any = None, quotas: Quotas = Quotas()) -> None:
        self.clock = clock or _SystemClock()
        self.quotas = quotas
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._key = b""
        self._hw = 0.0                # persisted high-water clock
        self._hw_saved = 0.0
        self._migrate()
        self._load_meta()
        self.purge()

    # ------------------------------------------------------------ plumbing
    def now(self) -> float:
        """Monotonic over the life of the DB file: a wall-clock jump backwards never lowers it (age gates, the
        retirement-undo window and draft retention all read this)."""
        t = float(self.clock.time())
        if t > self._hw:
            self._hw = t
        return self._hw

    def _persist_clock(self) -> None:
        """Write the high-water mark (called inside every write path)."""
        if self._hw > self._hw_saved:
            self._db.execute("INSERT INTO forge_meta(key,value) VALUES('last_seen',?) ON CONFLICT(key) DO UPDATE SET "
                             "value=excluded.value", (repr(self._hw),))
            self._hw_saved = self._hw

    def _load_meta(self) -> None:
        with self._lock:
            row = self._db.execute("SELECT value FROM forge_meta WHERE key='hmac_key'").fetchone()
            if row is None:
                self._db.execute("INSERT INTO forge_meta(key,value) VALUES('hmac_key',?)", (secrets.token_hex(32),))
                row = self._db.execute("SELECT value FROM forge_meta WHERE key='hmac_key'").fetchone()
            self._key = bytes.fromhex(row[0])
            ls = self._db.execute("SELECT value FROM forge_meta WHERE key='last_seen'").fetchone()
            try:
                self._hw = self._hw_saved = float(ls[0]) if ls else 0.0
            except ValueError:
                self._hw = self._hw_saved = 0.0
            self.now()

    # ---- seals (SA-F1 #13)
    def _version_seal(self, r: Any) -> str:
        parts = ("v1", r["name"], r["hash"], r["tier"], r["tier_by"], repr(float(r["tier_at"])), r["prev_tier"] or "",
                 str(int(r["ever_approved"])), r["carry_risk"], str(int(r["checker_version"])), r["checker_digest"],
                 r["parent_hash"] or "")
        return hmac.new(self._key, _SEP.join(parts).encode("utf-8"), hashlib.sha256).hexdigest()

    def _tool_seal(self, name: str, active_hash: str | None, created_at: float) -> str:
        parts = ("t1", name, active_hash or "", repr(float(created_at)))
        return hmac.new(self._key, _SEP.join(parts).encode("utf-8"), hashlib.sha256).hexdigest()

    def _reseal(self, hash_: str) -> None:
        r = self._row(hash_)
        if r is not None:
            self._db.execute("UPDATE forge_versions SET seal=? WHERE hash=?", (self._version_seal(r), hash_))

    def _reseal_tool(self, name: str) -> None:
        t = self._db.execute("SELECT name, active_hash, created_at FROM forge_tools WHERE name=?", (name,)).fetchone()
        if t is not None:
            self._db.execute("UPDATE forge_tools SET seal=? WHERE name=?",
                             (self._tool_seal(t["name"], t["active_hash"], t["created_at"]), name))

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _migrate(self) -> None:
        with self._lock:
            ver = self._db.execute("PRAGMA user_version").fetchone()[0]
            for i in range(ver, len(_MIGRATIONS)):
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    for stmt in _MIGRATIONS[i].split(";"):
                        if stmt.strip():
                            self._db.execute(stmt)
                    self._db.execute(f"PRAGMA user_version = {i + 1}")
                    self._db.execute("COMMIT")
                except Exception:
                    self._db.execute("ROLLBACK")
                    raise
            if ver < 2:
                self._upgrade_to_v2()

    def _upgrade_to_v2(self) -> None:
        """One-time upgrade of rows written before seals existed: they are trusted ONCE here and sealed, and old risk
        events are copied into the materialised risk tables. From now on an empty/invalid seal is tampering."""
        self._load_meta()
        self._db.execute("BEGIN IMMEDIATE")
        try:
            for ev in self._db.execute("SELECT * FROM forge_events WHERE kind IN ('risk_raise','risk_set') "
                                       "ORDER BY id").fetchall():
                try:
                    risks = list(json.loads(ev["detail"] or "{}").get("risks", []))
                except (ValueError, AttributeError):
                    risks = ["destructive", "outbound", "spend"]
                self._db.execute("INSERT INTO forge_risk_log(ts,name,hash,kind,actor,risks) VALUES(?,?,?,?,?,?)",
                                 (ev["ts"], ev["name"], ev["hash"], "set" if ev["kind"] == "risk_set" else "raise",
                                  ev["actor"], json.dumps(risks)))
                if ev["kind"] == "risk_raise" and ev["actor"] == "system":
                    self._merge_floor(ev["name"], risks)
            for r in self._db.execute("SELECT hash FROM forge_versions").fetchall():
                self._reseal(r["hash"])
            for t in self._db.execute("SELECT name FROM forge_tools").fetchall():
                self._reseal_tool(t["name"])
            self._db.execute("COMMIT")
        except Exception:
            self._db.execute("ROLLBACK")
            raise

    def schema_version(self) -> int:
        with self._lock:
            return self._db.execute("PRAGMA user_version").fetchone()[0]

    def _event(self, name: str, hash_: str | None, kind: str, *, actor: str = "", from_tier: str | None = None,
               to_tier: str | None = None, reason: str = "", detail: dict | None = None) -> None:
        self._db.execute(
            "INSERT INTO forge_events(ts,name,hash,kind,actor,from_tier,to_tier,reason,detail) VALUES(?,?,?,?,?,?,?,?,?)",
            (self.now(), name, hash_, kind, actor, from_tier, to_tier, reason[:500], json.dumps(detail or {})))
        self._persist_clock()

    # ------------------------------------------------------------ writes
    def put_version(self, manifest: mf.ToolManifest, code: bytes, tests: bytes, *, carry_risk=()) -> Version:
        """Store a bundle as a DRAFT (never above). Idempotent on identical content. The session taint recorded in
        provenance never drops below the parent's (FG-I8). ``carry_risk`` is the predecessor's effective risk
        (computed by the lifecycle) and is part of the sealed row."""
        h = mf.bundle_hash(manifest, code, tests)
        carry = json.dumps(sorted(set(carry_risk)))
        with self._lock:
            existing = self._row(h)
            if existing is not None:
                return self._view(existing)
            self.purge()
            prov = manifest.provenance
            if prov.parent_hash:
                parent = self._row(prov.parent_hash)
                if parent is None or parent["name"] != manifest.name:
                    raise StoreError("parent version not found for this tool")
                pt = mf.Provenance.from_dict(json.loads(parent["provenance_json"])).session_taint
                if mf.taint_rank(pt) > mf.taint_rank(prov.session_taint):
                    prov = replace(prov, session_taint=pt)
            self._db.execute("BEGIN IMMEDIATE")
            try:
                db = self._db
                known = db.execute("SELECT 1 FROM forge_tools WHERE name=?", (manifest.name,)).fetchone()
                self._make_room(manifest.name, bool(known))
                known = db.execute("SELECT 1 FROM forge_tools WHERE name=?", (manifest.name,)).fetchone()
                now = self.now()
                if not known:
                    db.execute("INSERT INTO forge_tools(name, created_at, active_hash) VALUES(?,?,NULL)",
                               (manifest.name, now))
                    self._reseal_tool(manifest.name)
                db.execute(
                    "INSERT INTO forge_versions(hash,name,parent_hash,tier,tier_by,tier_at,tier_reason,manifest_json,"
                    "code,tests,provenance_json,created_at,carry_risk) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (h, manifest.name, prov.parent_hash, "draft", "system", now, "created",
                     mf.canonical_json(manifest).decode("utf-8"), code, tests, json.dumps(prov.to_dict()), now, carry))
                self._reseal(h)
                self._event(manifest.name, h, "created", actor=prov.author, to_tier="draft")
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
            return self._view(self._row(h))

    # ---- quotas: a hit purges the OLDEST unapproved draft; only when nothing is purgeable does it refuse
    def _purge_one(self, row: Any, reason: str) -> None:
        self._db.execute("CREATE TABLE IF NOT EXISTS forge_tombstones (hash TEXT PRIMARY KEY, ts REAL NOT NULL, "
                         "why TEXT NOT NULL DEFAULT '')")     # SA-F3 F-7: a purged hash can never be imported again
        self._db.execute("INSERT OR IGNORE INTO forge_tombstones(hash, ts, why) VALUES(?,?,?)",
                         (row["hash"], self.now(), reason[:200]))
        self._db.execute("DELETE FROM forge_versions WHERE hash=?", (row["hash"],))
        self._event(row["name"], row["hash"], "purged", actor="system", reason=reason)
        self._db.execute("DELETE FROM forge_tools WHERE name=? AND NOT EXISTS (SELECT 1 FROM forge_versions WHERE name=?)",
                         (row["name"], row["name"]))

    def _oldest_draft(self, name: str | None = None) -> Any:
        q = "SELECT hash,name FROM forge_versions WHERE " + _PURGEABLE
        a: tuple = ()
        if name is not None:
            q, a = q + " AND name=?", (name,)
        return self._db.execute(q + " ORDER BY tier_at, rowid LIMIT 1", a).fetchone()

    def _make_room(self, name: str, known: bool) -> None:
        db, q = self._db, self.quotas
        while db.execute("SELECT COUNT(*) FROM forge_versions WHERE name=?", (name,)).fetchone()[0] >= q.max_versions_per_tool:
            victim = self._oldest_draft(name)
            if victim is None:
                raise QuotaError("too many versions of this tool")
            self._purge_one(victim, "quota")
        while db.execute("SELECT COUNT(*) FROM forge_versions").fetchone()[0] >= q.max_versions_total:
            victim = self._oldest_draft()
            if victim is None:
                raise QuotaError("too many stored forge versions")
            self._purge_one(victim, "quota")
        if not known:
            while db.execute("SELECT COUNT(*) FROM forge_tools").fetchone()[0] >= q.max_tools:
                t = db.execute(
                    "SELECT t.name FROM forge_tools t WHERE NOT EXISTS (SELECT 1 FROM forge_versions v WHERE "
                    "v.name=t.name AND NOT (" + _PURGEABLE.replace("tier", "v.tier").replace("ever_approved",
                                                                                           "v.ever_approved") +
                    ")) ORDER BY t.created_at LIMIT 1").fetchone()
                if t is None:
                    raise QuotaError("too many forged tools")
                for v in db.execute("SELECT hash,name FROM forge_versions WHERE name=?", (t["name"],)).fetchall():
                    self._purge_one(v, "quota")
                db.execute("DELETE FROM forge_tools WHERE name=?", (t["name"],))

    def purge(self) -> int:
        """Retention (UD-F16): drop drafts/rejects never approved and older than 30 days, independent of any quota.
        Approved versions stay. Also prunes the audit table (risk-relevant kinds are never deleted)."""
        with self._lock:
            cutoff = self.now() - DRAFT_RETENTION_S
            rows = self._db.execute(
                "SELECT hash,name FROM forge_versions WHERE " + _PURGEABLE + " AND tier_at < ?", (cutoff,)).fetchall()
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for r in rows:
                    self._purge_one(r, "retention")
                self._db.execute("DELETE FROM forge_tools WHERE name NOT IN (SELECT name FROM forge_versions)")
                self._prune_events()
                self._persist_clock()
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            return len(rows)

    def _prune_events(self) -> int:
        marks = ",".join("?" for _ in PROTECTED_EVENT_KINDS)
        cur = self._db.execute("DELETE FROM forge_events WHERE kind NOT IN (%s) AND ts < ?" % marks,
                               PROTECTED_EVENT_KINDS + (self.now() - EVENT_RETENTION_S,))
        n = cur.rowcount or 0
        top = self._db.execute("SELECT MAX(id) FROM forge_events").fetchone()[0] or 0
        if top > MAX_EVENTS:
            cur = self._db.execute("DELETE FROM forge_events WHERE kind NOT IN (%s) AND id <= ?" % marks,
                                   PROTECTED_EVENT_KINDS + (top - MAX_EVENTS,))
            n += cur.rowcount or 0
        return n

    def prune_events(self) -> int:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                n = self._prune_events()
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            return n

    def _set_tier(self, hash_: str, tier: str, *, by: str, why: str, supersede_others: bool = False,
                  detail: dict | None = None, checker: tuple[int, str] | None = None,
                  in_txn=None, expected_tier: str | None = None) -> Version:
        """LIFECYCLE ONLY. ``expected_tier`` (F6-1) is the tier the caller decided on: inside the write transaction the
        row is re-read and ``TierMoved`` is raised if it differs (compare-and-swap, also across processes). ``in_txn(store)`` (F6-3) runs inside the same transaction, before COMMIT: its writes and the tier
        change are all-or-nothing. Applies a tier change atomically (and, for a new approval, supersedes older approved
        hashes of the same tool and points ``active_hash`` at this one). ``checker`` = (version, digest) of the static
        checker run by the lifecycle on exactly these bytes."""
        if tier not in TIERS:
            raise StoreError("unknown tier")
        with self._lock:
            row = self._row(hash_)
            if row is None:
                raise StoreError("unknown version")
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._row(hash_)                         # re-read under the write lock: the CAS basis
                if row is None:
                    raise StoreError("unknown version")
                name, old = row["name"], row["tier"]
                if expected_tier is not None:
                    cur = old
                    if tier in APPROVED_TIERS:
                        cur = self._view(row).tier            # an up-move also re-checks integrity (tamper suspends)
                    if cur != expected_tier or old != expected_tier:
                        raise TierMoved("the tool changed state; review it again")
                now = self.now()
                ever = 1 if (row["ever_approved"] or tier in APPROVED_TIERS) else 0
                self._db.execute(
                    "UPDATE forge_versions SET tier=?, tier_by=?, tier_at=?, tier_reason=?, prev_tier=?, ever_approved=? "
                    "WHERE hash=?", (tier, by, now, why[:500], old, ever, hash_))
                if checker is not None:
                    self._db.execute("UPDATE forge_versions SET checker_version=?, checker_digest=? WHERE hash=?",
                                     (int(checker[0]), checker[1], hash_))
                self._reseal(hash_)
                if tier in APPROVED_TIERS:
                    if supersede_others:
                        for o in self._db.execute(
                                "SELECT hash,tier FROM forge_versions WHERE name=? AND hash<>? AND tier IN "
                                "('approved_per_call','approved_for_task','trusted')", (name, hash_)).fetchall():
                            self._db.execute("UPDATE forge_versions SET tier='superseded', tier_by=?, tier_at=?, "
                                             "tier_reason='superseded by a newer approved version', prev_tier=? "
                                             "WHERE hash=?", ("system", now, o["tier"], o["hash"]))
                            self._reseal(o["hash"])
                            self._event(name, o["hash"], "superseded", actor="system", from_tier=o["tier"],
                                        to_tier="superseded")
                    self._db.execute("UPDATE forge_tools SET active_hash=? WHERE name=?", (hash_, name))
                else:
                    self._db.execute("UPDATE forge_tools SET active_hash=NULL WHERE name=? AND active_hash=?",
                                     (name, hash_))
                self._reseal_tool(name)
                self._event(name, hash_, "tier", actor=by, from_tier=old, to_tier=tier, reason=why, detail=detail)
                if in_txn is not None:
                    in_txn(self)
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            return self._view(self._row(hash_))

    def _stamp_checker(self, hash_: str, checker: tuple[int, str]) -> None:
        """LIFECYCLE ONLY: record that the (re-run) static checker still accepts this exact bundle."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("UPDATE forge_versions SET checker_version=?, checker_digest=? WHERE hash=?",
                                 (int(checker[0]), checker[1], hash_))
                self._reseal(hash_)
                self._persist_clock()
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def _log(self, name: str, hash_: str | None, kind: str, **kw) -> None:
        """LIFECYCLE/RISK: append an audit event."""
        with self._lock:
            self._event(name, hash_, kind, **kw)

    # ------------------------------------------------------------ materialised risk state (SA-F1 #5)
    def _risk_raise(self, name: str, hash_: str | None, risks, *, actor: str) -> bool:
        """LIFECYCLE ONLY. Append-only, transactional. A system raise also updates the permanent floor record. A raise
        that adds nothing since the last owner ``set`` is a no-op (no row), so spamming cannot grow the table."""
        add = sorted(set(risks))
        if not add:
            return False
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if actor == "system":
                    have = set(self.risk_floor(name))
                else:
                    last_set = self._db.execute("SELECT COALESCE(MAX(id),0) FROM forge_risk_log WHERE name=? AND "
                                                "kind='set'", (name,)).fetchone()[0]
                    have = set()
                    for r in self._db.execute("SELECT risks FROM forge_risk_log WHERE name=? AND kind='raise' AND "
                                              "id>?", (name, last_set)).fetchall():
                        have |= set(json.loads(r[0]))
                    have |= set(self.risk_floor(name))
                if set(add) <= have:
                    self._db.execute("COMMIT")
                    return False
                self._db.execute("INSERT INTO forge_risk_log(ts,name,hash,kind,actor,risks) VALUES(?,?,?,?,?,?)",
                                 (self.now(), name, hash_, "raise", actor, json.dumps(add)))
                if actor == "system":
                    self._merge_floor(name, add)
                self._event(name, hash_, "risk_raise", actor=actor, detail={"risks": add})
                self._db.execute("COMMIT")
                return True
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def _risk_set(self, name: str, hash_: str, risks, *, actor: str) -> None:
        """LIFECYCLE ONLY (owner approval already verified): the owner-approved risk for THIS exact hash."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("INSERT INTO forge_risk_log(ts,name,hash,kind,actor,risks) VALUES(?,?,?,?,?,?)",
                                 (self.now(), name, hash_, "set", actor, json.dumps(sorted(set(risks)))))
                self._event(name, hash_, "risk_set", actor=actor, detail={"risks": sorted(set(risks))})
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def _merge_floor(self, name: str, risks) -> None:
        cur = self._db.execute("SELECT floor FROM forge_risk_floor WHERE name=?", (name,)).fetchone()
        have = set(json.loads(cur[0])) if cur else set()
        new = sorted(have | set(risks))
        self._db.execute("INSERT INTO forge_risk_floor(name,floor,updated_at) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE "
                         "SET floor=excluded.floor, updated_at=excluded.updated_at", (name, json.dumps(new), self.now()))

    def risk_floor(self, name: str) -> tuple[str, ...]:
        """Permanent per-tool floor: every risk the system ever observed. Never shrinks, never truncated."""
        with self._lock:
            r = self._db.execute("SELECT floor FROM forge_risk_floor WHERE name=?", (name,)).fetchone()
            return tuple(json.loads(r[0])) if r else ()

    def risk_log(self, name: str) -> list[dict]:
        """Every risk raise/set for a tool, oldest first (tiny: no-op raises are never stored, nothing is pruned)."""
        with self._lock:
            return [{"id": r["id"], "ts": r["ts"], "name": r["name"], "hash": r["hash"], "kind": r["kind"],
                     "actor": r["actor"], "risks": json.loads(r["risks"])}
                    for r in self._db.execute("SELECT * FROM forge_risk_log WHERE name=? ORDER BY id", (name,)).fetchall()]

    # ------------------------------------------------------------ reads
    def _row(self, hash_: str) -> sqlite3.Row | None:
        return self._db.execute("SELECT * FROM forge_versions WHERE hash=?", (hash_,)).fetchone()

    def _view(self, r: sqlite3.Row, *, verify: bool = True) -> Version:
        ok, why_bad = True, "tampered"
        if verify:
            try:
                mj = r["manifest_json"]
                ok = (mf.hash_parts(mj.encode("utf-8"), bytes(r["code"]), bytes(r["tests"])) == r["hash"]
                      and json.loads(mj).get("name") == r["name"])
            except Exception:  # noqa: BLE001 - any parse/shape failure is tamper
                ok = False
            if ok:
                try:
                    ok = hmac.compare_digest(str(r["seal"] or ""), self._version_seal(r))
                except Exception:  # noqa: BLE001
                    ok = False
                if not ok:
                    why_bad = "row_tampered"
        try:
            prov = mf.Provenance.from_dict(json.loads(r["provenance_json"]))
        except Exception:  # noqa: BLE001
            prov, ok = mf.Provenance(), False
        try:
            carry = tuple(json.loads(r["carry_risk"] or "[]"))
        except ValueError:
            carry = ("destructive", "outbound", "spend")
        tier, by, why = r["tier"], r["tier_by"], r["tier_reason"]
        if not ok:
            if not (tier == "suspended" and why in ("tampered", "row_tampered")):
                prev = tier if why_bad == "tampered" else None      # a forged row never names a tier to resume to
                self._db.execute("UPDATE forge_versions SET tier='suspended', tier_by='system', tier_at=?, "
                                 "tier_reason=?, prev_tier=? WHERE hash=? AND tier=?",
                                 (self.now(), why_bad, prev, r["hash"], tier))
                self._db.execute("UPDATE forge_tools SET active_hash=NULL WHERE name=? AND active_hash=?",
                                 (r["name"], r["hash"]))
                self._reseal(r["hash"])
                self._reseal_tool(r["name"])
                self._event(r["name"], r["hash"], why_bad, actor="system", from_tier=tier, to_tier="suspended",
                            reason=why_bad)
            return Version(r["hash"], r["name"], "suspended", "system", self.now(), why_bad, tier,
                           bool(r["ever_approved"]), r["parent_hash"], r["created_at"], "", b"", b"", prov, False,
                           ("destructive", "outbound", "spend"), 0, "")
        return Version(r["hash"], r["name"], tier, by, r["tier_at"], why, r["prev_tier"], bool(r["ever_approved"]),
                       r["parent_hash"], r["created_at"], r["manifest_json"], bytes(r["code"]), bytes(r["tests"]),
                       prov, True, carry, int(r["checker_version"]), r["checker_digest"])

    def get_version(self, hash_: str) -> Version | None:
        with self._lock:
            r = self._row(hash_)
            return self._view(r) if r else None

    def versions(self, name: str) -> list[Version]:
        with self._lock:
            return [self._view(r) for r in self._db.execute(
                "SELECT * FROM forge_versions WHERE name=? ORDER BY created_at, rowid", (name,)).fetchall()]

    def tool_names(self) -> list[str]:
        with self._lock:
            return [r[0] for r in self._db.execute("SELECT name FROM forge_tools ORDER BY name").fetchall()]

    def active(self, name: str) -> Version | None:
        """The version that may be offered/called: the active hash, only if its tier is approved AND intact AND the
        tool row's seal verifies (a forged ``active_hash`` is cleared and an incident logged)."""
        with self._lock:
            t = self._db.execute("SELECT * FROM forge_tools WHERE name=?", (name,)).fetchone()
            if not t:
                return None
            if not hmac.compare_digest(str(t["seal"] or ""), self._tool_seal(t["name"], t["active_hash"], t["created_at"])):
                self._db.execute("UPDATE forge_tools SET active_hash=NULL WHERE name=?", (name,))
                self._reseal_tool(name)
                self._event(name, t["active_hash"], "tool_tampered", actor="system", reason="tool row seal mismatch")
                return None
            if not t["active_hash"]:
                return None
            r = self._row(t["active_hash"])
            v = self._view(r) if r else None
            return v if v is not None and v.integrity_ok and v.tier in APPROVED_TIERS else None

    def verify(self, hash_: str) -> bool:
        """Pre-invocation integrity check; a failure suspends the version (reason ``tampered``)."""
        v = self.get_version(hash_)
        return bool(v and v.integrity_ok)

    def events(self, name: str | None = None, limit: int = 200) -> list[dict]:
        with self._lock:
            q, a = "SELECT * FROM forge_events", ()
            if name:
                q, a = q + " WHERE name=?", (name,)
            rows = self._db.execute(q + " ORDER BY id DESC LIMIT ?", a + (int(limit),)).fetchall()
            return [dict(r) for r in rows]

    def counts(self) -> dict:
        with self._lock:
            return {"tools": self._db.execute("SELECT COUNT(*) FROM forge_tools").fetchone()[0],
                    "versions": self._db.execute("SELECT COUNT(*) FROM forge_versions").fetchone()[0]}
