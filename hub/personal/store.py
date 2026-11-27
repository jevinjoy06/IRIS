"""PM-01: the profile store. Additive, idempotent tables + SQL triggers + a validated CRUD API.

Design: docs/plans/2026-11-22-personal-model-design.md section 2.1 (``docs/PERSONAL-MODEL.md`` summarises).

* Tables are created by :func:`ensure_schema`, called ONCE from ``memory.init_db`` (guarded). They stay empty while the
  feature is off; nothing here reads settings and nothing here runs unless a caller (later PM chunks) calls it.
* Evidence and signals hold ids / counts / closed enums, never text. Tombstones hold a salted HMAC digest, never text.
* Triggers (pure SQL, so every delete path is covered): a deleted fact removes its item; a merged fact re-points its
  item to the keeper; an edited fact sends its items back to ``pending`` (the statement may be stale); a deleted item
  removes its evidence, history and receipts; a deleted turn removes evidence / signals / receipts that name it
  and sends an inferred item left with no evidence back to ``pending``.
* Logging: ids, category and slot family only. Never a statement, a value, or turn text.
* INV-1: this module imports nothing from risk / gate / approval code and none of them import it.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import sqlite3
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from hub.personal import policy

log = logging.getLogger("iris.personal")

# ------------------------------------------------------------------------------------------------ closed vocabularies
CATEGORIES = ("identity", "roles", "people", "places", "interests", "tastes", "habits", "style", "goals",
              "boundaries", "tech", "voice", "protected")
# Slot FAMILIES per category. "x" = exactly that slot; "x.*" = "x." plus one bounded name. Anything else is refused.
SLOTS: dict[str, tuple[str, ...]] = {
    "identity": ("address_as", "pronouns", "language", "birthday"),
    "roles": ("school", "program", "work", "schedule.*"),
    "people": ("people.*",),
    "places": ("home_city", "campus", "gym"),
    "interests": ("interest.*",),
    "tastes": ("taste.food", "taste.music", "taste.media", "taste.brand", "taste.other"),   # other: a low-sensitivity catch-all
    "habits": ("routine.*", "active_hours", "recurring_task.*"),
    "style": ("style.verbosity", "style.humor", "style.explain_depth", "style.units", "style.time_format",
              "style.clarify"),
    "goals": ("goal.*", "project.*"),
    "boundaries": ("never.*", "dont_mention.*"),
    "tech": ("editor", "os", "browser", "shell"),
    "voice": ("voice.speed", "voice.name"),
    "protected": ("health", "religion", "politics", "sexuality", "immigration", "finances"),
}
SOURCE_KINDS = ("stated", "confirmed_inference", "observed")
USER_STATES = ("confirmed", "pending", "rejected", "pinned", "hidden")
EVIDENCE_KINDS = ("supports", "contradicts")
# Sensitivity classes an item may carry. credential / id_number / third_party_* are NEVER stored (design 2.2, 3.4).
SENSITIVITY_CLASSES = frozenset({"health", "religion", "politics", "sexuality", "immigration", "finances", "minors",
                                 "precise_location", "unclassified"})
REFUSED_SENSITIVITY = frozenset({"id_number", "credential", "third_party_contact", "third_party_location"})
KNOB_CATEGORIES = frozenset({"style", "voice"})            # only these carry value_json

MAX_STATEMENT = 160
MAX_VALUE_JSON = 200
MAX_SLOT = 48
MAX_ITEMS_PER_PERSON = 500                                  # hard bound on the model's size
MAX_NEW_ITEMS_PER_DAY = 20                                  # SA-PM1 M6: IRIS-created items per person per UTC day (any state)
MAX_EVIDENCE_PER_ITEM = 100
MAX_LIST = 200                                              # ceiling on any list/search LIMIT
DEFAULT_LIST = 50
SIGNAL_RETENTION_DAYS = 90
REJECTED_RETENTION_DAYS = 30
TOMBSTONE_RETRY_DAYS = 30
MIN_RETENTION_DAYS, MAX_RETENTION_DAYS = 7, 365

TABLES = ("profile_items", "profile_evidence", "profile_signals", "profile_history", "profile_tombstones",
          "profile_persons", "profile_device_person", "turn_profile")

_ID = re.compile(r"[a-z0-9][a-z0-9_\-]{0,39}")
_SCOPE = re.compile(r"global|(?:device|home):[A-Za-z0-9_.\-]{1,64}")
_SLOT_NAME = re.compile(r"[a-z0-9][a-z0-9_\-]{0,39}")
_KEY = re.compile(r"[a-z0-9_.:\-]{1,64}")
_SHORT = re.compile(r"[A-Za-z0-9_.:\-]{1,64}")
_KIND = re.compile(r"[a-z][a-z0-9_]{0,31}")


class ProfileError(ValueError):
    """Invalid input or a refused operation. The message never contains profile text."""


class Tombstoned(ProfileError):
    """The owner rejected / forgot this statement; it is not silently re-learned."""


class NotFound(ProfileError):
    pass


class CapReached(ProfileError):
    """A per-turn / per-day / per-person cap is full (counts only; nothing was written)."""


# ------------------------------------------------------------------------------------------------------------- schema
_DDL = (
    "CREATE TABLE IF NOT EXISTS profile_items ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, person_id TEXT NOT NULL DEFAULT 'owner', "
    "scope TEXT NOT NULL DEFAULT 'global', category TEXT NOT NULL, slot TEXT NOT NULL, "
    "statement TEXT NOT NULL CHECK (length(statement) BETWEEN 1 AND 160), value_json TEXT, "
    "source_kind TEXT NOT NULL CHECK (source_kind IN ('stated','confirmed_inference','observed')), "
    "user_state TEXT NOT NULL CHECK (user_state IN ('confirmed','pending','rejected','pinned','hidden')), "
    "confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1), sensitivity TEXT, fact_id INTEGER, "
    "first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, reinforced INTEGER NOT NULL DEFAULT 0, "
    "contradicted INTEGER NOT NULL DEFAULT 0, expires_at TEXT, review_at TEXT, "
    "version INTEGER NOT NULL DEFAULT 1, superseded_by INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_profile_items_fact ON profile_items(fact_id)",
    "CREATE INDEX IF NOT EXISTS idx_profile_items_person ON profile_items(person_id, category, user_state)",
    "CREATE TABLE IF NOT EXISTS profile_evidence (item_id INTEGER NOT NULL, "
    "kind TEXT NOT NULL CHECK (kind IN ('supports','contradicts')), turn_id INTEGER, signal_id INTEGER, ts TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_profile_evidence_item ON profile_evidence(item_id)",
    "CREATE INDEX IF NOT EXISTS idx_profile_evidence_turn ON profile_evidence(turn_id)",
    "CREATE TABLE IF NOT EXISTS profile_signals (id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "person_id TEXT NOT NULL DEFAULT 'owner', kind TEXT NOT NULL, key TEXT NOT NULL, value REAL NOT NULL DEFAULT 1, "
    "session_id TEXT, turn_id INTEGER, device TEXT, day TEXT, ts TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_profile_signals_turn ON profile_signals(turn_id)",
    "CREATE INDEX IF NOT EXISTS idx_profile_signals_ts ON profile_signals(ts)",
    "CREATE TABLE IF NOT EXISTS profile_history (id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL, "
    "version INTEGER NOT NULL, statement TEXT, value_json TEXT, user_state TEXT, confidence REAL, "
    "changed_by TEXT NOT NULL, reason TEXT, ts TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_profile_history_item ON profile_history(item_id)",
    # 'never' is the one column beyond the design's list: it carries "never ask again" (design 2.1 says so in prose)
    "CREATE TABLE IF NOT EXISTS profile_tombstones (person_id TEXT NOT NULL, digest TEXT NOT NULL, slot TEXT, "
    "ts TEXT NOT NULL, never INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (person_id, digest))",
    "CREATE TABLE IF NOT EXISTS profile_persons (person_id TEXT PRIMARY KEY, display_name TEXT, "
    "is_minor INTEGER NOT NULL DEFAULT 0, learning_enabled INTEGER NOT NULL DEFAULT 1, paused_categories TEXT, "
    "consent_at TEXT)",
    "CREATE TABLE IF NOT EXISTS profile_device_person (device_id TEXT PRIMARY KEY, person_id TEXT, "
    "shared INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS turn_profile (session_id TEXT NOT NULL, turn_id INTEGER NOT NULL, "
    "item_id INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_turn_profile_turn ON turn_profile(turn_id)",
    "CREATE INDEX IF NOT EXISTS idx_turn_profile_item ON turn_profile(item_id)",
)
# SA-PM1 M6(d): one live row per (person, scope, category, slot); pending cards may sit beside it. Created separately because
# an upgrade over a database that already holds duplicates must not fail schema creation.
_UNIQUE_LIVE = ("CREATE UNIQUE INDEX IF NOT EXISTS ux_profile_items_live ON profile_items(person_id, scope, category, slot) "
                "WHERE user_state IN ('confirmed','pinned','hidden')")

_ITEM_DEL_BODY = (
    "DELETE FROM profile_evidence WHERE item_id = OLD.id; "
    "DELETE FROM profile_history WHERE item_id = OLD.id; "
    "DELETE FROM turn_profile WHERE item_id = OLD.id; "
    "UPDATE profile_items SET superseded_by = NULL WHERE superseded_by = OLD.id")

_NOW_SQL = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"
# (name, "AFTER ... ON ...", body, dependencies). Created only when their dependencies exist.
_TRIGGERS = (
    ("profile_facts_del", "AFTER DELETE ON facts",
     "DELETE FROM profile_items WHERE fact_id = OLD.id", ("facts",)),
    # ME-04 merge: the archived copy points at the keeper; its item follows (never left on a hidden fact)
    ("profile_facts_merge", "AFTER UPDATE OF merged_into ON facts WHEN NEW.merged_into IS NOT NULL",
     "UPDATE profile_items SET fact_id = NEW.merged_into WHERE fact_id = NEW.id", ("facts", "facts.merged_into")),
    # an edited fact may no longer say what the item says: take the item out of use until the owner re-confirms
    ("profile_facts_edit", "AFTER UPDATE OF content ON facts WHEN NEW.content IS NOT OLD.content",
     f"UPDATE profile_items SET user_state = 'pending', review_at = {_NOW_SQL} "
     "WHERE fact_id = OLD.id AND user_state IN ('confirmed','pinned')", ("facts",)),
    # PM-08 owns the semantic layer: it adds kind 'profile' and its vector-cleanup trigger on profile_items (not here, so
    # this table never depends on sem_vectors existing)
    ("profile_items_del", "AFTER DELETE ON profile_items", _ITEM_DEL_BODY, ()),
    ("profile_turns_del", "AFTER DELETE ON turns",
     f"UPDATE profile_items SET user_state = 'pending', updated_at = {_NOW_SQL} "
     "WHERE source_kind != 'stated' AND user_state = 'confirmed' "
     "AND id IN (SELECT item_id FROM profile_evidence WHERE turn_id = OLD.id AND kind = 'supports') "
     "AND NOT EXISTS (SELECT 1 FROM profile_evidence e WHERE e.item_id = profile_items.id AND e.kind = 'supports' "
     "AND (e.turn_id IS NULL OR e.turn_id != OLD.id)); "
     "DELETE FROM profile_evidence WHERE turn_id = OLD.id; "
     "DELETE FROM profile_signals WHERE turn_id = OLD.id; "
     "DELETE FROM turn_profile WHERE turn_id = OLD.id", ("turns",)),
)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _have(conn: sqlite3.Connection, need: str) -> bool:
    if "." in need:
        table, col = need.split(".", 1)
        return any(r[1] == col for r in conn.execute(f"PRAGMA table_info({table})"))
    return _has_table(conn, need)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Additive, idempotent. Tables first, then each trigger whose dependencies exist (DROP+CREATE so a changed body
    is picked up on upgrade). Changes no existing table and bumps no schema version."""
    for ddl in _DDL:
        conn.execute(ddl)
    try:
        conn.execute(_UNIQUE_LIVE)
    except sqlite3.IntegrityError:
        log.warning("personal: live-slot unique index not created (existing duplicate rows)")
    for name, when, body, needs in _TRIGGERS:
        if not all(_have(conn, n) for n in needs):
            continue
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.execute(f"CREATE TRIGGER {name} {when} BEGIN {body}; END")


