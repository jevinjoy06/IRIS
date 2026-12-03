"""PM-11: read-only view of the personal model for the CLI, the doctor and the bug report.

Opens the database read-only and returns IDS, COUNTS and closed-vocabulary words only. Never statement text, never
values, never evidence text: the doctor line and the report zip are built from :func:`read_status` alone, so they cannot
leak what IRIS learned. :func:`list_rows` / :func:`get_row` are the owner's own listing (CLI) and keep text out of
sensitive rows unless asked.
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hub import paths


_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f​-‏ -‮⁠-⁤﻿]")
_SWITCHES = ("personal_model_enabled", "personal_learning_enabled", "personal_voice_learning", "personal_card_enabled",
             "personal_observe_enabled", "personal_style_autoapply", "personal_proactive_enabled")
# Mirrors of hub.personal.store constants. This module must NOT import hub.personal: the doctor (reachable from the
# risk/gate import graph through hub.tools) uses it, and INV-1 forbids that graph reaching learned-preference code.
# tests/personal/test_pm11_privacy.py asserts these equal the store's.
TABLES = ("profile_items", "profile_evidence", "profile_signals", "profile_history", "profile_tombstones",
          "profile_persons", "profile_device_person", "turn_profile")
MAX_LIST = 200
MAX_ITEMS_PER_PERSON = 500
MAX_EVIDENCE_PER_ITEM = 100
_STATES = ("confirmed", "pending", "rejected", "pinned", "hidden")
_SOURCES = ("stated", "confirmed_inference", "observed")


def safe(value: Any, limit: int = 200) -> str:
    """Printable, single-line, bounded: control characters (terminal escapes), bidi marks and newlines become ``?``."""
    return _CTRL.sub("?", str(value))[:limit]


def connect_ro(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(paths.sqlite_ro_uri(db), uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _has(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def is_sensitive(row: dict) -> bool:
    return row.get("category") == "protected" or bool(row.get("sensitivity"))


def age_days(ts: Any, now: datetime | None = None) -> int | None:
    try:
        then = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return max(0, ((now or datetime.now(timezone.utc)) - then).days)


def list_rows(conn: sqlite3.Connection, *, person: str | None = None, category: str | None = None,
              state: str | None = None, limit: int = MAX_LIST) -> list[dict]:
    """Items newest first, WITHOUT text (``statement`` is returned only for non-sensitive rows, under key ``text``)."""
    if not _has(conn, "profile_items"):
        return []
    where, args = [], []
    for col, val in (("person_id", person), ("category", category), ("user_state", state)):
        if val is not None:
            where.append(f"{col} = ?")
            args.append(val)
    sql = "SELECT * FROM profile_items" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
    out = []
    for r in conn.execute(sql, (*args, max(1, min(int(limit), MAX_LIST)))).fetchall():
        d = dict(r)
        sens = is_sensitive(d)
        out.append({"id": d["id"], "person_id": d["person_id"], "category": d["category"], "slot": d["slot"],
                    "state": d["user_state"], "confidence": d["confidence"], "source_kind": d["source_kind"],
                    "sensitive": sens, "age_days": age_days(d["created_at"]), "text": None if sens else d["statement"],
                    "fact_id": d["fact_id"]})
    return out


def get_row(conn: sqlite3.Connection, item_id: int, *, reveal: bool = False) -> dict | None:
    if not _has(conn, "profile_items"):
        return None
    r = conn.execute("SELECT * FROM profile_items WHERE id = ?", (item_id,)).fetchone()
    if r is None:
        return None
    d = dict(r)
    sens = is_sensitive(d)
    d["sensitive"] = sens
    d["evidence"] = conn.execute("SELECT COUNT(*) FROM profile_evidence WHERE item_id = ?", (item_id,)).fetchone()[0]
    d["history"] = conn.execute("SELECT COUNT(*) FROM profile_history WHERE item_id = ?", (item_id,)).fetchone()[0]
    if sens and not reveal:
        d["statement"] = None
        d["value_json"] = None
    return d


def _settings(conn: sqlite3.Connection) -> dict[str, Any]:
    from hub.settings import SCHEMA
    out: dict[str, Any] = {k: v[1] for k, v in SCHEMA.items() if k.startswith("personal_")}
    if _has(conn, "settings"):
        for row in conn.execute("SELECT key, value FROM settings WHERE substr(key, 1, 9) = 'personal_'"):
            if row["key"] in out and row["key"] != "personal_tombstone_salt":
                try:
                    out[row["key"]] = json.loads(row["value"])
                except (TypeError, ValueError):
                    pass
    return out


def read_status(db: Path | str | None = None) -> dict:
    """Switches (booleans), counts, last-learned time and caps. No content. Never raises: ``error`` names the failure."""
    try:
        if db is None:
            from hub import memory
            db = memory._db_path()
        conn = connect_ro(Path(db))
    except Exception as e:  # noqa: BLE001
        return {"error": type(e).__name__}
    try:
        st = _settings(conn)
        switches = {k: st.get(k) is True for k in _SWITCHES}
        cat_opt_ins = sum(1 for k, v in st.items() if k.startswith("personal_cat_") and v is True)
        counts = {t: (conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] if _has(conn, t) else 0) for t in TABLES}
        by_state = {s: 0 for s in _STATES}
        by_source = {s: 0 for s in _SOURCES}
        last = None
        if _has(conn, "profile_items"):
            for s, n in conn.execute("SELECT user_state, COUNT(*) FROM profile_items GROUP BY user_state"):
                if s in by_state:
                    by_state[s] = n
            for s, n in conn.execute("SELECT source_kind, COUNT(*) FROM profile_items GROUP BY source_kind"):
                if s in by_source:
                    by_source[s] = n
            last = conn.execute("SELECT MAX(created_at) FROM profile_items").fetchone()[0]
        return {"switches": switches, "category_opt_ins": cat_opt_ins,
                "paused": bool(st.get("personal_learning_paused")),
                "retention_days": st.get("personal_retention_days") if isinstance(st.get("personal_retention_days"), int) else None,
                "counts": counts, "items_by_state": by_state, "items_by_source": by_source,
                "last_learned": safe(last, 32) if last else None,
                "caps": {"items_per_person": MAX_ITEMS_PER_PERSON, "evidence_per_item": MAX_EVIDENCE_PER_ITEM}}
    except sqlite3.Error as e:
        return {"error": type(e).__name__}
    finally:
        conn.close()


def summary_line(st: dict) -> str:
    """One line for the doctor: no content."""
    if "error" in st:
        return f"could not read ({st['error']})"
    sw = st["switches"]
    on = [k.removeprefix("personal_").removesuffix("_enabled") for k, v in sw.items() if v]
    c = st["counts"]
    s = st["items_by_state"]
    head = "off" if not sw.get("personal_model_enabled") else "on (" + ", ".join(on) + ")"
    last = st["last_learned"] or "never"
    return (f"{head}; {c['profile_items']} item(s) ({s['confirmed'] + s['pinned']} active, {s['pending']} pending), "
            f"{c['profile_signals']} signal(s), {c['profile_tombstones']} forgotten marker(s); last learned {last}; "
            f"caps {st['caps']['items_per_person']} items/person"
            + ("; learning paused" if st["paused"] else ""))
