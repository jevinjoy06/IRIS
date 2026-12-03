"""Forget: delete what IRIS learned in the last N minutes, or wipe the owner's data entirely.

``forget_last`` removes conversation turns, the facts extracted in that window (by time, and by the turn they came
from), activity rows and study blocks from the window, and blanks the summary of any conversation it trimmed (a
summary could still describe the forgotten turns). The egress ledger and mic log are NOT touched: they are the
record of what happened, not what IRIS knows.

``wipe`` empties every owner table (never settings, connector config or OAuth grants). It needs the typed
phrase and takes a backup first; if the backup fails nothing is deleted. Local only; no network.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from hub import memory
from hub.privacy import inventory

log = logging.getLogger("iris.privacy.forget")

WIPE_PHRASE = "WIPE IRIS"
MAX_MINUTES = 7 * 24 * 60
# Not forgotten by forget_last (they record what happened rather than what IRIS knows).
_LOG_TABLES = frozenset({"egress_events", "mic_events", "connector_audit"})


class PrivacyError(ValueError):
    """A refused request (bad window, wrong confirmation phrase, backup failed). The message is owner-safe."""


def _minutes(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        raise PrivacyError("minutes must be a whole number")
    m = int(value)
    if not 1 <= m <= MAX_MINUTES:
        raise PrivacyError(f"minutes must be between 1 and {MAX_MINUTES}")
    return m


def _ts(value: object) -> float | None:
    try:
        d = datetime.fromisoformat(str(value))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError):
        return None


def _has(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _iso_utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _forget_derived(conn: sqlite3.Connection, cutoff: float, touched: set, turn_ids: list | None = None) -> dict:
    """SA-AUT3 F2: open loops, loop tombstones, self-eval rows, self-check flags and eval-corpus samples that were derived
    from the forgotten window (made inside it) or belong to a conversation that no longer exists."""
    out = {"open_loops": 0, "turn_evals": 0, "turn_flags": 0, "eval_corpus": 0}
    iso = _iso_utc(cutoff)
    gone = [sid for sid in touched
            if conn.execute("SELECT COUNT(*) FROM turns WHERE session_id=?", (sid,)).fetchone()[0] == 0]
    if turn_ids and _has(conn, "open_loops"):      # loops derived from a forgotten turn, by link
        for i in range(0, len(turn_ids), 500):
            chunk = turn_ids[i:i + 500]
            out["open_loops"] += conn.execute(
                f"DELETE FROM open_loops WHERE source_turn_id IN ({','.join('?' * len(chunk))})", chunk).rowcount
    for table, tcol in (("open_loops", "created_at"), ("turn_evals", "ts"), ("turn_flags", "ts")):
        if not _has(conn, table):
            continue
        out[table] += conn.execute(f"DELETE FROM {table} WHERE {tcol} >= ?", (iso,)).rowcount
        for i in range(0, len(gone), 500):
            chunk = gone[i:i + 500]
            out[table] += conn.execute(f"DELETE FROM {table} WHERE session_id IN ({','.join('?' * len(chunk))})",
                                       chunk).rowcount
    if _has(conn, "loop_tombstones"):
        conn.execute("DELETE FROM loop_tombstones WHERE until >= ?", (iso,))
    try:
        from hub.autonomy import selfeval
        from hub.persona import loops
        out["eval_corpus"] = selfeval.forget_corpus_since(iso)
        loops.invalidate()
    except Exception as e:  # noqa: BLE001 - the database part is done; report the side store problem
        log.warning("privacy: eval corpus forget failed: %s", type(e).__name__)
    return out


def forget_last(minutes: object, *, now: float | None = None) -> dict:
    """Delete everything learned in the last ``minutes``. Returns counts per kind."""
    m = _minutes(minutes)
    cutoff = (time.time() if now is None else now) - m * 60
    counts = {"turns": 0, "facts": 0, "activity": 0, "study_sessions": 0, "conversations": 0}
    life_deleted = 0
    conn = memory._connect()
    try:
        with conn:
            turn_ids, touched = [], set()
            for r in conn.execute("SELECT id, session_id, created_at FROM turns").fetchall():
                t = _ts(r["created_at"])
                if t is not None and t >= cutoff:
                    turn_ids.append(r["id"])
                    touched.add(r["session_id"])
            fact_ids = []
            gone = set(turn_ids)
            for r in conn.execute("SELECT id, created_at, source_turn_id FROM facts").fetchall():
                t = _ts(r["created_at"])
                if (t is not None and t >= cutoff) or r["source_turn_id"] in gone:
                    fact_ids.append(r["id"])
            iso_cut = datetime.fromtimestamp(cutoff, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            counts.update(memory._forget_profile_derived(conn, turn_ids, since=iso_cut))      # SA-PM1 H3
            from hub.autonomy import quarantine
            doomed = set(fact_ids)
            fact_texts = [t for i, t in quarantine.held_texts(conn, "facts") if i in doomed]
            for table, ids in (("turns", turn_ids), ("facts", fact_ids)):
                for i in range(0, len(ids), 500):
                    chunk = ids[i:i + 500]
                    conn.execute(f"DELETE FROM {table} WHERE id IN ({','.join('?' * len(chunk))})", chunk)
            counts["turns"], counts["facts"] = len(turn_ids), len(fact_ids)
            act = [r["id"] for r in conn.execute("SELECT id, ts FROM activity").fetchall()
                   if (_ts(r["ts"]) or 0) >= cutoff]
            for i in range(0, len(act), 500):
                chunk = act[i:i + 500]
                conn.execute(f"DELETE FROM activity WHERE id IN ({','.join('?' * len(chunk))})", chunk)
            counts["activity"] = len(act)
            if _has(conn, "memory_quarantine"):     # text held for review in the window (linked rows went with facts)
                held = [(r["id"],) for r in conn.execute("SELECT id, created_at FROM memory_quarantine").fetchall()
                        if (_ts(r["created_at"]) or 0) >= cutoff]
                conn.executemany("DELETE FROM memory_quarantine WHERE id = ?", held)
                # plus older held copies of the facts just forgotten
                counts["quarantine"] = len(held) + quarantine.forget_copies(conn, fact_texts)
            if _has(conn, "digests"):               # a digest composed in the window may repeat any of it
                fresh = [(r["id"],) for r in conn.execute("SELECT id, composed_at FROM digests").fetchall()
                         if (_ts(r["composed_at"]) or 0) >= cutoff]
                conn.executemany("UPDATE digests SET text = '', sections_json = '{}' WHERE id = ?", fresh)
                counts["digests"] = len(fresh)
            if _has(conn, "study_sessions"):
                counts["study_sessions"] = conn.execute("DELETE FROM study_sessions WHERE started >= ?",
                                                        (cutoff,)).rowcount
            for table, col in (("life_habit_log", "created"), ("life_bookmarks", "created"),
                               ("life_warranties", "created"), ("life_parts", "updated")):   # SA-W6-A M2 / L2
                if _has(conn, table):
                    life_deleted += conn.execute(f"DELETE FROM {table} WHERE {col} >= ?", (cutoff,)).rowcount
            for sid in touched:
                left = conn.execute("SELECT COUNT(*) FROM turns WHERE session_id=?", (sid,)).fetchone()[0]
                if left == 0:
                    counts["conversations"] += conn.execute("DELETE FROM sessions WHERE session_id=?", (sid,)).rowcount
                else:
                    conn.execute("UPDATE sessions SET summary=NULL WHERE session_id=?", (sid,))
            counts.update(_forget_derived(conn, cutoff, touched, turn_ids))      # SA-AUT3 F2
    finally:
        conn.close()
    if counts.get("profile_items") or counts.get("profile_signals"):
        vac = memory._connect()
        try:                                    # SA-PM1 L5: rebuild the file so the forgotten profile rows leave no pages
            vac.execute("VACUUM")
        except sqlite3.Error as e:
            log.warning("privacy: vacuum after profile forget skipped: %s", type(e).__name__)
        finally:
            vac.close()
    log.info("privacy: forgot last %d min: %s", m, counts)
    if life_deleted:
        counts["life_rows"] = life_deleted
    return {"ok": True, "minutes": m, **counts}


def wipe(confirm: object, *, backup: bool = True, backup_dir: Path | None = None) -> dict:
    """Empty every owner table. ``confirm`` must be exactly ``WIPE_PHRASE``. With ``backup`` (default) a verified
    database backup is made first; if that fails nothing is deleted."""
    if confirm != WIPE_PHRASE:
        raise PrivacyError(f"type {WIPE_PHRASE!r} to confirm the wipe")
    backed_up = None
    if backup:
        from hub import backup as backups
        try:
            backed_up = str(backups.make_backup(src=Path(memory._db_path()), dest=backup_dir))
        except Exception as e:  # noqa: BLE001 - fail closed: no backup, no wipe
            raise PrivacyError(f"backup failed ({type(e).__name__}); nothing was deleted. "
                               "Retry, or wipe without a backup on purpose.") from e
    cleared: dict[str, int] = {}
    conn = memory._connect()
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        with conn:
            for name in sorted(n for n in names if n in inventory.OWNER_TABLES):
                cleared[name] = conn.execute(f'DELETE FROM "{name}"').rowcount
            if _has(conn, "sqlite_sequence"):
                conn.execute("DELETE FROM sqlite_sequence WHERE name IN (%s)" % ",".join("?" * len(cleared)),
                             list(cleared))
        conn.execute("VACUUM")
    finally:
        conn.close()
    try:  # side stores that live outside the main database
        from hub.agent import journal
        cleared["fg_journal"] = journal.default().clear()
    except Exception as e:  # noqa: BLE001 - report, but the main wipe already succeeded
        log.warning("privacy: journal wipe failed: %s", type(e).__name__)
    try:
        p = inventory.route_corpus_path()
        if p.exists():
            p.unlink()
            cleared["route_corpus"] = 1
    except OSError as e:
        log.warning("privacy: route corpus wipe failed: %s", type(e).__name__)
    try:   # SA-AUT3 F2: the eval corpus directory and any cached open-loop state
        from hub.autonomy import selfeval
        from hub.persona import loops
        n = selfeval.wipe_corpus()
        if n:
            cleared["eval_corpus"] = n
        loops.invalidate()
    except Exception as e:  # noqa: BLE001
        log.warning("privacy: eval corpus wipe failed: %s", type(e).__name__)
    log.warning("privacy: owner data wiped (%d tables)", len(cleared))
    note = None
    if backed_up:   # SA-PM1 L5: the pre-wipe backup still holds the profile (and every other owner table)
        note = ("A full backup made before the wipe still contains the data it removed; it is not pruned automatically. "
                "Delete it yourself if you want the data gone for good.")
    return {"ok": True, "cleared": cleared, "backup": backed_up, "backup_note": note}
