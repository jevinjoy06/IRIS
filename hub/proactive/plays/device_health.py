"""E1 device battery low and E3 device offline, from device-agent context frames.

E1: each device frame may carry ``battery_percent`` / ``plugged`` (clients/laptop/context_sensor.py).
The hub's own ``SignalEvaluator`` (hysteresis: alert under 15 %, clear above 20 % or when plugged in)
runs per device on a device-shaped reading, so the thresholds are the same ones the hub applies to
itself. One alert per device per 30 minutes; at 5 % or less it is critical (exempt from the budget).

E3: a device that was ACTIVE (last frame idle < 5 minutes) disconnects and has not come back after
10 minutes, outside quiet hours. A device that was idle when it vanished (it went to sleep) is silent.

Settings: quiet hours via the router. Tables: play_fires. Old clients without the new fields still work.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from hub.proactive.plays import compose
from hub.proactive.plays.base import Candidate, Draft, Play
from hub.proactive.sensors.system import SignalEvaluator, Thresholds

CRITICAL_PCT = 5.0
OFFLINE_AFTER_S = 10 * 60.0
ACTIVE_IDLE_S = 5 * 60.0
OFFLINE_FORGET_S = 6 * 3600.0


class BatteryLow(Play):
    id = "battery_low"
    name = "Laptop battery low"
    area = "Machines"
    default = "on"
    cooldown_s = 30 * 60.0
    daily_cap = 0
    max_age_s = 10 * 60.0
    subscribes = ()

    def __init__(self) -> None:
        self._eval: dict[str, SignalEvaluator] = {}

    def when(self, state: Any, now: datetime) -> list[Candidate]:
        out = []
        seen = state.seen_devices()
        for did, ctx in state.contexts().items():
            if not isinstance(ctx, dict) or ctx.get("stale"):
                continue
            pct, plugged = ctx.get("battery_percent"), ctx.get("plugged")
            if pct is None or plugged is None:
                continue
            ev = self._eval.setdefault(did, SignalEvaluator(Thresholds(cooldown_s=0.0)))
            reading = {"system": {"battery_percent": pct}, "battery_plugged": plugged}
            for sig in ev.evaluate(reading, now.timestamp()):
                if sig.get("key") == "battery_low":
                    name = (seen.get(did) or {}).get("name") or did
                    out.append(Candidate(key=f"{did}", data={"device": did, "name": name, "pct": pct}))
        return out

    def compose(self, cand: Candidate, ev: dict[str, Any]) -> Draft | None:
        name = compose.clean(ev["name"], 40)
        pct = int(round(ev["pct"]))
        return Draft(
            title=f"{name} battery low", body=f"{pct} percent and not charging.", level="warn", tier="interrupt",
            critical=ev["pct"] <= CRITICAL_PCT,
            why=f"{name} reported {pct} percent battery while unplugged; IRIS warns under 15 percent.",
            speech=f"{name} is at {pct} percent and not charging.",
            actions=[{"id": "dismiss", "label": "Got it"}])


class DeviceOffline(Play):
    id = "device_offline"
    name = "Device dropped off"
    area = "Machines"
    default = "on"
    cooldown_s = 6 * 3600.0
    daily_cap = 3
    max_age_s = OFFLINE_FORGET_S
    subscribes = ()

    def _gone(self, state: Any, now: datetime) -> list[tuple[str, dict]]:
        out = []
        for did, rec in state.seen_devices().items():
            gone = rec.get("gone_since")
            if rec.get("connected") or gone is None:
                continue
            idle = rec.get("idle_at_drop")
            if idle is None or idle >= ACTIVE_IDLE_S:
                continue  # idle-then-gone is a sleeping laptop: silent
            out.append((did, rec))
        return out

    def when(self, state: Any, now: datetime) -> list[Candidate]:
        if state.in_quiet_hours(now):
            return []
        out = []
        for did, rec in self._gone(state, now):
            age = (now - rec["gone_since"]).total_seconds()
            if OFFLINE_AFTER_S <= age <= OFFLINE_FORGET_S:
                out.append(Candidate(key=f"{did}:{rec['gone_since'].isoformat()}",
                                     data={"device": did, "name": rec["name"], "minutes": int(age // 60)}))
        return out

    def next_due(self, state: Any, now: datetime) -> datetime | None:
        due = [rec["gone_since"] + timedelta(seconds=OFFLINE_AFTER_S) for _, rec in self._gone(state, now)
               if rec["gone_since"] + timedelta(seconds=OFFLINE_AFTER_S) > now]
        return min(due) if due else None

    def compose(self, cand: Candidate, ev: dict[str, Any]) -> Draft | None:
        name = compose.clean(ev["name"], 40)
        return Draft(
            title=f"{name} dropped off", level="info", tier="card",
            body=f"It disconnected about {compose.plural(ev['minutes'], 'minute')} ago while you were using it "
                 "and has not come back.",
            why=f"{name} went offline while active and stayed gone for 10 minutes. A device that was idle "
                "when it disconnected (asleep) never triggers this.",
            actions=[{"id": "dismiss", "label": "Got it"}])
