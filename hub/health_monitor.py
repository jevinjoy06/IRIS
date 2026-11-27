"""R4-05a: honest health pillars + incident timeline (hub side). Deterministic, no model calls.

Pure evaluators over INJECTED probe values (so tests use a fake clock and fake probes): ``evaluate(probes, now)`` returns
one ``Pillar`` per area with ``state`` green|amber|red, a stable ``reason_code`` and an owner-language sentence taken from
``COPY`` (templates, never free text, never a model's words). Implemented here: hub, brain, autonomy, storage; voice,
devices and accounts take the same shape and are added by R4-05b with their probes.

The Brain pillar is the "Ollama is down" honesty rule: Ollama unreachable for > 60 s is RED ("IRIS can't think right
now, but it is running; chat will answer once the model runner is back") and never reported as working; a stall guard,
a fallback model or light mode is AMBER. Probes are ``/api/version`` latency, the stall-guard flag and the outcome of the
last real turn: the monitor never sends a prompt, so it can never wake or swap a model.

``HealthLog`` stores transitions in ``health_events`` (7-day retention, 5,000-row cap, ``detail`` redacted) and merges
consecutive non-green transitions of one pillar into incidents.
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

RETENTION_S = 7 * 86400
MAX_ROWS = 5000
RANK = {"green": 0, "amber": 1, "red": 2}
GiB = 1024 ** 3

COPY = {
    "hub.ok": "IRIS is running.",
    "hub.lag": "IRIS is running slowly right now.",
    "brain.ok": "The model is answering.",
    "brain.ollama_down": "IRIS can't think right now: the model runner (Ollama) isn't answering. IRIS itself is running "
                         "and will answer again as soon as it is back.",
    "brain.all_models_failed": "The last question couldn't be answered: every model failed. IRIS is trying again next time.",
    "brain.degraded": "The model is slow or stuck, so answers may be delayed.",
    "brain.fallback": "A backup model answered the last question, so it may be less capable than usual.",
    "brain.light_mode": "IRIS is giving way to another program using the graphics card, so answers are slower.",
    "autonomy.ok": "Background tasks are running.",
    "autonomy.paused": "Background tasks are paused (you paused them).",
    "autonomy.kill_switch": "Background tasks are stopped by the kill switch.",
    "autonomy.safe_mode": "IRIS is in safe mode: background features are off until you restart normally.",
    "storage.ok": "Disk space and backups are fine.",
    "storage.low": "Disk space is getting low.",
    "storage.critical": "Disk space is almost gone; IRIS may not be able to save new memory.",
    "storage.db_damaged": "IRIS's memory file failed its check. Restore a backup.",
    "storage.backup_old": "The last backup is a few days old.",
    "storage.backup_stale": "There has been no recent backup.",
    "storage.backup_missing": "There is no backup yet.",
}


@dataclass(frozen=True)
class Probes:
    """Everything the evaluators may look at. ``None`` = unknown (treated as not-bad, never as healthy-by-proof)."""
    loop_lag_ms: list[float] = field(default_factory=list)          # last samples, oldest first
    ollama_down_s: float | None = None                              # seconds /api/version has failed; None/0 = answering
    ollama_latency_s: float | None = None
    stall_guard_degraded: bool = False
    fallback_served: bool = False
    light_mode: bool = False
    last_turn_all_failed: bool = False
    autonomy_paused: bool = False
    kill_switch: bool = False
    safe_mode: bool = False
    disk_free_bytes: int | None = None
    last_backup_age_s: float | None = None
    db_integrity_ok: bool | None = None


@dataclass(frozen=True)
class Pillar:
    name: str
    state: str
    code: str
    text: str


def _p(name: str, state: str, code: str) -> Pillar:
    return Pillar(name, state, code, COPY[code])


def hub(p: Probes) -> Pillar:
    lag = p.loop_lag_ms[-2:]
    if len(lag) == 2 and all(x > 500 for x in lag):
        return _p("hub", "amber", "hub.lag")
    return _p("hub", "green", "hub.ok")


def brain(p: Probes) -> Pillar:
    if p.ollama_down_s and p.ollama_down_s > 60:
        return _p("brain", "red", "brain.ollama_down")
    if p.last_turn_all_failed:
        return _p("brain", "red", "brain.all_models_failed")
    if p.ollama_down_s or p.stall_guard_degraded or (p.ollama_latency_s or 0) >= 2.0:
        return _p("brain", "amber", "brain.degraded")
    if p.fallback_served:
        return _p("brain", "amber", "brain.fallback")
    if p.light_mode:
        return _p("brain", "amber", "brain.light_mode")
    return _p("brain", "green", "brain.ok")


def autonomy(p: Probes) -> Pillar:
    if p.safe_mode:
        return _p("autonomy", "amber", "autonomy.safe_mode")
    if p.kill_switch:
        return _p("autonomy", "amber", "autonomy.kill_switch")
    if p.autonomy_paused:
        return _p("autonomy", "green", "autonomy.paused")   # paused BY THE OWNER is a choice, not a fault
    return _p("autonomy", "green", "autonomy.ok")


def storage(p: Probes) -> Pillar:
    if p.db_integrity_ok is False:
        return _p("storage", "red", "storage.db_damaged")
    if p.disk_free_bytes is not None and p.disk_free_bytes < 2 * GiB:
        return _p("storage", "red", "storage.critical")
    if p.disk_free_bytes is not None and p.disk_free_bytes < 10 * GiB:
        return _p("storage", "amber", "storage.low")
    age = p.last_backup_age_s
    if age is None and p.db_integrity_ok is not None:
        return _p("storage", "amber", "storage.backup_missing")
    if age is not None and age > 7 * 86400:
        return _p("storage", "amber", "storage.backup_stale")
    if age is not None and age > 36 * 3600:
        return _p("storage", "amber", "storage.backup_old")
    return _p("storage", "green", "storage.ok")


def evaluate(p: Probes) -> dict[str, Pillar]:
    return {x.name: x for x in (hub(p), brain(p), autonomy(p), storage(p))}


def overall(pillars: dict[str, Pillar]) -> str:
    """green | amber | red for the status dot (red = not answering / unsafe to rely on)."""
    worst = max((RANK[x.state] for x in pillars.values()), default=0)
    return ("green", "amber", "red")[worst]


def headline(pillars: dict[str, Pillar]) -> str:
    """One honest sentence: the worst pillar's own text, or 'working'."""
    bad = [x for x in pillars.values() if x.state != "green"]
    if not bad:
        return "IRIS is working."
    return max(bad, key=lambda x: RANK[x.state]).text