# ----------------------------------------------------------------------------------------------------------- helpers
def _now(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _connect() -> sqlite3.Connection:
    from hub import memory
    conn = memory._connect()
    try:                                              # SA-PM1 L5: deleted profile text is overwritten, not left in free pages
        conn.execute("PRAGMA secure_delete=ON")
    except sqlite3.Error:
        pass
    return conn


def vacuum() -> None:
    """Rebuild the database file so forgotten rows leave no pages behind (call after a bulk forget; never in a transaction)."""
    conn = _connect()
    try:
        conn.execute("VACUUM")
    except sqlite3.Error as e:
        log.warning("personal vacuum skipped (%s)", type(e).__name__)
    finally:
        conn.close()


def _person(person_id: Any) -> str:
    if not isinstance(person_id, str) or not _ID.fullmatch(person_id):
        raise ProfileError("invalid person_id")
    return person_id


def _scope(scope: Any) -> str:
    if not isinstance(scope, str) or not _SCOPE.fullmatch(scope):
        raise ProfileError("invalid scope (global | device:<id> | home:<id>)")
    return scope


def _category(category: Any) -> str:
    if category not in CATEGORIES:
        raise ProfileError("unknown category")
    return category


def _slot(category: str, slot: Any) -> str:
    if not isinstance(slot, str) or not 1 <= len(slot) <= MAX_SLOT:
        raise ProfileError("invalid slot")
    for fam in SLOTS[category]:
        if fam.endswith(".*"):
            head = fam[:-1]
            if slot.startswith(head) and _SLOT_NAME.fullmatch(slot[len(head):]):
                return slot
        elif slot == fam:
            return slot
    raise ProfileError("slot is not allowed for this category")


def _clean_text(text: Any, limit: int, what: str) -> str:
    if not isinstance(text, str):
        raise ProfileError(f"{what} must be a string")
    if len(text) > limit * 8:                         # bound the work before any normalisation
        raise ProfileError(f"{what} must be 1-{limit} characters")
    t = unicodedata.normalize("NFC", text)
    if any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Cn") and c not in "\t\n\r" for c in t):
        raise ProfileError(f"{what} contains control or invisible characters")
    t = " ".join(t.split())
    if not 1 <= len(t) <= limit:
        raise ProfileError(f"{what} must be 1-{limit} characters")
    return t


def _value_json(category: str, value: Any) -> str | None:
    if value is None:
        return None
    if category not in KNOB_CATEGORIES:
        raise ProfileError("only style and voice items carry a value")
    if not isinstance(value, dict) or not 1 <= len(value) <= 4:
        raise ProfileError("value must be an object with 1-4 keys")
    for k, v in value.items():
        if not isinstance(k, str) or not re.fullmatch(r"[a-z_]{1,24}", k):
            raise ProfileError("invalid value key")
        if isinstance(v, bool) or not isinstance(v, (str, int, float)):
            raise ProfileError("invalid value type")
        if isinstance(v, float) and not math.isfinite(v):
            raise ProfileError("invalid value number")
        if isinstance(v, str) and not re.fullmatch(r"[A-Za-z0-9_.\-]{1,24}", v):
            raise ProfileError("invalid value string")
    out = json.dumps(value, sort_keys=True, separators=(",", ":"))
    if len(out) > MAX_VALUE_JSON:
        raise ProfileError("value too large")
    return out


def _sensitivity(value: Any) -> str | None:
    if value is None or value == "" or value == ():
        return None
    parts = value.split(",") if isinstance(value, str) else list(value)
    if not all(isinstance(p, str) for p in parts):
        raise ProfileError("invalid sensitivity")
    parts = sorted({p.strip() for p in parts if p.strip()})
    if set(parts) & REFUSED_SENSITIVITY:
        raise ProfileError("this kind of information is never stored in the profile")
    if not set(parts) <= SENSITIVITY_CLASSES:
        raise ProfileError("unknown sensitivity class")
    return ",".join(parts) or None


def _confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ProfileError("confidence must be a number between 0 and 1")
    return float(value)


def _screen(statement: str, sensitivity: str | None, *, by: str) -> None:
    """SA-PM1 M4 / H1: the store itself refuses credentials, id and card numbers, contact details, addresses (unless the
    caller labelled and gated them as ``precise_location``), and, for IRIS-written text, anything that reads as a control
    instruction. Policy is pure and imports no store, so this is not circular."""
    if policy.refusal_reason(statement):
        raise ProfileError("this kind of information is never stored in the profile")
    classes = policy.classify_sensitivity(statement)
    if classes & policy.NEVER_CLASSES:
        raise ProfileError("this kind of information is never stored in the profile")
    if policy.has_contact_data(statement):
        raise ProfileError("contact details are never stored in the profile")
    if "precise_location" in classes and "precise_location" not in (sensitivity or ""):
        raise ProfileError("addresses are never stored in the profile")
    if by == "iris" and policy.looks_like_control(statement):
        raise ProfileError("a statement that reads as a control instruction is never stored")


def _iso_or_none(value: Any, what: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 40:
        raise ProfileError(f"{what} must be an ISO timestamp")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as e:
        raise ProfileError(f"{what} must be an ISO timestamp") from e
    return value


def _pos_int(v: Any, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise ProfileError(f"invalid {what}")
    return v


def _limit(limit: Any) -> int:
    return min(_pos_int(limit, "limit"), MAX_LIST)


def _state(state: Any) -> str:
    if state not in USER_STATES:
        raise ProfileError("unknown state")
    return state


def _by(by: Any) -> str:
    if by not in ("user", "iris"):
        raise ProfileError("changed_by must be 'user' or 'iris'")
    return by


def _log(event: str, item_id: Any, category: str | None, slot: str | None, by: str | None) -> None:
    fam = slot.split(".", 1)[0] + (".*" if slot and "." in slot else "") if slot else None
    log.info("personal.%s id=%s category=%s slot=%s by=%s", event, item_id, category, fam, by)


# --------------------------------------------------------------------------------------------------------- tombstones
def _salt(conn: sqlite3.Connection) -> bytes:
    """Per-database random salt in ``settings`` (configuration: never exported, never wiped, never in the schema)."""
    conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('personal_tombstone_salt', ?)",
                 (json.dumps(secrets.token_hex(32)),))
    row = conn.execute("SELECT value FROM settings WHERE key='personal_tombstone_salt'").fetchone()
    return str(json.loads(row[0])).encode("ascii")


_OBJ_FRAME = re.compile(r"^(?:likes|like|loves|love|enjoys|enjoy|prefers|prefer|interested in|into|"
                        r"favou?rite \w+)\s+")


def _digests(conn: sqlite3.Connection, statement: str) -> list[str]:
    """SA-PM1 M1: HMACs of the statement's skeleton (diacritics, look-alikes, case, punctuation, whitespace folded) and of its
    object phrase with a leading 'Likes / Prefers / Interested in' frame removed. Independent of the slot and category, so
    moving a forgotten statement to another slot does not make it new. A paraphrase ('Loves' after 'Likes' is covered;
    'Adores', synonyms) remains a documented residual."""
    full = policy.normalize_statement(statement)
    obj = _OBJ_FRAME.sub("", full, count=1)
    salt = _salt(conn)
    out = [hmac.new(salt, full.encode("utf-8"), hashlib.sha256).hexdigest()]
    if obj:
        out.append(hmac.new(salt, ("obj:" + obj).encode("utf-8"), hashlib.sha256).hexdigest())
    return out


def digest(conn: sqlite3.Connection, slot: str, statement: str) -> str:  # noqa: ARG001 - slot kept for API compatibility
    """The primary tombstone digest of ``statement`` (slot-independent since SA-PM1 M1)."""
    return _digests(conn, statement)[0]


def _tombstone(conn: sqlite3.Connection, person_id: str, slot: str, statement: str, never: bool, now: str) -> None:
    for dg in _digests(conn, statement):
        conn.execute(
            "INSERT INTO profile_tombstones(person_id, digest, slot, ts, never) VALUES (?,?,?,?,?) "
            "ON CONFLICT(person_id, digest) DO UPDATE SET ts = excluded.ts, never = MAX(never, excluded.never)",
            (person_id, dg, slot, now, 1 if never else 0))


def _tombstone_rows(conn: sqlite3.Connection, person_id: str, statement: str) -> list[sqlite3.Row]:
    dgs = _digests(conn, statement)
    return conn.execute(f"SELECT ts, never FROM profile_tombstones WHERE person_id=? AND digest IN ({','.join('?' * len(dgs))})",
                        (person_id, *dgs)).fetchall()


def _lift_tombstone(conn: sqlite3.Connection, person_id: str, statement: str) -> None:
    dgs = _digests(conn, statement)
    conn.execute(f"DELETE FROM profile_tombstones WHERE person_id=? AND digest IN ({','.join('?' * len(dgs))})",
                 (person_id, *dgs))


def tombstone_blocked(conn: sqlite3.Connection, person_id: str, statement: str, *, fresh_evidence: bool,
                      now: datetime) -> bool:
    """True when the owner rejected / forgot this statement (any digest) and the cool-off / 'never' still applies."""
    rows = _tombstone_rows(conn, person_id, statement)
    for row in rows:
        if row["never"] or not fresh_evidence:
            return True
        try:
            age = now - datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
        except ValueError:
            return True
        if age < timedelta(days=TOMBSTONE_RETRY_DAYS):
            return True
    return False


def _check_tombstone(conn: sqlite3.Connection, person_id: str, slot: str, statement: str, fresh_evidence: bool,  # noqa: ARG001
                     now: datetime) -> None:
    for row in _tombstone_rows(conn, person_id, statement):
        if row["never"]:
            raise Tombstoned("the owner asked not to be asked about this again")
        try:
            age = now - datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
        except ValueError:
            raise Tombstoned("tombstoned") from None
        if age < timedelta(days=TOMBSTONE_RETRY_DAYS) or not fresh_evidence:
            raise Tombstoned("the owner rejected or forgot this; it needs new evidence after 30 days")


def has_tombstone(person_id: str, slot: str, statement: str) -> bool:  # noqa: ARG001
    conn = _connect()
    try:
        return bool(_tombstone_rows(conn, _person(person_id), statement))
    finally:
        conn.close()


# ------------------------------------------------------------------------------------------------------------- history
def _snapshot(conn: sqlite3.Connection, item: sqlite3.Row, by: str, reason: str, now: str) -> None:
    conn.execute(
        "INSERT INTO profile_history(item_id, version, statement, value_json, user_state, confidence, changed_by, "
        "reason, ts) VALUES (?,?,?,?,?,?,?,?,?)",
        (item["id"], item["version"], item["statement"], item["value_json"], item["user_state"],
         item["confidence"], by, reason[:40], now))


# ---------------------------------------------------------------------------------------------------------- item CRUD
def create_item(*, category: str, slot: str, statement: str, source_kind: str, person_id: str = "owner",
                scope: str = "global", value: dict | None = None, user_state: str | None = None,
                confidence: float | None = None, sensitivity: Iterable[str] | str | None = None,
                fact_id: int | None = None, expires_at: str | None = None, review_at: str | None = None,
                turn_id: int | None = None, by: str = "iris", now: datetime | None = None,
                max_new_today: int | None = None, turn_cap: int | None = None) -> dict:
    """Create an item. ``by='user'`` is the owner's own act (UI/CLI) and may override a tombstone; IRIS-initiated
    creation (``by='iris'``) cannot re-create a tombstoned statement without fresh evidence (``turn_id``) after 30 days
    (never when the owner chose "never ask again"). Inferred items from IRIS always start pending. Raises
    :class:`ProfileError` (messages carry no profile text). ``max_new_today`` / ``turn_cap`` are checked in the same
    ``BEGIN IMMEDIATE`` transaction as the insert (:class:`CapReached`)."""
    by = _by(by)
    person_id, scope, category = _person(person_id), _scope(scope), _category(category)
    slot = _slot(category, slot)
    statement = _clean_text(statement, MAX_STATEMENT, "statement")
    if source_kind not in SOURCE_KINDS:
        raise ProfileError("unknown source_kind")
    if user_state is None:
        user_state = "confirmed" if source_kind == "stated" else "pending"
    if user_state not in ("confirmed", "pending"):
        raise ProfileError("an item starts confirmed or pending")
    if by == "iris" and source_kind != "stated" and user_state != "pending":
        raise ProfileError("an inferred item starts pending")
    if confidence is None:
        confidence = 0.9 if source_kind == "stated" and user_state == "confirmed" else 0.5
    confidence = _confidence(confidence)
    vj, sens = _value_json(category, value), _sensitivity(sensitivity)
    if category == "protected" and not sens:
        sens = slot                                   # the protected slots are themselves sensitivity class names
    _screen(statement, sens, by=by)
    _iso_or_none(expires_at, "expires_at")
    _iso_or_none(review_at, "review_at")
    if fact_id is not None:
        _pos_int(fact_id, "fact_id")
    if turn_id is not None:
        _pos_int(turn_id, "turn_id")
    ts = _now(now)
    conn = _connect()
    try:
        with conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")           # check-then-insert must be atomic (concurrent turns)
            n = conn.execute("SELECT COUNT(*) FROM profile_items WHERE person_id=?", (person_id,)).fetchone()[0]
            if n >= MAX_ITEMS_PER_PERSON:
                raise CapReached("profile is full")
            if max_new_today is not None and by == "iris":
                start = ts[:10] + "T00:00:00Z"
                made = conn.execute("SELECT COUNT(*) FROM profile_items WHERE person_id=? AND created_at >= ?",
                                    (person_id, start)).fetchone()[0]
                made += conn.execute("SELECT COUNT(*) FROM profile_tombstones WHERE person_id=? AND ts >= ?",
                                     (person_id, start)).fetchone()[0]
                if made >= max_new_today:
                    raise CapReached("daily cap reached")
            if turn_cap is not None and turn_id is not None and by == "iris":
                if conn.execute("SELECT COUNT(DISTINCT item_id) FROM profile_evidence WHERE turn_id=?",
                                (turn_id,)).fetchone()[0] >= turn_cap:
                    raise CapReached("turn cap reached")
            if by == "user":
                _lift_tombstone(conn, person_id, statement)
            else:
                _check_tombstone(conn, person_id, slot, statement, turn_id is not None,
                                 now or datetime.now(timezone.utc))
            try:
                cur = conn.execute(
                    "INSERT INTO profile_items(person_id, scope, category, slot, statement, value_json, source_kind, "
                    "user_state, confidence, sensitivity, fact_id, first_seen, last_seen, expires_at, review_at, "
                    "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (person_id, scope, category, slot, statement, vj, source_kind, user_state, confidence, sens,
                     fact_id, ts, ts, expires_at, review_at, ts, ts))
            except sqlite3.IntegrityError as e:
                raise ProfileError("this slot already holds a live item") from e
            item_id = cur.lastrowid
            if turn_id is not None:
                _add_evidence(conn, item_id, "supports", turn_id, None, ts, count=False)
            row = conn.execute("SELECT * FROM profile_items WHERE id=?", (item_id,)).fetchone()
            _snapshot(conn, row, by, "create", ts)
        _log("create", item_id, category, slot, by)
        return dict(row)
    finally:
        conn.close()


def get_item(item_id: int, *, person_id: str = "owner") -> dict | None:
    """The item, or None when it does not exist OR belongs to another person (SA-PM1 M2: ids are scoped, never global)."""
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM profile_items WHERE id=? AND person_id=?",
                           (_pos_int(item_id, "id"), _person(person_id))).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def _load(conn: sqlite3.Connection, item_id: int, person_id: str = "owner") -> sqlite3.Row:
    row = conn.execute("SELECT * FROM profile_items WHERE id=? AND person_id=?",
                       (_pos_int(item_id, "id"), _person(person_id))).fetchone()
    if row is None:
        raise NotFound("no such item")                  # another person's item is indistinguishable from a missing one
    return row


