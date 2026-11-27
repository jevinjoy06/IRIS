"""Read-only facade plays use to look at the world. Everything is injected, so tests build a
``PlayState`` from fakes and a ``FakeClock``; production wiring is ``build_state`` in the engine.

Calendar sources are pluggable: ``register_calendar_source(name, fn)`` where
``fn(start: datetime, end: datetime) -> list[event]`` and an event is a dict
``{id, title, start, end, location, meet_link, all_day, declined?}`` with ISO-8601 start/end.
The Google adapter is registered by the engine when Google is authorized; connectors (Canvas/ICS,
Outlook...) register themselves the same way and every calendar play picks them up unchanged.
"""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime, timedelta
from typing import Any, Callable

from hub.proactive.clock import Clock, in_window, parse_window

log = logging.getLogger("iris.plays.state")

CalendarFn = Callable[[datetime, datetime], list[dict]]

_sources: dict[str, CalendarFn] = {}
_sources_lock = threading.Lock()


def register_calendar_source(name: str, fn: CalendarFn) -> None:
    with _sources_lock:
        _sources[name] = fn


def unregister_calendar_source(name: str) -> None:
    with _sources_lock:
        _sources.pop(name, None)


def calendar_sources() -> dict[str, CalendarFn]:
    with _sources_lock:
        return dict(_sources)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.astimezone()


def normalize_event(ev: Any) -> dict | None:
    """Defensive copy with parsed datetimes (``start_dt``/``end_dt``); None if unusable."""
    if not isinstance(ev, dict):
        return None
    try:
        start = _aware(datetime.fromisoformat(str(ev.get("start"))))
    except (ValueError, TypeError):
        return None
    end = None
    try:
        if ev.get("end"):
            end = _aware(datetime.fromisoformat(str(ev["end"])))
    except (ValueError, TypeError):
        end = None
    out = dict(ev)
    out["start_dt"], out["end_dt"] = start, end
    out["title"] = str(ev.get("title") or "(no title)")
    out["all_day"] = bool(ev.get("all_day"))
    out["declined"] = bool(ev.get("declined"))
    return out


