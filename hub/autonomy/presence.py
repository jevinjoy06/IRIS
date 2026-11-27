"""Presence / interruptibility (design section 6.2): derived from facts, never from a model.

``compute(inputs)`` is pure; ``Presence`` gathers the inputs, remembers since when the state holds and publishes
``{"presence": {state, since, reasons, confident}}`` on the ``autonomy`` event topic when it changes.

States, first match wins::

    asleep      quiet hours, or every device idle > 2 h during the night (22:00-06:00)
    in_meeting  a calendar event right now, or a meeting app foreground with the mic in use
    fullscreen  a fresh device reports a fullscreen foreground window (game, video), not locked
    conversing  a user turn in the last 2 minutes (or one in flight)
    focused     IDE / terminal / editor foreground, engaged (idle < 2 min) for 5+ minutes in a row
    away        every fresh device idle > 5 minutes or locked
    available   otherwise (``confident`` is False when no device reported fresh context: lean towards cards)

Sources (all injectable; defaults wire to the running hub): ``context_fn() -> {device: ctx}`` (the context store
snapshot: process, window, idle_s, fullscreen, mic_in_use, locked, stale), ``calendar_fn() -> [{title, start, end,
all_day?}]`` with ISO timestamps, ``quiet_hours_fn() -> "23:00-07:30"``. Turns are noted from ``task_started``
(source ``user``) and from ``utterance`` events that happen while a foreground turn is in flight.
Component name ``presence``; ``rt.presence`` is the live instance.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from hub import clock as hub_clock
from hub import events

log = logging.getLogger("iris.autonomy.presence")

STATES = ("asleep", "in_meeting", "fullscreen", "conversing", "focused", "away", "available")
TICK_S = 30.0
CONVERSING_S = 120.0
FOCUS_STREAK_S = 300.0
FOCUS_IDLE_S = 120.0     # a thinking pause does not end a focus streak; 2 min of nothing does
AWAY_IDLE_S = 300.0
ASLEEP_AWAY_S = 7200.0
NIGHT_HOURS = (22, 6)

_IDE = ("code", "cursor", "devenv", "pycharm", "idea", "webstorm", "clion", "goland", "rider", "sublime_text",
        "notepad++", "windowsterminal", "wt", "powershell", "pwsh", "cmd", "conhost", "alacritty", "wezterm", "nvim",
        "vim", "emacs", "xcode", "androidstudio")
_MEETING_APPS = ("teams", "ms-teams", "zoom", "webex", "slack huddle", "gotomeeting", "bluejeans")
_MEETING_TITLES = ("meet -", "google meet", "zoom meeting", "microsoft teams meeting", "| microsoft teams", "huddle")
_QUIET = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


@dataclass
class DeviceFacts:
    device: str
    process: str = ""
    window: str = ""
    idle_s: float = 0.0
    fullscreen: bool = False
    mic_in_use: bool = False
    locked: bool = False
    fresh: bool = True


@dataclass
class Inputs:
    now: datetime                                   # aware, local
    quiet_hours: str = ""
    events: list[tuple[str, datetime, datetime]] = field(default_factory=list)   # (title, start, end) busy now
    devices: list[DeviceFacts] = field(default_factory=list)
    last_turn_age_s: float | None = None
    turn_in_flight: bool = False
    focus_streak_s: float = 0.0


def in_quiet_hours(now: datetime, spec: str) -> bool:
    m = _QUIET.match(spec or "")
    if not m:
        return False
    a, b = int(m.group(1)) * 60 + int(m.group(2)), int(m.group(3)) * 60 + int(m.group(4))
    cur = now.hour * 60 + now.minute
    if a == b or not (0 <= a < 1440 and 0 <= b <= 1440):
        return False
    return a <= cur < b if a < b else (cur >= a or cur < b)


def _is_ide(d: DeviceFacts) -> bool:
    proc = d.process.lower().removesuffix(".exe")
    return any(proc == name or proc.startswith(name) for name in _IDE)


def _meeting_app(d: DeviceFacts) -> bool:
    proc, win = d.process.lower().removesuffix(".exe"), d.window.lower()
    return any(app in proc for app in _MEETING_APPS) or any(t in win for t in _MEETING_TITLES)


def is_focus_candidate(devices: list[DeviceFacts]) -> bool:
    return any(d.fresh and _is_ide(d) and d.idle_s < FOCUS_IDLE_S and not d.locked for d in devices)


def compute(i: Inputs) -> tuple[str, list[str], bool]:
    """(state, reasons, confident)."""
    fresh = [d for d in i.devices if d.fresh]
    confident = bool(fresh)
    night = i.now.hour >= NIGHT_HOURS[0] or i.now.hour < NIGHT_HOURS[1]
    if in_quiet_hours(i.now, i.quiet_hours):
        return "asleep", ["quiet_hours"], True
    if fresh and night and all(d.locked or d.idle_s > ASLEEP_AWAY_S for d in fresh):
        return "asleep", ["away_overnight"], True
    for title, start, end in i.events:
        if start <= i.now < end:
            return "in_meeting", [f"calendar:{title[:60]}"], True
    for d in fresh:
        if d.mic_in_use and _meeting_app(d):
            return "in_meeting", [f"meeting_app:{d.device}"], True
    for d in fresh:
        if d.fullscreen and not d.locked:
            return "fullscreen", [f"fullscreen:{d.device}"], True
    if i.turn_in_flight or (i.last_turn_age_s is not None and i.last_turn_age_s < CONVERSING_S):
        return "conversing", ["recent_turn"], True
    if i.focus_streak_s >= FOCUS_STREAK_S and is_focus_candidate(i.devices):
        return "focused", ["focus_streak"], True
    if fresh and all(d.locked or d.idle_s > AWAY_IDLE_S for d in fresh):
        return "away", ["idle_or_locked"], True
    return "available", [] if confident else ["no_context"], confident


def _parse_when(value: Any, tz: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=tz)


def busy_events(raw: list, now: datetime) -> list[tuple[str, datetime, datetime]]:
    """Normalise calendar rows to (title, start, end), dropping all-day, declined and free (``transparent``) ones."""
    out = []
    for ev in raw or []:
        if not isinstance(ev, dict) or ev.get("all_day") or ev.get("transparency") == "transparent":
            continue
        if str(ev.get("status", "")).lower() in ("cancelled", "declined"):
            continue
        start, end = _parse_when(ev.get("start"), now.tzinfo), _parse_when(ev.get("end"), now.tzinfo)
        if start and end and end > start:
            out.append((str(ev.get("title") or ev.get("summary") or "event"), start, end))
    return out


def _facts(snapshot: dict) -> list[DeviceFacts]:
    out = []
    for dev, ctx in (snapshot or {}).items():
        if not isinstance(ctx, dict):
            continue
        out.append(DeviceFacts(
            device=str(dev), process=str(ctx.get("process") or ""), window=str(ctx.get("window") or ""),
            idle_s=float(ctx.get("idle_s") or 0), fullscreen=ctx.get("fullscreen") is True,
            mic_in_use=ctx.get("mic_in_use") is True, locked=ctx.get("locked") is True,
            fresh=not ctx.get("stale")))
    return out


class Presence:
    def __init__(self, *, context_fn: Callable[[], dict] | None = None,
                 calendar_fn: Callable[[], list] | None = None, quiet_hours_fn: Callable[[], str] | None = None,
                 lane: Any = None) -> None:
        self.context_fn = context_fn or (lambda: {})
        self.calendar_fn = calendar_fn or (lambda: [])
        self.quiet_hours_fn = quiet_hours_fn or (lambda: "")
        self.lane = lane
        self.last_turn_at: float | None = None
        self._focus_since: float | None = None
        self._current: dict | None = None
        self._task: asyncio.Task | None = None
        self._pump: asyncio.Task | None = None
        self._sub: events.Subscription | None = None

    # -- inputs -----------------------------------------------------------------------------------------
    def note_turn(self) -> None:
        self.last_turn_at = hub_clock.get().time()
        self.evaluate()

    def _gather(self) -> Inputs:
        clk = hub_clock.get()
        now = clk.local_now()
        try:
            devices = _facts(self.context_fn())
        except Exception:  # noqa: BLE001 - a broken sensor means "no context", not a crash
            log.exception("presence context read failed")
            devices = []
        try:
            cal = busy_events(self.calendar_fn(), now)
        except Exception:  # noqa: BLE001
            log.exception("presence calendar read failed")
            cal = []
        try:
            quiet = self.quiet_hours_fn() or ""
        except Exception:  # noqa: BLE001
            quiet = ""
        t = clk.time()
        if is_focus_candidate(devices):
            if self._focus_since is None:
                self._focus_since = t
        else:
            self._focus_since = None
        in_flight = bool(self.lane is not None and getattr(self.lane, "active_turns", 0) > 0)
        return Inputs(now=now, quiet_hours=quiet, events=cal, devices=devices,
                      last_turn_age_s=None if self.last_turn_at is None else max(0.0, t - self.last_turn_at),
                      turn_in_flight=in_flight,
                      focus_streak_s=0.0 if self._focus_since is None else t - self._focus_since)

    # -- state ------------------------------------------------------------------------------------------
    def state(self, now: datetime | None = None) -> dict:
        """The current presence ``{state, since, reasons, confident}``; recomputed on every call (and published on
        change). ``now`` is accepted for symmetry with the design; the live clock is always used."""
        return self.evaluate()

    def evaluate(self) -> dict:
        inp = self._gather()
        state, reasons, confident = compute(inp)
        stamp = hub_clock.get().now().isoformat(timespec="seconds")
        cur = self._current
        if cur is None or cur["state"] != state:
            self._current = {"state": state, "since": stamp, "reasons": reasons, "confident": confident}
            events.publish("autonomy", {"presence": dict(self._current)})
        else:
            cur["reasons"], cur["confident"] = reasons, confident
        return dict(self._current)

    # -- lifecycle --------------------------------------------------------------------------------------
    async def _tick(self) -> None:
        while True:
            try:
                self.evaluate()
            except Exception:  # noqa: BLE001
                log.exception("presence tick failed")
            await hub_clock.get().sleep(TICK_S)

    async def _watch(self) -> None:
        assert self._sub is not None
        while True:
            _topic, payload = await self._sub.get()
            try:
                ev = (payload or {}).get("event") or {}
                kind, data = ev.get("kind"), ev.get("data") or {}
                if kind == "task_started" and data.get("source") == "user":
                    self.note_turn()
                elif kind == "utterance" and self.lane is not None and getattr(self.lane, "active_turns", 0) > 0:
                    self.note_turn()
            except Exception:  # noqa: BLE001
                log.exception("presence event handling failed")

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._sub = events.subscribe(["activity"])
        self._pump = loop.create_task(self._watch())
        self._task = loop.create_task(self._tick())

    async def stop(self) -> None:
        for t in (self._task, self._pump):
            if t is not None:
                t.cancel()
        await asyncio.gather(*(t for t in (self._task, self._pump) if t is not None), return_exceptions=True)
        if self._sub is not None:
            events.unsubscribe(self._sub)
        self._task = self._pump = self._sub = None


def _quiet_setting() -> str:
    from hub import settings
    return str(settings.get("quiet_hours") or "")


async def _start(rt: Any) -> None:
    p = rt.proactive
    rt.presence = Presence(context_fn=p.context_store.snapshot, calendar_fn=_CalendarCache(rt),
                           quiet_hours_fn=_quiet_setting, lane=rt.lane)
    rt.presence.start()
    from hub.autonomy import attention  # R09: the attention router reads presence on every nudge
    attention.set_presence_fn(rt.presence.evaluate)
    from hub.persona import situational  # the prompt's "Right now" block reads presence and the next event
    pr = rt.presence
    rt._presence_providers = (
        ("presence", lambda: situational.presence_line(pr.evaluate())),
        ("next_event", lambda: situational.next_event_line(busy_events(pr.calendar_fn(), hub_clock.get().local_now()),
                                                           hub_clock.get().local_now())),
    )
    for name, fn in rt._presence_providers:
        situational.register(name, fn)


class _CalendarCache:
    """The hub's calendar client does blocking network I/O: refresh it in a worker thread at most every
    ``ttl_s`` and always answer from the cache (a stale or failed refresh yields the previous rows)."""

    def __init__(self, rt: Any, ttl_s: float = 300.0) -> None:
        self.rt, self.ttl_s = rt, ttl_s
        self.rows: list = []
        self._at: float | None = None
        self._busy = False

    def _fetch(self) -> list:
        now = hub_clock.get().now()
        return list(self.rt.proactive._google_events(now - timedelta(hours=1), now + timedelta(hours=1)) or [])

    def __call__(self) -> list:
        t = hub_clock.get().time()
        if not self._busy and (self._at is None or t - self._at >= self.ttl_s):
            self._busy, self._at = True, t
            try:
                fut = asyncio.get_running_loop().run_in_executor(None, self._fetch)
            except RuntimeError:  # no running loop: skip the refresh
                self._busy = False
                return self.rows
            fut.add_done_callback(self._done)
        return self.rows

    def _done(self, fut: "asyncio.Future") -> None:
        self._busy = False
        try:
            self.rows = fut.result()
        except Exception:  # noqa: BLE001 - no calendar connected / offline is normal
            log.debug("presence calendar refresh failed", exc_info=True)


async def _stop(rt: Any) -> None:
    from hub.persona import situational
    for name, fn in getattr(rt, "_presence_providers", ()):
        situational.unregister(name, fn)
    rt._presence_providers = ()
    p = getattr(rt, "presence", None)
    if p is not None:
        from hub.autonomy import attention
        attention.set_presence_fn(None)
        await p.stop()


COMPONENT = {"name": "presence", "start": _start, "stop": _stop}
