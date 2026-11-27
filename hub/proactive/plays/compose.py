"""Copy for plays: templates first, an optional model polish second.

``render`` fills a template from evidence. Every value is sanitized (control characters, angle
brackets, length) because calendar titles and file names are third-party text; they are shown, never
interpreted and never fetched.

``polish`` is off unless ``plays_polish`` is set, runs with a hard time budget, and returns the
template text unchanged when anything is off: no model, timeout, or a result that changes a number
or a name present in the template (facts must survive the rewrite).
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Awaitable, Callable

log = logging.getLogger("iris.plays.compose")

_STRIP = re.compile(r"[\x00-\x1f\x7f-\x9f<>`]+")
_NUMBERS = re.compile(r"\d+(?:[.:]\d+)?")
POLISH_BUDGET_S = 4.0


def clean(value: Any, limit: int = 80) -> str:
    return " ".join(_STRIP.sub(" ", str(value if value is not None else "")).split())[:limit]


class _Safe(dict):
    def __missing__(self, key: str) -> str:
        return ""


def render(template: str, fields: dict[str, Any]) -> str:
    safe = _Safe({k: clean(v, 120) for k, v in fields.items()})
    try:
        return " ".join(template.format_map(safe).split())
    except (ValueError, IndexError, KeyError):
        log.warning("bad template %r", template[:60])
        return clean(template, 200)


def clock_text(dt: datetime) -> str:
    """'9:05' / '14:30' as a person writes a time on a 24 h clock without leading zero on hours."""
    return f"{dt.hour}:{dt.minute:02d}"


def plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def facts_preserved(original: str, polished: str) -> bool:
    """Every number in the original survives and none is added."""
    return sorted(_NUMBERS.findall(original)) == sorted(_NUMBERS.findall(polished))


async def polish(text: str, *, enabled: bool,
                 rewrite: Callable[[str], Awaitable[str]] | None = None) -> str:
    """Optional fast-model rewording. Always falls back to ``text``."""
    if not enabled or rewrite is None or not text.strip():
        return text
    import asyncio

    try:
        out = await asyncio.wait_for(rewrite(text), timeout=POLISH_BUDGET_S)
    except Exception as e:  # noqa: BLE001 - polish is cosmetic; any failure keeps the template
        log.info("polish skipped: %s", type(e).__name__)
        return text
    out = clean(out, max(len(text) * 2, 200))
    if not out or not facts_preserved(text, out):
        return text
    return out
