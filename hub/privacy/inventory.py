"""Privacy center inventory: what IRIS holds, per store (row counts and oldest item, never content), the
connectors and their grants, and the mic log (``mic_events``: wake time, device, transcript length, whether a
turn ran; audio and text are never stored).
"""
from __future__ import annotations

import logging
import time
from datetime import datetime

from hub import memory

log = logging.getLogger("iris.privacy.inventory")

# table -> (timestamp column, 'iso' | 'epoch', label, retention note). Tables not listed are counted without an age.
STORES: dict[str, tuple[str | None, str | None, str, str]] = {
    "facts": ("created_at", "iso", "Memory facts", "kept until you delete; inferred facts expire unless confirmed"),
    "turns": ("created_at", "iso", "Conversation turns", "kept until you delete"),
    "conversation_summaries": ("updated_at", "iso", "Conversation summaries", "derived notes about older turns; dropped when those turns are deleted or a fact is forgotten"),
    "turn_taint": (None, None, "Turn provenance", "which untrusted sources a turn came from (ids only); dropped with the turn"),
    "sessions": ("created_at", "iso", "Conversations", "kept until you delete"),
    "activity": ("ts", "iso", "Activity timeline", "kept until you delete"),
    "procedures": ("created_at", "iso", "Learned procedures", "kept until you delete"),
    "schedules": ("created_at", "iso", "Scheduled tasks", "kept until you delete"),
    "study_sessions": ("started", "epoch", "Study blocks", "kept until you delete"),
    "connector_audit": ("ts", "epoch", "Connector audit log", "kept until you delete"),
    "egress_events": ("ts", "epoch", "Egress ledger", "kept until you wipe"),
    "mic_events": ("ts", "epoch", "Mic log", "kept until you wipe; no audio is ever stored"),
    "screen_events": ("ts", "epoch", "Screen look log", "kept until you wipe; no image or screen text is ever stored"),
    "stream_events": ("ts", "epoch", "Live feed log", "kept 30 days or until you wipe; no image or question text beyond 80 characters"),
}
# The owner's own data: exported and wiped. Anything else in the database (settings, connector config, OAuth
# grants and tokens, the research audit) is configuration or credentials: counted here, never exported or wiped.
OWNER_TABLES = frozenset(STORES) | frozenset({
    "alarms", "courses", "course_facts", "cards", "process_watches", "nudge_feedback", "play_fires", "play_state",
    "play_stats", "scenes", "lexicon", "memory_upkeep_runs", "memory_upkeep_journal",
    # PM-01 personal model: everything it holds is the owner's own data (tombstones = salted digests, no text)
    "profile_items", "profile_evidence", "profile_signals", "profile_history", "profile_tombstones",
    "profile_persons", "profile_device_person", "turn_profile"})

# SA-AUT3 F2 (append-only): the open-loop, self-eval and self-check stores hold text or ids derived from conversations, so
# the wipe and export cover them; the eval corpus directory is a side store the wipe erases (selfeval.wipe_corpus).
OWNER_TABLES = OWNER_TABLES | frozenset({"open_loops", "loop_tombstones", "loop_tombstone_key", "turn_evals", "turn_flags"})

# W6-04 life admin (append-only): habits, bookmarks, warranties and the parts bin are the owner's own data.
OWNER_TABLES = OWNER_TABLES | frozenset({"life_habit_log", "life_bookmarks", "life_warranties", "life_parts"})

# PM-11 (append-only): the personal-model tables are already in OWNER_TABLES (PM-01); here they get Privacy-view labels and
# retention notes. Nothing below holds text outside profile_items / profile_history (owner-visible via `memory profile`).
STORES.update({
    "profile_items": ("created_at", "iso", "Learned profile items", "what IRIS learned about you; kept until you forget or wipe it (`python -m hub memory profile`)"),
    "profile_evidence": (None, None, "Profile evidence", "turn ids only, never text; dropped with the item or the turn"),
    "profile_signals": ("ts", "iso", "Behaviour counters", "counters with no text; deleted after the retention setting (default 90 days)"),
    "profile_history": ("ts", "iso", "Profile item history", "earlier versions of an item; dropped with the item"),
    "profile_tombstones": ("ts", "iso", "Forgotten-item markers", "salted digests with no text, so a forgotten item is not silently re-learned; erased by the wipe"),
    "profile_persons": (None, None, "Profile persons", "per-person learning consent; erased by the wipe"),
    "profile_device_person": (None, None, "Profile device bindings", "which device speaks for which person; erased by the wipe"),
    "turn_profile": (None, None, "Profile receipts", "which items a turn's card carried (ids only); dropped with the item or the turn"),
})


# R15 (append-only): text held for review is the owner's own data
STORES["memory_quarantine"] = (
    "created_at", "iso", "Facts held for review",
    "text from untrusted sources waiting for your yes or no; undecided items expire after 14 days, but the text is kept "
    "until you wipe or forget it")