def list_items(person_id: str = "owner", *, category: str | None = None, state: str | None = None,
               scope: str | None = None, limit: int = DEFAULT_LIST, offset: int = 0) -> list[dict]:
    """Newest first. ``limit`` is clamped to 200."""
    where, args = ["person_id = ?"], [_person(person_id)]
    if category is not None:
        where.append("category = ?"), args.append(_category(category))
    if state is not None:
        where.append("user_state = ?"), args.append(_state(state))
    if scope is not None:
        where.append("scope = ?"), args.append(_scope(scope))
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ProfileError("offset must be a non-negative integer")
    conn = _connect()
    try:
        rows = conn.execute(f"SELECT * FROM profile_items WHERE {' AND '.join(where)} "
                            "ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
                            (*args, _limit(limit), offset)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def search_items(category: str, text: str | None = None, *, person_id: str = "owner", state: str | None = None,
                 limit: int = DEFAULT_LIST) -> list[dict]:
    """Items of one category, optionally whose statement contains ``text`` (literal, LIKE-escaped, <= 80 chars)."""
    where, args = ["person_id = ?", "category = ?"], [_person(person_id), _category(category)]
    if state is not None:
        where.append("user_state = ?"), args.append(_state(state))
    if text:
        t = _clean_text(text, 80, "text").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("statement LIKE ? ESCAPE '\\'"), args.append(f"%{t}%")
    conn = _connect()
    try:
        rows = conn.execute(f"SELECT * FROM profile_items WHERE {' AND '.join(where)} "
                            "ORDER BY updated_at DESC, id DESC LIMIT ?", (*args, _limit(limit))).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def update_item(item_id: int, *, statement: str | None = None, value: dict | None = None, by: str = "user",
                reason: str = "edit", now: datetime | None = None, person_id: str = "owner") -> dict:
    """Change an item's statement and/or value: the old version goes to history and ``version`` increments. An edit by
    the owner on a pending item confirms it (their own words). IRIS cannot touch a pinned/rejected/hidden item, and
    cannot rewrite an item into a tombstoned statement."""
    by = _by(by)
    ts = _now(now)
    conn = _connect()
    try:
        with conn:
            row = _load(conn, item_id, person_id)
            if by == "iris" and row["user_state"] in ("pinned", "rejected", "hidden"):
                raise ProfileError("only the owner can change this item")
            new_stmt = row["statement"] if statement is None else _clean_text(statement, MAX_STATEMENT, "statement")
            if statement is not None and new_stmt != row["statement"]:
                _screen(new_stmt, row["sensitivity"], by=by)
            new_val = row["value_json"] if value is None else _value_json(row["category"], value)
            if new_stmt == row["statement"] and new_val == row["value_json"]:
                return dict(row)
            if by == "iris":
                _check_tombstone(conn, row["person_id"], row["slot"], new_stmt, False,
                                 now or datetime.now(timezone.utc))
            _snapshot(conn, row, by, reason, ts)
            state = "confirmed" if by == "user" and row["user_state"] == "pending" else row["user_state"]
            conn.execute("UPDATE profile_items SET statement=?, value_json=?, user_state=?, version=version+1, "
                         "updated_at=?, last_seen=? WHERE id=?", (new_stmt, new_val, state, ts, ts, row["id"]))
            out = dict(conn.execute("SELECT * FROM profile_items WHERE id=?", (row["id"],)).fetchone())
        _log("update", out["id"], out["category"], out["slot"], by)
        return out
    finally:
        conn.close()


def _set_state(item_id: int, state: str, *, by: str, reason: str, confidence: float | None = None,
               allowed_from: tuple[str, ...] | None = None, tomb: str | None = None,
               now: datetime | None = None, person_id: str = "owner") -> dict:
    by = _by(by)
    if by == "iris" and state != "pending":
        raise ProfileError("only the owner can set this state")
    ts = _now(now)
    conn = _connect()
    try:
        with conn:
            row = _load(conn, item_id, person_id)
            if allowed_from is not None and row["user_state"] not in allowed_from:
                raise ProfileError(f"cannot go from {row['user_state']} to {state}")
            if row["user_state"] == state and confidence is None and not tomb:
                return dict(row)
            _snapshot(conn, row, by, reason, ts)
            conn.execute("UPDATE profile_items SET user_state=?, confidence=COALESCE(?, confidence), "
                         "version=version+1, updated_at=? WHERE id=?", (state, confidence, ts, row["id"]))
            if tomb:
                _tombstone(conn, row["person_id"], row["slot"], row["statement"], tomb == "never", ts)
            elif state in ("confirmed", "pinned") and by == "user":   # the owner now says yes: lift any earlier no
                _lift_tombstone(conn, row["person_id"], row["statement"])
            out = dict(conn.execute("SELECT * FROM profile_items WHERE id=?", (row["id"],)).fetchone())
        _log(reason, out["id"], out["category"], out["slot"], by)
        return out
    finally:
        conn.close()


def confirm(item_id: int, *, now: datetime | None = None, person_id: str = "owner") -> dict:
    """Owner confirms: usable, confidence 1.0."""
    return _set_state(item_id, "confirmed", by="user", reason="confirm", confidence=1.0, now=now, person_id=person_id)


def reject(item_id: int, *, never: bool = False, now: datetime | None = None, person_id: str = "owner") -> dict:
    """Owner rejects: not used, tombstoned (``never`` = never ask again). The row stays 30 days (Rejected filter)."""
    return _set_state(item_id, "rejected", by="user", reason="reject", tomb="never" if never else "reject", now=now,
                      person_id=person_id)


def pin(item_id: int, *, now: datetime | None = None, person_id: str = "owner") -> dict:
    return _set_state(item_id, "pinned", by="user", reason="pin", confidence=1.0,
                      allowed_from=("confirmed", "pending", "hidden", "pinned"), now=now, person_id=person_id)


def unpin(item_id: int, *, now: datetime | None = None, person_id: str = "owner") -> dict:
    return _set_state(item_id, "confirmed", by="user", reason="unpin", allowed_from=("pinned",), now=now,
                      person_id=person_id)


def hide(item_id: int, *, now: datetime | None = None, person_id: str = "owner") -> dict:
    """"Know it, don't use it": kept so IRIS does not re-ask, never injected."""
    return _set_state(item_id, "hidden", by="user", reason="hide",
                      allowed_from=("confirmed", "pending", "pinned", "hidden"), now=now,
                      person_id=person_id)


def unhide(item_id: int, *, now: datetime | None = None, person_id: str = "owner") -> dict:
    return _set_state(item_id, "confirmed", by="user", reason="unhide", allowed_from=("hidden",), now=now,
                      person_id=person_id)


def demote_to_pending(item_id: int, *, reason: str = "reconfirm", now: datetime | None = None,
                      person_id: str = "owner") -> dict:
    """IRIS asks the owner again (contradiction, lost evidence). Never touches a stated, pinned, rejected or hidden item."""
    row = get_item(item_id, person_id=person_id)
    if row is None:
        raise NotFound("no such item")
    if row["user_state"] != "confirmed" or row["source_kind"] == "stated":
        raise ProfileError("only a confirmed, inferred item can be sent back for review")
    return _set_state(item_id, "pending", by="iris", reason=reason[:20], now=now, person_id=person_id)


def _owned_fact(conn: sqlite3.Connection, fact_id: int | None) -> bool:
    """SA-PM1 M8: a linked fact is the profile's own (deletable with the item) only when it carries no tag or exactly the ``profile``
    tag the learner writes. An independent fact the owner made with the same words keeps its own tags and survives (the
    learner also never links an item to a fact that already existed)."""
    if not fact_id:
        return False
    row = conn.execute("SELECT tags FROM facts WHERE id=?", (fact_id,)).fetchone()
    if row is None:
        return False
    try:
        return json.loads(row["tags"] or "[]") in ([], ["profile"])
    except (TypeError, ValueError):
        return False


def forget(item_id: int, *, never: bool = False, delete_fact: bool = True, now: datetime | None = None,
           person_id: str = "owner") -> bool:
    """Owner forgets one item: tombstone (digests only), then the row and everything hanging off it (triggers), then the
    linked fact when it is the profile's own (so recall, vectors and rolling summaries lose it too). Returns False when it
    did not exist (or belongs to another person)."""
    ts = _now(now)
    conn = _connect()
    fact_gone = None
    try:
        with conn:
            row = conn.execute("SELECT * FROM profile_items WHERE id=? AND person_id=?",
                               (_pos_int(item_id, "id"), _person(person_id))).fetchone()
            if row is None:
                return False
            if delete_fact and _owned_fact(conn, row["fact_id"]):
                fact_gone = row["fact_id"]
            _tombstone(conn, row["person_id"], row["slot"], row["statement"], never, ts)
            conn.execute("DELETE FROM profile_items WHERE id=?", (row["id"],))
        _log("forget", row["id"], row["category"], row["slot"], "user")
    finally:
        conn.close()
    if fact_gone:
        from hub import memory
        memory.delete_fact(fact_gone)
    return True


def forget_all(person_id: str = "owner", *, category: str | None = None, now: datetime | None = None) -> int:
    """Forget every item of a person (optionally one category). Returns how many."""
    n = 0
    while True:
        ids = [r["id"] for r in list_items(person_id, category=category, limit=MAX_LIST)]
        gone = sum(1 for i in ids if forget(i, now=now, person_id=person_id))
        n += gone
        if not gone:
            if n:
                vacuum()
            return n


def turn_item_count(turn_id: int) -> int:
    """How many distinct items already name this turn as supporting evidence (the per-turn cap is shared by every ingest call)."""
    conn = _connect()
    try:
        return conn.execute("SELECT COUNT(DISTINCT item_id) FROM profile_evidence WHERE turn_id=? AND kind='supports'",
                            (_pos_int(turn_id, "turn_id"),)).fetchone()[0]
    finally:
        conn.close()


def forget_derived(conn: sqlite3.Connection, turn_ids: Iterable[int], *, since: str | None = None) -> dict:
    """SA-PM1 H3: profile rows derived from turns that are about to be deleted (``forget_last`` window,
    ``delete_conversation``). Call inside the caller's transaction BEFORE the turns go. Deletes an item (and, by trigger,
    its evidence, history and links) when it was created inside the window, or when its only supporting turns are among
    the deleted ones, or when IRIS (not the owner) last changed it inside the window from one of them; pending cards,
    style knobs and observed items are items too, so all are covered. Signals made inside the window or on a deleted turn go
    as well. Owner decisions on older items (a pin, a confirm) are kept; only the dead evidence is dropped (trigger).
    Returns counts."""
    out = {"profile_items": 0, "profile_signals": 0}
    if not (_has_table(conn, "profile_items") and _has_table(conn, "profile_evidence")):
        return out
    try:
        conn.execute("PRAGMA secure_delete=ON")
    except sqlite3.Error:
        pass
    ids = [int(t) for t in turn_ids]
    dead: set[int] = set()
    gone = set(ids)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        q = ",".join("?" * len(chunk))
        for r in conn.execute(f"SELECT DISTINCT item_id FROM profile_evidence WHERE turn_id IN ({q})", chunk):
            item = conn.execute("SELECT id, updated_at FROM profile_items WHERE id=?", (r["item_id"],)).fetchone()
            if item is None:
                continue
            left = [e["turn_id"] for e in conn.execute(
                "SELECT turn_id FROM profile_evidence WHERE item_id=? AND kind='supports'", (item["id"],))
                if e["turn_id"] is None or e["turn_id"] not in gone]
            iris_touched = since is not None and str(item["updated_at"]) >= since and conn.execute(
                "SELECT 1 FROM profile_history WHERE item_id=? AND ts >= ? AND changed_by='user' LIMIT 1",
                (item["id"], since)).fetchone() is None
            if not left or iris_touched:
                dead.add(item["id"])
    if since is not None:
        for r in conn.execute("SELECT id FROM profile_items WHERE created_at >= ?", (since,)):
            dead.add(r["id"])
    dead_l = sorted(dead)
    for i in range(0, len(dead_l), 500):
        chunk = dead_l[i:i + 500]
        out["profile_items"] += conn.execute(
            f"DELETE FROM profile_items WHERE id IN ({','.join('?' * len(chunk))})", chunk).rowcount
    if _has_table(conn, "profile_signals"):
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            out["profile_signals"] += conn.execute(
                f"DELETE FROM profile_signals WHERE turn_id IN ({','.join('?' * len(chunk))})", chunk).rowcount
        if since is not None:
            conn.execute("DELETE FROM profile_evidence WHERE signal_id IN (SELECT id FROM profile_signals WHERE ts >= ?)",
                         (since,))
            out["profile_signals"] += conn.execute("DELETE FROM profile_signals WHERE ts >= ?", (since,)).rowcount
    return out


def history(item_id: int, *, limit: int = DEFAULT_LIST, person_id: str = "owner") -> list[dict]:
    """Versions of an item, newest first (statement text included: owner surfaces only). Another person's item: empty."""
    conn = _connect()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT h.* FROM profile_history h JOIN profile_items i ON i.id=h.item_id "
            "WHERE h.item_id=? AND i.person_id=? ORDER BY h.id DESC LIMIT ?",
            (_pos_int(item_id, "id"), _person(person_id), _limit(limit)))]
    finally:
        conn.close()


