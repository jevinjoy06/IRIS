"""Per-day / per-tier rate limits and the name cool-off (design 3.3 "Limits").

In-memory with an injectable clock. Defaults: <= 5 purpose-bound person lookups per day, <= 2 on the same
name per 7 days, 24 h cool-off on a name after any decline or drift stop involving it.
"""
from __future__ import annotations

import re
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Callable

from hub.research.policy import normalize
from hub.research.policy.tiers import Tier

DEFAULT_DAILY: dict[str, int] = {
    Tier.PURPOSE_BOUND.value: 5,
    Tier.PUBLIC.value: 200,
    Tier.OWNER.value: 500,
}
SAME_NAME_LIMIT = 2
SAME_NAME_WINDOW = timedelta(days=7)
COOLOFF = timedelta(hours=24)


def name_key(name: str | None) -> str | None:
    if not name:
        return None
    toks = sorted(t for t in re.split(r"[\s,.]+", normalize.base_clean(name)) if t)
    return " ".join(toks) or None


class RateLimiter:
    def __init__(self, *, clock: Callable[[], datetime] | None = None, daily: dict[str, int] | None = None) -> None:
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.daily = {**DEFAULT_DAILY, **(daily or {})}
        self._lock = threading.Lock()
        self._uses: dict[str, list[datetime]] = defaultdict(list)       # tier -> timestamps
        self._names: dict[str, list[datetime]] = defaultdict(list)      # name key -> timestamps
        self._cool: dict[str, datetime] = {}                            # name key -> until

    def _day_start(self, now: datetime) -> datetime:
        return now.replace(hour=0, minute=0, second=0, microsecond=0)

    def check(self, tier: Tier | str, name: str | None = None) -> tuple[bool, str | None, dict]:
        """(ok, reason_code, detail). Does not consume a slot; call ``record`` when the work starts."""
        t = tier.value if isinstance(tier, Tier) else str(tier)
        now = self._clock()
        key = name_key(name)
        with self._lock:
            if key and self._cool.get(key) and now < self._cool[key]:
                return False, "cooloff", {"until": self._cool[key].isoformat()}
            limit = self.daily.get(t)
            if limit is not None:
                used = sum(1 for ts in self._uses[t] if ts >= self._day_start(now))
                if used >= limit:
                    return False, "rate_limit", {"limit": limit, "used": used}
            if key and t == Tier.PURPOSE_BOUND.value:
                recent = sum(1 for ts in self._names[key] if now - ts < SAME_NAME_WINDOW)
                if recent >= SAME_NAME_LIMIT:
                    return False, "same_name", {"limit": SAME_NAME_LIMIT}
        return True, None, {}

    def record(self, tier: Tier | str, name: str | None = None) -> None:
        t = tier.value if isinstance(tier, Tier) else str(tier)
        now = self._clock()
        key = name_key(name)
        with self._lock:
            self._uses[t] = [ts for ts in self._uses[t] if now - ts < timedelta(days=2)] + [now]
            if key and t == Tier.PURPOSE_BOUND.value:
                self._names[key] = [ts for ts in self._names[key] if now - ts < SAME_NAME_WINDOW] + [now]

    def cool_off(self, name: str | None) -> None:
        key = name_key(name)
        if key:
            with self._lock:
                self._cool[key] = self._clock() + COOLOFF

    def in_cool_off(self, name: str | None) -> bool:
        key = name_key(name)
        with self._lock:
            return bool(key and self._cool.get(key) and self._clock() < self._cool[key])
