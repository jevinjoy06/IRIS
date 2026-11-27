"""Plays: small deterministic proactive behaviours (trigger -> read data -> template -> surface).

``REGISTRY`` is an append-only list of play classes, one line per play. ``build_plays`` instantiates
them (a few take injected seams for tests). Docs: docs/PROACTIVITY.md.
"""
from __future__ import annotations

from typing import Any, Callable

from hub.proactive.plays.base import Candidate, Draft, Play
from hub.proactive.plays.cards_due import CardsDue
from hub.proactive.plays.device_health import BatteryLow, DeviceOffline
from hub.proactive.plays.eod import EndOfDay
from hub.proactive.plays.mail_digest import MailDigest
from hub.proactive.plays.lecture_capture import LectureCapture
from hub.proactive.plays.morning import MorningBriefing
from hub.proactive.plays.premeeting import PreMeeting
from hub.proactive.plays.taskdone import TaskDone, WatchPlay

REGISTRY: list[type[Play]] = [
    MorningBriefing,   # A1  Q3
    PreMeeting,        # C1  Q4
    TaskDone,          # D1  Q5
    WatchPlay,         # D2  Q5
    EndOfDay,          # A2/D6 Q6
    BatteryLow,        # E1  Q7
    DeviceOffline,     # E3  Q7
    CardsDue,          # B7  flashcards due (study focus holds it)
    MailDigest,        # R2-03 M3 morning mail digest (off by default)
    LectureCapture,    # R2-04 P2  offer a lecture summary after class (off by default)
]


def build_plays(*, poll_fn: Callable[[str, str], Any] | None = None, git_fn: Callable | None = None) -> list[Play]:
    """One instance of every registered play. ``poll_fn``/``git_fn`` are test seams."""
    out: list[Play] = []
    for cls in REGISTRY:
        if cls in (TaskDone, WatchPlay):
            out.append(cls(poll_fn=poll_fn))
        elif cls is EndOfDay:
            out.append(cls(git_fn=git_fn))
        else:
            out.append(cls())
    return out


__all__ = ["REGISTRY", "build_plays", "Play", "Candidate", "Draft"]