# ------------------------------------------------------------------------------------------------------------ evidence
def _add_evidence(conn: sqlite3.Connection, item_id: int, kind: str, turn_id: int | None, signal_id: int | None,
                  ts: str, *, count: bool = True) -> None:
    if kind not in EVIDENCE_KINDS:
        raise ProfileError("unknown evidence kind")
    if turn_id is None and signal_id is None:
        raise ProfileError("evidence needs a turn id or a signal id")
    if turn_id is not None:
        _pos_int(turn_id, "turn_id")
    if signal_id is not None:
        _pos_int(signal_id, "signal_id")
    # never evidence that points at a turn / signal that does not exist (a deleted turn would not cascade into it)
    if turn_id is not None:
        trow = conn.execute("SELECT role FROM turns WHERE id=?", (turn_id,)).fetchone()
        if trow is None:
            raise ProfileError("evidence turn does not exist")
        if trow["role"] != "user":                 # SA-PM1 L1/M7: only the owner's own turn is evidence
            raise ProfileError("evidence must be a user turn")
    if signal_id is not None and conn.execute("SELECT 1 FROM profile_signals WHERE id=?",
                                              (signal_id,)).fetchone() is None:
        raise ProfileError("evidence signal does not exist")
    conn.execute("INSERT INTO profile_evidence(item_id, kind, turn_id, signal_id, ts) VALUES (?,?,?,?,?)",
                 (item_id, kind, turn_id, signal_id, ts))
    conn.execute("DELETE FROM profile_evidence WHERE rowid IN (SELECT rowid FROM profile_evidence WHERE item_id=? "
                 "ORDER BY rowid DESC LIMIT -1 OFFSET ?)", (item_id, MAX_EVIDENCE_PER_ITEM))
    if count:
        col = "reinforced" if kind == "supports" else "contradicted"
        conn.execute(f"UPDATE profile_items SET {col} = {col} + 1, last_seen = ?, updated_at = ? WHERE id = ?",
                     (ts, ts, item_id))