OWNER_TABLES = OWNER_TABLES | frozenset({"memory_quarantine"})
# composed digests (append-only): they quote held items, goals and notes
STORES["digests"] = (
    "composed_at", "iso", "Digests",
    "daily summaries, which can quote held items and your goals; blanked by a time-window forget or when a quoted held "
    "item is deleted, kept until you wipe")
OWNER_TABLES = OWNER_TABLES | frozenset({"digests"})


def route_corpus_path():
    """The owner's local route-regression corpus (scripts/route_corpus.py writes it); a side store the wipe erases."""
    from pathlib import Path
    return Path.home() / ".iris" / "route_corpus.jsonl"


_MIC_SCHEMA = """CREATE TABLE IF NOT EXISTS mic_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, device TEXT, transcript_len INTEGER NOT NULL DEFAULT 0,
    turn_ran INTEGER NOT NULL DEFAULT 0, off_record INTEGER NOT NULL DEFAULT 0)"""
_SCREEN_SCHEMA = """CREATE TABLE IF NOT EXISTS screen_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, device TEXT, app TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL, kept INTEGER NOT NULL DEFAULT 0)"""
_STREAM_SCHEMA = """CREATE TABLE IF NOT EXISTS stream_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, feed_id TEXT NOT NULL, op TEXT NOT NULL,
    frames INTEGER NOT NULL DEFAULT 0, model TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL DEFAULT '',
    gpu_s REAL NOT NULL DEFAULT 0, scrubbed INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '')"""
STREAM_OPS = ("snapshot", "describe", "watch_check", "watch_alert", "refused")
STREAM_RETENTION_S = 30 * 86400
_ready: set[str] = set()


def _conn():
    conn = memory._connect()
    key = str(memory._db_path())
    if key not in _ready:
        conn.execute(_MIC_SCHEMA)
        conn.execute(_SCREEN_SCHEMA)
        conn.execute(_STREAM_SCHEMA)
        conn.commit()
        _ready.add(key)
    return conn


def record_mic_event(device: object, transcript_len: object = 0, turn_ran: bool = False,
                     off_record: bool = False, now: float | None = None) -> bool:
    """One wake event. Metadata only. An off-record wake keeps just its time and device (no length).
    Never raises; returns whether it was stored."""
    try:
        n = int(transcript_len) if isinstance(transcript_len, (int, float)) and not isinstance(transcript_len, bool) else 0
        conn = _conn()
        try:
            with conn:
                conn.execute("INSERT INTO mic_events (ts, device, transcript_len, turn_ran, off_record) VALUES (?,?,?,?,?)",
                             (time.time() if now is None else now, str(device or "")[:80],
                              0 if off_record else max(0, n), int(bool(turn_ran) and not off_record),
                              int(bool(off_record))))
        finally:
            conn.close()
        return True
    except Exception as e:  # noqa: BLE001 - the mic log must never break the voice path
        log.warning("mic log write failed: %s", type(e).__name__)
        return False


def record_screen_event(device: object, app: object = "", outcome: str = "explained", kept: bool = False,
                        now: float | None = None) -> bool:
    """One "what am I looking at" capture. Metadata only (time, device, app name, outcome): never the image and never
    any text read off the screen. A refused (private-app) capture records no app name. Never raises."""
    try:
        conn = _conn()
        try:
            with conn:
                conn.execute("INSERT INTO screen_events (ts, device, app, outcome, kept) VALUES (?,?,?,?,?)",
                             (time.time() if now is None else now, str(device or "")[:80],
                              "" if outcome == "refused_private" else str(app or "")[:60], str(outcome)[:30], int(bool(kept))))
        finally:
            conn.close()
        return True
    except Exception as e:  # noqa: BLE001 - the log must never break the feature
        log.warning("screen log write failed: %s", type(e).__name__)
        return False


def screen_log(limit: int = 100) -> list[dict]:
    conn = _conn()
    try:
        rows = conn.execute("SELECT ts, device, app, outcome, kept FROM screen_events ORDER BY id DESC LIMIT ?",
                            (max(1, min(int(limit), 1000)),)).fetchall()
    finally:
        conn.close()
    return [{"ts": r["ts"], "device": r["device"], "app": r["app"], "outcome": r["outcome"], "kept": bool(r["kept"])}
            for r in rows]


def record_stream_event(feed_id: object, op: object, frames: object = 0, model: object = "", outcome: object = "",
                        gpu_s: object = 0.0, scrubbed: object = 0, note: object = "", now: float | None = None) -> bool:
    """One live-feed operation (design section 9). Metadata only: never an image, never model output; ``note`` (the
    question, if any) is cut to 80 characters. Rows older than 30 days are pruned on write. Never raises."""
    try:
        op_s = str(op) if str(op) in STREAM_OPS else "refused"
        ts = time.time() if now is None else now
        conn = _conn()
        try:
            with conn:
                conn.execute("DELETE FROM stream_events WHERE ts < ?", (ts - STREAM_RETENTION_S,))
                conn.execute("INSERT INTO stream_events (ts, feed_id, op, frames, model, outcome, gpu_s, scrubbed, note) "
                             "VALUES (?,?,?,?,?,?,?,?,?)",
                             (ts, str(feed_id or "")[:80], op_s, max(0, int(frames or 0)), str(model or "")[:60],
                              str(outcome or "")[:40], max(0.0, float(gpu_s or 0.0)), max(0, int(scrubbed or 0)),
                              " ".join(str(note or "").split())[:80]))
        finally:
            conn.close()
        return True
    except Exception as e:  # noqa: BLE001 - the log must never break the feature
        log.warning("stream log write failed: %s", type(e).__name__)
        return False


