"""SQLite schema (with migrations) and row helpers for the OAuth layer.

Only SHA-256 hashes of device codes and refresh tokens are stored, never the secrets.
Connections come from the hub memory layer so the OAuth tables live in the same DB file.
"""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from hub import memory

# Ordered migrations; index + 1 is the schema version recorded in oauth_meta.
MIGRATIONS: list[list[str]] = [
    [
        """CREATE TABLE IF NOT EXISTS oauth_users (
            id TEXT PRIMARY KEY, name TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('owner','member')), created REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS oauth_grants (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES oauth_users(id),
            name TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('client','agent')),
            scope TEXT NOT NULL, created REAL NOT NULL, last_seen REAL,
            revoked_at REAL, revoked_reason TEXT, created_ip TEXT)""",
        """CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT, grant_id TEXT NOT NULL REFERENCES oauth_grants(id),
            token_hash TEXT NOT NULL UNIQUE, created REAL NOT NULL, expires_at REAL NOT NULL,
            used_at REAL)""",
        """CREATE TABLE IF NOT EXISTS oauth_device_codes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, device_code_hash TEXT NOT NULL UNIQUE,
            user_code TEXT NOT NULL, client_id TEXT NOT NULL, kind TEXT NOT NULL, scope TEXT NOT NULL,
            device_name TEXT NOT NULL, ip TEXT, created REAL NOT NULL, expires_at REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending','approved','denied','consumed')),
            user_id TEXT, interval INTEGER NOT NULL DEFAULT 5, last_poll REAL, grant_id TEXT)""",
        """CREATE INDEX IF NOT EXISTS oauth_dc_user_code ON oauth_device_codes(user_code)""",
        """CREATE INDEX IF NOT EXISTS oauth_rt_grant ON oauth_refresh_tokens(grant_id)""",
    ],
    # v2: an agent grant is bound to the first device id it registers (see bind_grant_device)
    ["ALTER TABLE oauth_grants ADD COLUMN device_id TEXT"],
    # v3 (AP-01): installed web app (phone/tablet) grants. SQLite cannot widen a CHECK in place, so the grants table
    # is rebuilt (rows copied verbatim) to allow kind='web' and to gain platform + the device's PUBLIC key
    # (jwk + thumbprint; never a private key). Plus the one-time pair tickets (only sha256(code) is stored).
    [
        "DROP TABLE IF EXISTS oauth_grants_v3",  # a crashed earlier attempt must not wedge the retry
        """CREATE TABLE oauth_grants_v3 (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES oauth_users(id),
            name TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('client','agent','web')),
            scope TEXT NOT NULL, created REAL NOT NULL, last_seen REAL,
            revoked_at REAL, revoked_reason TEXT, created_ip TEXT, device_id TEXT,
            platform TEXT, device_jwk TEXT, device_thumb TEXT)""",
        """INSERT INTO oauth_grants_v3(id, user_id, name, kind, scope, created, last_seen, revoked_at,
            revoked_reason, created_ip, device_id)
           SELECT id, user_id, name, kind, scope, created, last_seen, revoked_at, revoked_reason, created_ip,
                  device_id FROM oauth_grants""",
        "DROP TABLE oauth_grants",
        "ALTER TABLE oauth_grants_v3 RENAME TO oauth_grants",
        """CREATE TABLE IF NOT EXISTS oauth_pair_tickets (
            id TEXT PRIMARY KEY, code_hash TEXT NOT NULL UNIQUE, session_id TEXT, created_by TEXT,
            created_ip TEXT, created REAL NOT NULL, expires_at REAL NOT NULL, dialog_seen REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','consumed','cancelled')),
            grant_id TEXT)""",
    ],
    # v4: a pair ticket may be bound to ONE client kind at mint ('iris-edge'); NULL = laptop / agent / phone only
    ["ALTER TABLE oauth_pair_tickets ADD COLUMN client TEXT"],
    # v5 (R4-03a): one machine's app, device agent and voice pipeline are paired by ONE code. They share a device_group
    # so Settings > Devices shows one row and one Remove revokes all of them; `component` labels each grant.
    ["ALTER TABLE oauth_grants ADD COLUMN device_group TEXT", "ALTER TABLE oauth_grants ADD COLUMN component TEXT"],
]

_ready: set[str] = set()
_now = time.time  # injectable for tests


def now() -> float:
    return _now()


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_id() -> str:
    return uuid.uuid4().hex


