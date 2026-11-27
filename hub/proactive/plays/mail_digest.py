"""R2-03 M3 mail digest: one morning card with counts of urgent and needs-reply mail across Gmail and Outlook.

Off by default (it reads the owner's mail; the owner switches it on in Proactive). Deterministic triage only: no model,
no tools, nothing is sent, replied to or marked. Fires once a day inside ``briefing_window`` when the user is at the
machine, outside quiet hours. Local-only mode makes ``fetch_unified`` contact no provider, so the play stays silent.
Only counts and up to two sender display names (sanitised third-party text) reach the card; no subjects, no bodies.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Callable

from hub.persona import lines
from hub.proactive.plays import compose
from hub.proactive.plays.base import Candidate, Draft, Play

ACTIVE_IDLE_S = 15 * 60.0


def default_fetch() -> dict:
    """Blocking (the runner calls ``gather`` in a worker thread): bucket counts + urgent senders, or {}."""
    from hub.mail import triage, unify

    async def _go() -> dict:
        got = await unify.fetch_unified(limit=60)
        if not got["threads"]:
            return {}
        res = await triage.triage(got["threads"], use_model=False)
        urgent = res["buckets"]["urgent"] + res["buckets"]["needs_reply"]
        senders: list[str] = []
        for row in urgent:
            name = compose.clean(row.get("sender") or "", 30)
            if name and name not in senders:
                senders.append(name)
        return {"counts": res["counts"], "senders": senders[:2]}

    return asyncio.run(_go())


class MailDigest(Play):
    id = "mail_digest"
    name = "Morning mail digest"
    area = "Mail"
    default = "off"
    cooldown_s = 20 * 3600.0
    daily_cap = 1
    max_age_s = 2 * 3600.0
    subscribes = ()

    def __init__(self, fetch_fn: Callable[[], dict] | None = None) -> None:
        self._fetch = fetch_fn or default_fetch

    def when(self, state: Any, now: datetime) -> list[Candidate]:
        if not state.in_window("briefing_window", "06:00-11:00", now) or state.in_quiet_hours(now):
            return []
        idle = state.presence_lite().get("idle_s")
        if idle is None or idle > ACTIVE_IDLE_S:
            return []
        return [Candidate(key=now.date().isoformat())]

    def gather(self, cand: Candidate, state: Any) -> dict[str, Any]:
        try:
            return dict(self._fetch() or {})
        except Exception:  # noqa: BLE001 - a provider hiccup means no card today, never a crash
            return {}

    def compose(self, cand: Candidate, ev: dict[str, Any]) -> Draft | None:
        counts = ev.get("counts") or {}
        urgent, reply = int(counts.get("urgent") or 0), int(counts.get("needs_reply") or 0)
        if urgent + reply == 0:
            return None
        parts = []
        if urgent:
            parts.append(f"{urgent} urgent")
        if reply:
            parts.append(f"{reply} waiting for a reply")
        who = f" From {', '.join(ev['senders'])}." if ev.get("senders") else ""
        body = f"Mail: {' and '.join(parts)}.{who}"
        return Draft(
            title="Mail needs you", body=compose.clean(body, 200), level="info", tier="card",
            why="You switched on the morning mail digest; this counts urgent and needs-reply threads across your accounts.",
            speech=lines.pick("mail.count", n=urgent + reply),
            actions=[{"id": "dismiss", "label": "Later"}], sticky=False)
