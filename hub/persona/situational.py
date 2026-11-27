"""Situational awareness block (design 7.3): at most six short lines added to both system prompts.

    ## Right now
    Current local time: Friday 2026-11-20 15:40 UTC (afternoon). Mention it only if asked.
    Last talked 3 hours ago.
    Next on the calendar: Design review at 16:00.
    In the background: Find a flight (active), Reorganise notes (waiting).
    Open loops due: ...                              (filled by C23 through ``register``)
    Presence: in a meeting.

With no extra line known the block is just the clock line (byte-identical to the old ``prompts._clock()``);
the ``## Right now`` header appears only when there is more to say. ``block(now)`` replaces ``prompts._clock()`` (which now delegates to ``clock_line``). Optional lines come from
``PROVIDERS`` (name -> zero-arg callable returning text or None) so other modules plug in without this one
importing them; a provider that raises or returns junk is skipped. Everything is sanitised (control characters
out, 80 characters per item), and only goals the user is actually running are listed (never ``proposed`` ones,
whose titles may derive from third-party text). The block says nothing the hub does not know.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Callable

log = logging.getLogger("iris.persona.situational")

PROVIDERS: dict[str, Callable[[], "str | None"]] = {}
MAX_LINES = 6
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_PRESENCE_WORDS = {"in_meeting": "in a meeting", "fullscreen": "full-screen on something (game or video)",
                   "focused": "heads-down focused", "conversing": "mid-conversation", "away": "away from the machine",
                   "asleep": "asleep (quiet hours)"}


def register(name: str, fn: Callable[[], "str | None"]) -> None:
    PROVIDERS[name] = fn


def unregister(name: str, fn: Callable | None = None) -> None:
    if fn is None or PROVIDERS.get(name) is fn:
        PROVIDERS.pop(name, None)


def _clean(text: object, limit: int = 80) -> str:
    return _CONTROL.sub(" ", str(text)).strip()[:limit]


def period_for_hour(hour: int) -> str:
    from hub.agent import prompts
    return prompts.period_for_hour(hour)


def clock_line(now: datetime) -> str:
    return (f"Current local time: {now.strftime('%A %Y-%m-%d %H:%M %Z')} ({period_for_hour(now.hour)}). "
            "Mention it only if asked.")


def humanize_gap(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 90:
        return "a minute"
    if s < 3600:
        return f"{round(s / 60)} minutes"
    if s < 86400:
        h = round(s / 3600)
        return "an hour" if h == 1 else f"{h} hours"
    d = round(s / 86400)
    return "a day" if d == 1 else f"{d} days"


def _parse(ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def last_talked(now: datetime, session_id: str | None = None) -> str | None:
    """'Last talked 3 hours ago.' from the stored user turns, or None (first conversation / unreadable)."""
    try:
        from hub import memory
        with memory._connect() as conn:
            if session_id:
                rows = conn.execute("SELECT created_at FROM turns WHERE role = 'user' AND session_id = ? "
                                    "ORDER BY id DESC LIMIT 2", (session_id,)).fetchall()
            else:
                rows = conn.execute("SELECT created_at FROM turns WHERE role = 'user' ORDER BY id DESC LIMIT 2").fetchall()
    except Exception:  # noqa: BLE001 - the database being busy must not break a prompt
        log.debug("last_talked unavailable", exc_info=True)
        return None
    stamps = [t for t in (_parse(r["created_at"]) for r in rows) if t is not None]
    if not stamps:
        return None
    latest_age = (now - stamps[0]).total_seconds()
    if latest_age < 120 and len(stamps) > 1:   # the newest user turn is the one being answered: use the one before
        gap = (now - stamps[1]).total_seconds()
    elif latest_age < 120:
        return None
    else:
        gap = latest_age
    if gap < 300:
        return None  # an ongoing conversation needs no "last talked" line
    return f"Last talked {humanize_gap(gap)} ago."


def _goals_line() -> str | None:
    from hub.autonomy import goals
    rows = [g for g in goals.list_goals(limit=50) if g["status"] in ("active", "waiting", "blocked")]
    if not rows:
        return None
    # Only untainted goals show their title; a tainted one's title may come from a third party (prompt injection),
    # so it appears as a generic label.
    items = [(f"{_clean(g['title'], 60)} ({g['status']})" if g.get("taint") == "none" else f"a pending goal ({g['status']})")
             for g in rows[:3]]
    more = f", +{len(rows) - 3} more" if len(rows) > 3 else ""
    return "In the background: " + ", ".join(items) + more + "."


def block(now: datetime | None = None, session_id: str | None = None) -> str:
    """The ``## Right now`` block (clock line always; the rest only when known). At most ``MAX_LINES`` lines."""
    from hub import clock as hub_clock
    now = now or hub_clock.get().local_now()
    lines = [clock_line(now)]
    extras: list[Callable[[], "str | None"]] = [lambda: last_talked(now.astimezone(timezone.utc), session_id)]
    for name in ("next_event",):
        if name in PROVIDERS:
            extras.append(PROVIDERS[name])
    extras.append(_goals_line)
    for name in ("open_loops",):
        if name in PROVIDERS:
            extras.append(PROVIDERS[name])
    if "presence" in PROVIDERS:
        extras.append(PROVIDERS["presence"])
    for fn in extras:
        try:
            text = fn()
        except Exception:  # noqa: BLE001 - one broken source must not drop the rest of the block
            log.debug("situational provider failed", exc_info=True)
            continue
        if isinstance(text, str) and text.strip():
            lines.append(_clean(text, 200))
    lines = lines[:MAX_LINES]
    # With nothing to add the block is exactly today's one-line clock (the agent prompt has a tight size budget).
    return lines[0] if len(lines) == 1 else "## Right now\n" + "\n".join(lines)


def presence_line(state: dict | None) -> str | None:
    """Helper for the presence provider: only states that change how IRIS should behave are mentioned."""
    word = _PRESENCE_WORDS.get(str((state or {}).get("state", "")))
    return f"Presence: {word}." if word else None


def next_event_line(rows: list, now: datetime) -> str | None:
    """'Next on the calendar: Design review at 16:00.' from normalised calendar rows (title, start, end)."""
    upcoming = sorted((r for r in rows if r[1] > now), key=lambda r: r[1])
    if not upcoming:
        return None
    _title, start, _end = upcoming[0]  # the title is third-party text: never put it in a prompt
    mins = int((start - now).total_seconds() // 60)
    when = start.astimezone(now.tzinfo).strftime("%H:%M")
    return f"Next on the calendar: an event at {when} (in {mins} min)."