def stream_log(limit: int = 100) -> list[dict]:
    conn = _conn()
    try:
        rows = conn.execute("SELECT ts, feed_id, op, frames, model, outcome, gpu_s, scrubbed, note FROM stream_events "
                            "ORDER BY id DESC LIMIT ?", (max(1, min(int(limit), 1000)),)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def mic_log(limit: int = 100) -> list[dict]:
    limit = max(1, min(int(limit), 1000))
    conn = _conn()
    try:
        rows = conn.execute("SELECT ts, device, transcript_len, turn_ran, off_record FROM mic_events "
                            "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()
    return [{"ts": r["ts"], "device": r["device"], "transcript_len": r["transcript_len"],
             "turn_ran": bool(r["turn_ran"]), "off_record": bool(r["off_record"])} for r in rows]


def _epoch(value: object, kind: str) -> float | None:
    try:
        if kind == "epoch":
            return float(value)
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return None


def stores() -> list[dict]:
    """Per table: rows and the oldest item's time (epoch seconds), plus the retention note."""
    out = []
    conn = _conn()
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        for name in names:
            if name.startswith("sqlite_") or not name.replace("_", "").isalnum():
                continue
            col, kind, label, retention = STORES.get(name, (None, None, name, "kept until you delete"))
            rows = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            oldest = None
            if col and kind and rows:
                oldest = _epoch(conn.execute(f'SELECT MIN("{col}") FROM "{name}"').fetchone()[0], kind)
            out.append({"store": name, "label": label, "rows": rows, "oldest_ts": oldest, "retention": retention,
                        "config_only": name not in OWNER_TABLES})
    finally:
        conn.close()
    try:  # the idempotency journal lives in its own file (redacted tool results, 24 h)
        from hub.agent import journal
        rows, oldest = journal.default().stats()
        out.append({"store": "fg_journal", "label": "Action journal", "rows": rows, "oldest_ts": oldest,
                    "retention": "tool results are redacted and kept 24 hours; erased by the wipe",
                    "config_only": False})
    except Exception as e:  # noqa: BLE001
        log.warning("journal inventory unavailable: %s", type(e).__name__)
    try:
        p = route_corpus_path()
        if p.exists():
            rows = sum(1 for line in p.read_text(encoding="utf-8").splitlines() if line.strip())
            out.append({"store": "route_corpus", "label": "Route test corpus", "rows": rows,
                        "oldest_ts": p.stat().st_mtime, "retention": "redacted, 90 days, owner-only file; erased by the wipe",
                        "config_only": False})
    except OSError as e:
        log.warning("route corpus inventory unavailable: %s", type(e).__name__)
    try:   # SA-AUT3 F2: the self-eval corpus (redacted samples the owner approved)
        from hub.autonomy import selfeval
        d = selfeval.corpus_dir()
        if d.is_dir():
            files = list(d.glob("*.jsonl"))
            out.append({"store": "eval_corpus", "label": "Self-eval test set", "rows": selfeval.corpus_count(),
                        "oldest_ts": min((f.stat().st_mtime for f in files), default=None),
                        "retention": "redacted samples you approved, %d days, owner-only files; erased by the wipe"
                                     % selfeval.CORPUS_RETENTION_DAYS, "config_only": False})
    except Exception as e:  # noqa: BLE001
        log.warning("eval corpus inventory unavailable: %s", type(e).__name__)
    return out


def connectors() -> list[dict]:
    """Per connector: enabled, state, the scopes granted, its egress sentence. Reads the registry; the kill
    switches themselves live on the Connections screen and /api/connectors."""
    try:
        from hub.connectors.registry import registry
        desc = registry.describe_all()
    except Exception as e:  # noqa: BLE001
        log.warning("connector inventory unavailable: %s", type(e).__name__)
        return []
    return [{"id": c.get("id"), "name": c.get("name"), "enabled": bool(c.get("enabled")), "state": c.get("state"),
             "scopes_granted": list(c.get("scopes_granted") or []), "egress": c.get("egress_text"),
             "last_error": c.get("last_error")} for c in desc.get("connectors", [])]


def snapshot() -> dict:
    from hub.connectors import egress as policy
    from hub.privacy import egress
    return {"stores": stores(), "connectors": connectors(), "egress": egress.summary(),
            "local_only": policy.local_only(), "mic": mic_log(20)}