class HealthLog:
    """SQLite-backed transition log with incident merging. ``record`` is idempotent for an unchanged state."""

    def __init__(self, path: Path | str) -> None:
        self._path = str(path)
        with self._conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS health_events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,"
                      " pillar TEXT NOT NULL, from_state TEXT NOT NULL, to_state TEXT NOT NULL,"
                      " reason_code TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '')")
            c.execute("CREATE INDEX IF NOT EXISTS health_events_ts ON health_events(ts)")

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self._path)
        c.execute("PRAGMA busy_timeout=3000")
        return c

    def _last(self, c: sqlite3.Connection, pillar: str) -> tuple[str, str] | None:
        r = c.execute("SELECT to_state, reason_code FROM health_events WHERE pillar=? ORDER BY id DESC LIMIT 1",
                      (pillar,)).fetchone()
        return (r[0], r[1]) if r else None

    def record(self, pillars: dict[str, Pillar], now: float | None = None, detail: dict[str, str] | None = None) -> int:
        """Store a transition per pillar whose (state, reason) changed. Returns the number written."""
        from hub import logs
        now = time.time() if now is None else now
        n = 0
        c = self._conn()
        try:
            for name, pl in pillars.items():
                last = self._last(c, name)
                if last == (pl.state, pl.code):
                    continue
                if last is None and pl.state == "green":
                    continue   # first sight of a healthy pillar is not an event
                d = logs.redact((detail or {}).get(name, ""))[:300]
                c.execute("INSERT INTO health_events (ts, pillar, from_state, to_state, reason_code, detail)"
                          " VALUES (?,?,?,?,?,?)", (now, name, last[0] if last else "green", pl.state, pl.code, d))
                n += 1
            c.execute("DELETE FROM health_events WHERE ts < ?", (now - RETENTION_S,))
            c.execute("DELETE FROM health_events WHERE id <= (SELECT MAX(id) FROM health_events) - ?", (MAX_ROWS,))
            c.commit()
        finally:
            c.close()
        return n

    def events(self, since: float = 0.0) -> list[dict]:
        c = self._conn()
        try:
            rows = c.execute("SELECT ts, pillar, from_state, to_state, reason_code, detail FROM health_events"
                             " WHERE ts >= ? ORDER BY id", (since,)).fetchall()
        finally:
            c.close()
        return [dict(zip(("ts", "pillar", "from", "to", "code", "detail"), r)) for r in rows]

    def incidents(self, since: float = 0.0) -> list[dict]:
        """Consecutive non-green transitions of a pillar merge into one incident: start, end (None = ongoing), the
        worst state reached, and the reason codes seen in order."""
        open_: dict[str, dict] = {}
        out: list[dict] = []
        for e in self.events(since):
            cur = open_.get(e["pillar"])
            if e["to"] == "green":
                if cur:
                    cur["end"] = e["ts"]
                    out.append(open_.pop(e["pillar"]))
                continue
            if not cur:
                open_[e["pillar"]] = {"pillar": e["pillar"], "start": e["ts"], "end": None, "worst": e["to"],
                                      "codes": [e["code"]], "text": COPY.get(e["code"], "")}
            else:
                if RANK[e["to"]] > RANK[cur["worst"]]:
                    cur["worst"] = e["to"]
                if e["code"] != cur["codes"][-1]:
                    cur["codes"].append(e["code"])
                cur["text"] = COPY.get(e["code"], cur["text"])
        return sorted(out + list(open_.values()), key=lambda i: i["start"])


def while_you_were_away(incidents: list[dict], last_seen: float) -> str | None:
    """One line about the most recent incident that ENDED after the owner last looked, else None."""
    ended = [i for i in incidents if i["end"] is not None and i["end"] > last_seen]
    if not ended:
        return None
    i = max(ended, key=lambda x: x["end"])
    mins = max(1, round((i["end"] - i["start"]) / 60))
    when = time.strftime("%H:%M", time.localtime(i["start"]))
    return f"At {when} {i['pillar']} had a problem for {mins} minute{'s' if mins != 1 else ''}: {i['text']}"


async def probe_ollama(fetch, timeout: float = 2.0) -> tuple[bool, float]:
    """``fetch(timeout)`` must GET Ollama's ``/api/version`` (the only endpoint this monitor may call; it loads no
    model). Returns (answering, latency seconds)."""
    t0 = time.monotonic()
    try:
        await fetch(timeout)
        return True, time.monotonic() - t0
    except Exception:  # noqa: BLE001 - any failure means "not answering"
        return False, time.monotonic() - t0