def add_evidence(item_id: int, kind: str, *, turn_id: int | None = None, signal_id: int | None = None,
                 now: datetime | None = None, person_id: str = "owner") -> None:
    """Record that a user turn / signal supports or contradicts an item (ids only) and bump its counters."""
    conn = _connect()
    try:
        with conn:
            _load(conn, item_id, person_id)
            _add_evidence(conn, item_id, kind, turn_id, signal_id, _now(now))
    finally:
        conn.close()


def evidence(item_id: int, *, limit: int = DEFAULT_LIST, person_id: str = "owner") -> list[dict]:
    conn = _connect()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT e.kind, e.turn_id, e.signal_id, e.ts FROM profile_evidence e JOIN profile_items i ON i.id=e.item_id "
            "WHERE e.item_id=? AND i.person_id=? ORDER BY e.rowid DESC LIMIT ?",
            (_pos_int(item_id, "id"), _person(person_id), _limit(limit)))]
    finally:
        conn.close()


# ------------------------------------------------------------------------------------------------------------ signals
def add_signal(kind: str, key: str, *, person_id: str = "owner", value: float = 1.0, session_id: str | None = None,
               turn_id: int | None = None, device: str | None = None, now: datetime | None = None) -> int:
    """Record one behavioural signal: closed-shape ids/counts only, never text. Returns its id."""
    if not isinstance(kind, str) or not _KIND.fullmatch(kind):
        raise ProfileError("invalid signal kind")
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise ProfileError("invalid signal key")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or abs(value) > 1e6:
        raise ProfileError("invalid signal value")
    for what, v in (("session_id", session_id), ("device", device)):
        if v is not None and (not isinstance(v, str) or not _SHORT.fullmatch(v)):
            raise ProfileError(f"invalid {what}")
    if turn_id is not None:
        _pos_int(turn_id, "turn_id")
    when = now or datetime.now(timezone.utc)
    conn = _connect()
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO profile_signals(person_id, kind, key, value, session_id, turn_id, device, day, ts) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (_person(person_id), kind, key, float(value), session_id, turn_id, device,
                 when.astimezone().strftime("%Y-%m-%d"), _now(when)))
            sid = cur.lastrowid
            if sid % 50 == 0:                      # opportunistic retention: no scheduler needed, no cost when unused
                _prune_signals(conn, SIGNAL_RETENTION_DAYS, when)
        return sid
    finally:
        conn.close()