def _apply_migrations(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS oauth_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    row = conn.execute("SELECT value FROM oauth_meta WHERE key='schema_version'").fetchone()
    version = int(row[0]) if row else 0
    for i, statements in enumerate(MIGRATIONS[version:], start=version + 1):
        for stmt in statements:
            conn.execute(stmt)
        conn.execute("INSERT OR REPLACE INTO oauth_meta(key, value) VALUES ('schema_version', ?)", (str(i),))
    conn.commit()


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    """A connection with the schema guaranteed present; always closed.

    Commits on exit even when an OAuthError propagates: the flow deliberately records state
    (poll time, slow_down interval, revocation) before refusing a request.
    """
    path = str(memory._db_path())
    conn = memory._connect()
    try:
        if path not in _ready or not Path(path).exists():
            _apply_migrations(conn)
            _ready.add(path)
        yield conn
    finally:
        try:
            conn.commit()
        except sqlite3.Error:
            pass
        conn.close()


def reset_cache() -> None:
    _ready.clear()
    _last_touch.clear()


# --- users -------------------------------------------------------------------

def ensure_owner(conn: sqlite3.Connection) -> str:
    """Return the owner's id, creating the single owner implicitly on first use.

    The owner is whoever holds the bootstrap credential (IRIS_TOKEN); there is one today,
    but every grant carries a user_id so members can be added later.
    """
    row = conn.execute("SELECT id FROM oauth_users WHERE role='owner' ORDER BY created LIMIT 1").fetchone()
    if row:
        return row["id"]
    uid = new_id()
    conn.execute("INSERT INTO oauth_users(id, name, role, created) VALUES (?, 'owner', 'owner', ?)", (uid, now()))
    conn.commit()
    return uid


def get_owner_id() -> str:
    with db() as conn:
        return ensure_owner(conn)


# --- grants ------------------------------------------------------------------

def grant_row(conn: sqlite3.Connection, grant_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM oauth_grants WHERE id=?", (grant_id,)).fetchone()


def public_grant(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "user_id": row["user_id"], "name": row["name"], "kind": row["kind"],
        "scope": row["scope"], "created": row["created"], "last_seen": row["last_seen"],
        "revoked_at": row["revoked_at"], "revoked": row["revoked_at"] is not None,
        "ip": row["created_ip"], "platform": row["platform"],
        "device_group": row["device_group"] if "device_group" in row.keys() else None,
        "component": row["component"] if "component" in row.keys() else None,
    }


def bind_grant_device(grant_id: str, device_id: str) -> bool:
    """Pin a grant to ONE device id. The first registration wins (atomic); afterwards only that id is
    accepted, so a stolen/compromised agent grant for machine A cannot register as machine B and
    intercept B's commands. Re-pairing (revoke + new grant) is how a device is renamed."""
    with db() as conn:
        conn.execute("UPDATE oauth_grants SET device_id=? WHERE id=? AND device_id IS NULL", (device_id, grant_id))
        row = conn.execute("SELECT device_id FROM oauth_grants WHERE id=?", (grant_id,)).fetchone()
    return row is not None and row["device_id"] == device_id


def revoke_grant_row(conn: sqlite3.Connection, grant_id: str, reason: str) -> bool:
    cur = conn.execute(
        "UPDATE oauth_grants SET revoked_at=?, revoked_reason=? WHERE id=? AND revoked_at IS NULL",
        (now(), reason, grant_id))
    return cur.rowcount == 1


_last_touch: dict[str, float] = {}


def touch_grant(grant_id: str, min_gap: float = 30.0) -> None:
    """Record activity on a grant (throttled so a busy socket is not a write per message)."""
    t = now()
    if t - _last_touch.get(grant_id, 0) < min_gap:
        return
    _last_touch[grant_id] = t
    try:
        with db() as conn:
            conn.execute("UPDATE oauth_grants SET last_seen=? WHERE id=?", (t, grant_id))
    except sqlite3.Error:
        pass  # last_seen is informational; never fail an authenticated request over it


def prune(conn: sqlite3.Connection) -> None:
    t = now()
    conn.execute("DELETE FROM oauth_device_codes WHERE expires_at < ?", (t - 3600,))
    conn.execute("DELETE FROM oauth_refresh_tokens WHERE expires_at < ?", (t - 86400,))
    conn.execute("DELETE FROM oauth_pair_tickets WHERE expires_at < ?", (t - 3600,))


def random_token(prefix: str, nbytes: int = 32) -> str:
    return prefix + secrets.token_urlsafe(nbytes)
