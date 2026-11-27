"""R2-18 Today aggregator: one read-only snapshot of the owner's day from sources that already exist.

``await build()`` returns ``{date, generated, sources: {name: {status, items}}}``. Every source runs concurrently
behind its own ``SOURCE_TIMEOUT_S`` and its own error boundary, so one source that raises or hangs only blanks its own
section (``status`` is ``timeout`` or ``error``) and the rest still come back. ``unavailable`` means the feature
behind the source is not installed or not connected (not an error). Error text is never echoed (it can carry
third-party or credential-adjacent detail); the exception type goes to the log.

Sources are ``async fn(ctx) -> list[dict]``. Built in: calendar (every registered proactive calendar source, so
Google and Microsoft both), alarms, captures. The rest (assignments, mail, city, machine) are registered by the
feature that owns them with ``register_source``; until then they report ``unavailable``. Read-only: nothing here
writes, confirms, sends or leaves the machine on its own.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from typing import Awaitable, Callable

log = logging.getLogger("iris.today")

SOURCE_TIMEOUT_S = 1.5
MAX_ITEMS = 25
MAX_TEXT = 200
OPTIONAL_SOURCES = ("assignments", "mail", "city", "machine")
BUILTIN_SOURCES = ("calendar", "alarms", "captures")

_CTRL = re.compile(r"[\x00-\x1f\x7f<>]")


class Unavailable(Exception):
    """Raised by a source whose feature is absent or not connected."""


@dataclass(frozen=True)
class Ctx:
    now: datetime
    start: datetime  # local midnight
    end: datetime    # next local midnight


Source = Callable[[Ctx], Awaitable[list]]
_registered: dict[str, Source] = {}


def register_source(name: str, fn: Source) -> None:
    _registered[name] = fn


def unregister_source(name: str) -> None:
    _registered.pop(name, None)


def _txt(v: object, limit: int = MAX_TEXT) -> str:
    return _CTRL.sub(" ", str(v if v is not None else "")).strip()[:limit]


def _iso(v: object) -> str | None:
    if isinstance(v, datetime):
        return v.isoformat()
    return _txt(v, 40) or None


# ------------------------------------------------------------------ built-in sources
async def _calendar(ctx: Ctx) -> list[dict]:
    from hub.proactive.plays import state as ps
    sources = ps.calendar_sources()
    if not sources:
        raise Unavailable("no calendar connected")
    items: list[dict] = []
    failures = 0
    for name, fn in sources.items():
        try:
            raw = await asyncio.to_thread(fn, ctx.start, ctx.end) or []
        except Exception as e:  # noqa: BLE001 - a failing calendar must not blank the other one
            failures += 1
            log.warning("today: calendar source %s failed (%s)", name, type(e).__name__)
            continue
        for ev in raw:
            n = ps.normalize_event(ev)
            if n is None or n["declined"] or not (n["start_dt"] < ctx.end and (n["end_dt"] or n["start_dt"]) >= ctx.start):
                continue
            items.append({"title": _txt(n["title"]), "start": n["start_dt"].isoformat(),
                          "end": n["end_dt"].isoformat() if n["end_dt"] else None,
                          "all_day": n["all_day"], "source": _txt(name, 40), "_k": n["start_dt"]})
    if failures == len(sources):
        raise RuntimeError("every calendar source failed")
    items.sort(key=lambda i: i["_k"])
    return [{k: v for k, v in i.items() if k != "_k"} for i in items]


async def _alarms(ctx: Ctx) -> list[dict]:
    from hub import alarms
    out = []
    for a in await asyncio.to_thread(alarms.list_alarms):
        try:
            at = datetime.fromisoformat(a["fire_at"])
        except (KeyError, ValueError, TypeError):
            continue
        if ctx.now <= at < ctx.end:
            out.append({"id": a.get("id"), "label": _txt(a.get("label")), "at": at.isoformat()})
    return out


async def _captures(ctx: Ctx) -> list[dict]:
    from hub.capture import store
    rows = await asyncio.to_thread(store.list_recent, 50)
    since = ctx.start.timestamp()
    return [{"id": r["id"], "kind": r["kind"], "title": _txt(r["title"]), "due": r["due"], "status": r["status"]}
            for r in rows if r["created"] >= since and r["status"] != "undone"]


_BUILTIN: dict[str, Source] = {"calendar": _calendar, "alarms": _alarms, "captures": _captures}


# ------------------------------------------------------------------ aggregate
def _clean_items(items: object) -> list[dict]:
    if not isinstance(items, list):
        raise TypeError("source returned a non-list")
    out = []
    for it in items[:MAX_ITEMS]:
        if isinstance(it, dict):
            out.append({str(k)[:40]: (v if isinstance(v, (bool, int, float, type(None))) else
                                      _iso(v) if isinstance(v, datetime) else
                                      v if isinstance(v, (list, dict)) else _txt(v))
                        for k, v in it.items()})
    return out


async def _run(name: str, fn: Source | None, ctx: Ctx, timeout: float) -> tuple[str, dict]:
    if fn is None:
        return name, {"status": "unavailable", "items": []}
    try:
        items = _clean_items(await asyncio.wait_for(fn(ctx), timeout))
    except Unavailable:
        return name, {"status": "unavailable", "items": []}
    except asyncio.TimeoutError:
        log.warning("today: source %s timed out after %.1fs", name, timeout)
        return name, {"status": "timeout", "items": []}
    except Exception as e:  # noqa: BLE001 - the boundary this module exists for
        log.warning("today: source %s failed (%s)", name, type(e).__name__)
        return name, {"status": "error", "items": []}
    return name, {"status": "ok", "items": items}


def _local_now(now: datetime | None, tz: tzinfo | None) -> datetime:
    if now is None:
        from hub import alarms
        now = datetime.now(tz or alarms.TZ)
    return now if now.tzinfo else now.astimezone()


async def build(now: datetime | None = None, *, tz: tzinfo | None = None, sources: dict[str, Source] | None = None,
                timeout: float = SOURCE_TIMEOUT_S) -> dict:
    """The Today snapshot. ``sources`` replaces the whole table (tests); otherwise built-ins + registered ones."""
    now = _local_now(now, tz)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    ctx = Ctx(now=now, start=start, end=start + timedelta(days=1))
    if sources is None:
        table: dict[str, Source | None] = {n: None for n in OPTIONAL_SOURCES}
        table.update(_BUILTIN)
        table.update(_registered)
    else:
        table = dict(sources)
    done = await asyncio.gather(*(_run(n, f, ctx, timeout) for n, f in table.items()))
    return {"date": now.date().isoformat(), "generated": now.isoformat(), "sources": dict(done)}
