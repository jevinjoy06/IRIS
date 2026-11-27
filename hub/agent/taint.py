"""Session-level taint with two levels, so injected text in turn N can't steer a
benign-looking turn N+1 -- without making a harmless weather lookup nag for the
rest of the session.

Sources (what ``untrusted_source`` a tool result carries):

  source   level   window                      risk.py policy
  -------  ------  --------------------------  ------------------------------------
  private  strict  30 min / 10 later tasks     everything but READ_ONLY_TOOLS asks
  web      low     5 min / 2 later tasks       only the DANGEROUS set asks
  file     low     5 min / 2 later tasks       only the DANGEROUS set asks
  voice    low     per voice turn (flagged)    only the DANGEROUS set asks
  stream   strict  5 min / 2 later tasks       everything but READ_ONLY_TOOLS asks (live-feed frames/captions)
  unknown  low     5 min / 2 later tasks       only the DANGEROUS set asks (see below)

Anything that is not exactly ``"web"`` or ``"file"`` (missing, misspelt, new) is
``private``: unknown sources never loosen anything. The one exception is the internal ``unknown`` source (RR2 R2): the
rolling summary (hub/summarize.py) marks turns written BEFORE provenance was recorded (the feature was off, or a record
failed) as ``unknown``. That is a deliberate, documented decision: such a turn is neither known-clean nor known-hostile,
and treating it as ``private`` (strict) put every pre-existing long conversation under permanent approval cards the moment
the owner switched the feature on. It maps to LOW: dangerous tools ask, ordinary read-only/free tools do not. Only the
summary path (``origin="summary"``) may mark it; ``normalize_source("unknown")`` from a tool result is still ``private``. In-memory, bounded, cleared
when the session closes. Pure bookkeeping: no hub imports.
"""
from __future__ import annotations

from hub import clock
from collections import OrderedDict

PRIVATE, WEB, FILE, VOICE, STREAM, UNKNOWN = "private", "web", "file", "voice", "stream", "unknown"
SUMMARY = "summary"      # ``origin`` of a mark that was merely re-applied from a stored summary (never new provenance)
# source -> (level, ttl seconds, later tasks that still count). ONE table.
SOURCES: dict[str, tuple[str, float, int]] = {
    PRIVATE: ("strict", 30 * 60, 10),
    WEB: ("low", 5 * 60, 2),
    FILE: ("low", 5 * 60, 2),
    # Spoken request (could be a replayed/injected recording). Never marked on the session: the voice
    # client flags each turn, so the gate applies exactly to the turns that came in by voice.
    VOICE: ("low", 5 * 60, 2),
    # Text derived from a live public video feed (overlay text, captions, scene summaries a webcam sign can
    # steer). STRICT like private (only read-only tools run without a card) but with the short web window so one
    # weather question does not nag for 30 min. Live-ingest design D9.
    STREAM: ("strict", 5 * 60, 2),
    UNKNOWN: ("low", 5 * 60, 2),       # provenance not recorded (RR2 R2): dangerous tools ask, free tools stay free
}
LOW_SOURCES = frozenset(k for k, v in SOURCES.items() if v[0] == "low")

TTL_S = SOURCES[PRIVATE][1]       # kept for back-compat (strict window)
MAX_TASKS = SOURCES[PRIVATE][2]
MAX_SESSIONS = 256

_marks: "OrderedDict[str, dict[str, dict]]" = OrderedDict()


def normalize_source(source: object) -> str:
    """Map any value to a known source; unknown => 'private' (strict). The internal ``unknown`` source is NOT accepted here."""
    return source if isinstance(source, str) and source in SOURCES and source != UNKNOWN else PRIVATE


def mark(session_id: str | None, now: float | None = None, source: object = PRIVATE, origin: str | None = None) -> None:
    """Taint the session. ``origin="summary"`` says the mark is only the re-application of a stored summary's carried
    taint: it never overwrites a live mark from a real source event and is excluded from ``peek_sources(real_only=True)``,
    so it cannot be recorded as the provenance of new turns (RR2 R2)."""
    if not session_id:
        return
    src = UNKNOWN if (origin == SUMMARY and source == UNKNOWN) else normalize_source(source)
    entry = _marks.setdefault(session_id, {})
    t = clock.get().monotonic() if now is None else now
    old = entry.get(src)
    if (origin == SUMMARY and old is not None and old.get("origin") != SUMMARY
            and t - old["ts"] <= SOURCES[src][1] and old["tasks"] < SOURCES[src][2]):
        return                      # a live real mark already covers this source; do not relabel or refresh it
    entry[src] = {"ts": t, "tasks": 0, "origin": origin}
    _marks.move_to_end(session_id)
    while len(_marks) > MAX_SESSIONS:
        _marks.popitem(last=False)


def consume_sources(session_id: str | None, now: float | None = None) -> set[str]:
    """Called when a task starts: the set of sources still tainting this session.
    Each live source counts this task toward its own expiry."""
    if not session_id:
        return set()
    entry = _marks.get(session_id)
    if not entry:
        return set()
    now = clock.get().monotonic() if now is None else now
    live: set[str] = set()
    for src in list(entry):
        _lvl, ttl, max_tasks = SOURCES[src]
        info = entry[src]
        if now - info["ts"] > ttl or info["tasks"] >= max_tasks:
            del entry[src]
            continue
        info["tasks"] += 1
        live.add(src)
    if not entry:
        _marks.pop(session_id, None)
    return live


def peek(session_id: str | None, now: float | None = None) -> bool:
    """True if any source still taints the session. Unlike ``consume`` it counts nothing and expires nothing
    (speculative prefetch uses it, and it must not spend a task of the taint window)."""
    entry = _marks.get(session_id) if session_id else None
    if not entry:
        return False
    now = clock.get().monotonic() if now is None else now
    return any(now - info["ts"] <= SOURCES[src][1] and info["tasks"] < SOURCES[src][2] for src, info in entry.items())


def peek_sources(session_id: str | None, now: float | None = None, real_only: bool = False) -> set[str]:
    """The sources still tainting the session, without counting a task or expiring anything (see ``peek``).
    ``real_only`` leaves out marks that were only re-applied from a summary (origin ``summary``)."""
    entry = _marks.get(session_id) if session_id else None
    if not entry:
        return set()
    now = clock.get().monotonic() if now is None else now
    return {src for src, info in entry.items() if now - info["ts"] <= SOURCES[src][1] and info["tasks"] < SOURCES[src][2]
            and not (real_only and info.get("origin") == SUMMARY)}


def consume(session_id: str | None, now: float | None = None) -> bool:
    """Back-compat: True if any source still taints the session."""
    return bool(consume_sources(session_id, now))


def clear_origin(session_id: str | None, origin: str) -> None:
    """Drop only the marks of one origin (the summary carry), keeping the real ones."""
    entry = _marks.get(session_id) if session_id else None
    if not entry:
        return
    for src in [k for k, v in entry.items() if v.get("origin") == origin]:
        del entry[src]
    if not entry:
        _marks.pop(session_id, None)


def clear(session_id: str | None) -> None:
    if session_id:
        _marks.pop(session_id, None)


def reset_for_tests() -> None:
    _marks.clear()