class PlayState:
    """Everything a play may read. Cheap accessors; blocking ones cache."""

    def __init__(
        self,
        clock: Clock,
        *,
        conf_fn: Callable[[], dict] = lambda: {},
        contexts_fn: Callable[[], dict[str, dict]] = lambda: {},
        devices_fn: Callable[[], list[dict]] = lambda: [],
        activity_fn: Callable[[int], list[dict]] = lambda limit: [],
        schedules_fn: Callable[[], list[dict]] = lambda: [],
        system_fn: Callable[[], dict | None] = lambda: None,
        digest_fn: Callable[[float], list[dict]] = lambda since: [],
        calendar_cache_s: float = 600.0,
        extras: dict[str, Callable[[], Any]] | None = None,
    ):
        self.clock = clock
        self._conf_fn = conf_fn
        self._contexts_fn = contexts_fn
        self._devices_fn = devices_fn
        self._activity_fn = activity_fn
        self._schedules_fn = schedules_fn
        self._system_fn = system_fn
        self._digest_fn = digest_fn
        self._cal_cache: dict[tuple, tuple[float, list[dict]]] = {}
        self._cal_ttl = calendar_cache_s
        self._cal_lock = threading.Lock()
        self._first_activity: dict[str, datetime] = {}
        self._last_activity: datetime | None = None
        self._wrap_requested: str | None = None
        self._extras = dict(extras or {})
        self._seen: dict[str, dict] = {}   # device_id -> {name, last_seen, connected}

    # ---- settings
    def conf(self) -> dict:
        try:
            return self._conf_fn() or {}
        except Exception:  # noqa: BLE001
            log.exception("settings read failed")
            return {}

    def in_quiet_hours(self, now: datetime | None = None) -> bool:
        now = now or self.clock.now()
        return in_window(parse_window(str(self.conf().get("quiet_hours") or "")), now)

    def in_window(self, setting: str, default: str, now: datetime | None = None) -> bool:
        now = now or self.clock.now()
        raw = str(self.conf().get(setting) or default)
        return in_window(parse_window(raw) or parse_window(default), now)

    # ---- activity
    def note_activity(self, at: datetime | None = None) -> None:
        at = at or self.clock.now()
        day = at.date().isoformat()
        self._first_activity.setdefault(day, at)
        for old in [d for d in self._first_activity if d < (at.date() - timedelta(days=3)).isoformat()]:
            self._first_activity.pop(old, None)
        self._last_activity = at

    def first_activity_today(self) -> datetime | None:
        return self._first_activity.get(self.clock.now().date().isoformat())

    def last_activity(self) -> datetime | None:
        return self._last_activity

    def request_wrap(self) -> None:
        """The user said 'wrap up': the end-of-day play may fire immediately."""
        self._wrap_requested = self.clock.now().date().isoformat()

    def wrap_requested_today(self) -> bool:
        return self._wrap_requested == self.clock.now().date().isoformat()

    def presence_lite(self) -> dict:
        """min idle across devices (None if no frames), whether anything is connected."""
        idles = [c.get("idle_s") for c in self.contexts().values()
                 if isinstance(c, dict) and not c.get("stale") and isinstance(c.get("idle_s"), (int, float))]
        return {"idle_s": min(idles) if idles else None, "devices": len(self.devices()),
                "quiet_hours": self.in_quiet_hours()}

    # ---- devices / contexts
    def contexts(self) -> dict[str, dict]:
        try:
            return self._contexts_fn() or {}
        except Exception:  # noqa: BLE001
            log.exception("contexts read failed")
            return {}

    def devices(self) -> list[dict]:
        try:
            return list(self._devices_fn() or [])
        except Exception:  # noqa: BLE001
            log.exception("devices read failed")
            return []

    def system_latest(self) -> dict | None:
        try:
            return self._system_fn()
        except Exception:  # noqa: BLE001
            log.exception("system reading failed")
            return None

    def digest_items(self, since: float) -> list[dict]:
        try:
            return self._digest_fn(since) or []
        except Exception:  # noqa: BLE001
            log.exception("digest read failed")
            return []

    def note_devices(self, connected: list[dict]) -> None:
        """Remember which devices are live right now (called on every ``devices`` event)."""
        now = self.clock.now()
        live = {d.get("device_id") for d in connected if isinstance(d, dict) and d.get("device_id")}
        for d in connected:
            if isinstance(d, dict) and d.get("device_id") and not d.get("is_hub"):
                rec = self._seen.setdefault(d["device_id"], {})
                rec.update(name=d.get("device_name") or d["device_id"], last_seen=now, connected=True)
                ctx = d.get("context")
                if isinstance(ctx, dict) and isinstance(ctx.get("idle_s"), (int, float)):
                    rec["last_idle_s"] = ctx["idle_s"]
        for did, rec in self._seen.items():
            if did not in live:
                if rec.get("connected"):
                    rec["gone_since"] = now
                    rec["idle_at_drop"] = rec.get("last_idle_s")
                rec["connected"] = False
            else:
                rec.pop("gone_since", None)

    def seen_devices(self) -> dict[str, dict]:
        return {k: dict(v) for k, v in self._seen.items()}

    def extra(self, name: str) -> Any:
        """Optional data source wired by the engine ('mail', 'weather', ...); None if absent or failing."""
        fn = self._extras.get(name)
        if fn is None:
            return None
        try:
            return fn()
        except Exception:  # noqa: BLE001 - a broken source degrades the copy, never the play
            log.warning("extra source %s failed", name, exc_info=True)
            return None

    # ---- tasks / schedules
    def recent_activity(self, limit: int = 300) -> list[dict]:
        try:
            return list(self._activity_fn(limit) or [])
        except Exception:  # noqa: BLE001
            log.exception("activity read failed")
            return []

    def schedules(self) -> list[dict]:
        try:
            return list(self._schedules_fn() or [])
        except Exception:  # noqa: BLE001
            log.exception("schedules read failed")
            return []

    # ---- calendar
    def has_calendar(self) -> bool:
        return bool(calendar_sources())

    def calendar_between(self, start: datetime, end: datetime, *, fresh: bool = False) -> list[dict]:
        """Merged, normalized, start-sorted events from every registered source. A failing source is
        skipped (and logged), never fatal. Cached ``calendar_cache_s`` unless ``fresh``."""
        key = (start.replace(second=0, microsecond=0).isoformat(), end.replace(second=0, microsecond=0).isoformat(),
               tuple(sorted(calendar_sources())))
        now_m = self.clock.monotonic()
        with self._cal_lock:
            hit = self._cal_cache.get(key)
            if hit and not fresh and now_m - hit[0] < self._cal_ttl:
                return list(hit[1])
        events: list[dict] = []
        for name, fn in calendar_sources().items():
            try:
                raw = fn(start, end) or []
            except Exception:  # noqa: BLE001 - one broken source must not take the rest down
                log.warning("calendar source %s failed", name, exc_info=True)
                continue
            for ev in raw:
                n = normalize_event(ev)
                if n is not None and n["start_dt"] < end and (n["end_dt"] or n["start_dt"]) >= start:
                    n["source"] = name
                    events.append(n)
        events.sort(key=lambda e: e["start_dt"])
        with self._cal_lock:
            if len(self._cal_cache) > 32:
                self._cal_cache.clear()
            self._cal_cache[key] = (now_m, events)
        return list(events)

    def calendar_day(self, day: date | None = None, *, fresh: bool = False) -> list[dict]:
        now = self.clock.now()
        day = day or now.date()
        start = datetime(day.year, day.month, day.day, tzinfo=now.tzinfo)
        return self.calendar_between(start, start + timedelta(days=1), fresh=fresh)