def list_signals(person_id: str = "owner", *, kind: str | None = None, limit: int = DEFAULT_LIST) -> list[dict]:
    where, args = ["person_id = ?"], [_person(person_id)]
    if kind is not None:
        if not isinstance(kind, str) or not _KIND.fullmatch(kind):
            raise ProfileError("invalid signal kind")
        where.append("kind = ?"), args.append(kind)
    conn = _connect()
    try:
        return [dict(r) for r in conn.execute(
            f"SELECT * FROM profile_signals WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?",
            (*args, _limit(limit)))]
    finally:
        conn.close()


def _prune_signals(conn: sqlite3.Connection, days: int, now: datetime) -> int:
    cutoff = _now(now - timedelta(days=days))
    conn.execute("DELETE FROM profile_evidence WHERE signal_id IN (SELECT id FROM profile_signals WHERE ts < ?)",
                 (cutoff,))
    return conn.execute("DELETE FROM profile_signals WHERE ts < ?", (cutoff,)).rowcount


def prune(*, signal_days: int = SIGNAL_RETENTION_DAYS, now: datetime | None = None) -> dict:
    """Retention: signals older than ``signal_days`` (7-365, default 90) and rejected items older than 30 days.
    Returns counts only."""
    if (isinstance(signal_days, bool) or not isinstance(signal_days, int)
            or not MIN_RETENTION_DAYS <= signal_days <= MAX_RETENTION_DAYS):
        raise ProfileError(f"signal_days must be {MIN_RETENTION_DAYS}-{MAX_RETENTION_DAYS}")
    when = now or datetime.now(timezone.utc)
    conn = _connect()
    try:
        with conn:
            sig = _prune_signals(conn, signal_days, when)
            rej = conn.execute("DELETE FROM profile_items WHERE user_state='rejected' AND updated_at < ?",
                               (_now(when - timedelta(days=REJECTED_RETENTION_DAYS)),)).rowcount
        return {"signals": sig, "rejected_items": rej}
    finally:
        conn.close()


def counts() -> dict:
    """Row counts per table (no content)."""
    conn = _connect()
    try:
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}
    finally:
        conn.close()
