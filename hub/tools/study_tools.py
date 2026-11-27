"""NF-03 study tools: ``study_start``, ``study_stop``, ``study_report`` (voice-started blocks, hours per course).

Side effects go through ``HOOKS`` so tests inject fakes: do-not-disturb on the device that asked, a real alarm
at the end of the block, and the end-of-block reflection appended to the course's resume note in the notes vault.
A failing hook never fails the tool; it comes back as a warning. Egress class: local.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Awaitable, Callable

from hub.study import courses, sessions

log = logging.getLogger("iris.study")

TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "study_start",
        "description": "Start a timed study block for a course ('start a 45 minute block for linear algebra'). Turns "
                       "do-not-disturb on, rings a real alarm when the time is up, and logs the hours to the course.",
        "parameters": {"type": "object", "properties": {
            "course": {"type": "string", "description": "Course code or name, e.g. 'MATH 2414' or 'linear algebra'"},
            "minutes": {"type": "integer", "description": "Block length in minutes (default 45, max 480)"},
        }, "required": ["course"]}}},
    {"type": "function", "function": {
        "name": "study_stop",
        "description": "End the running study block and log the time. Ask the user 'what did you finish, and where are "
                       "you stuck?' and pass the answer as reflection; it is saved to the course's resume note.",
        "parameters": {"type": "object", "properties": {
            "reflection": {"type": "string", "description": "The user's answer: what they finished and where they are stuck"},
        }, "required": []}}},
    {"type": "function", "function": {
        "name": "study_report",
        "description": "Study hours per course for this week (or weeks_back weeks ago), from the user's own logged blocks.",
        "parameters": {"type": "object", "properties": {
            "weeks_back": {"type": "integer", "description": "0 = this week (default), 1 = last week, ..."},
        }, "required": []}}},
]
STUDY_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)


async def _dnd(on: bool, device: str | None) -> bool:
    from hub.tools import devtools
    r = await devtools.run("set_setting", {"setting": "do_not_disturb", "value": "on" if on else "off"}, device)
    return bool(r.get("ok"))


def _ring(label: str, minutes: int, device: str | None) -> int | None:
    from hub import alarms
    r = alarms.add(label=label, when=f"in {minutes} minutes", device=device or "")
    return r.get("id") if r.get("ok") else None


def _cancel(alarm_id: int) -> None:
    from hub import alarms
    alarms.cancel(alarm_id)


def _resume(course: str, text: str) -> bool:
    from hub.connectors.notes import vault
    path = f"Courses/{course}/resume"
    line = f"- {datetime.now():%Y-%m-%d}: {text}"
    try:
        try:
            vault.append(path, line)
        except vault.NotesError:
            vault.create(path, f"# {course} resume\n\n{line}\n")
        return True
    except (vault.NotesError, OSError) as e:
        log.info("resume note not written: %s", e)
        return False


@dataclass
class Hooks:
    dnd: Callable[[bool, str | None], Awaitable[bool]] = _dnd
    ring: Callable[[str, int, str | None], int | None] = _ring
    cancel: Callable[[int], None] = _cancel
    resume: Callable[[str, str], bool] = _resume


HOOKS = Hooks()


async def _start(args: dict, device: str | None) -> dict:
    raw = " ".join(str(args.get("course") or "").split())
    found = courses.find_course(raw) if raw else None
    label = found["code"] if found else raw
    r = sessions.start(label, args.get("minutes", sessions.DEFAULT_MINUTES),
                       course_id=found["id"] if found else None)
    if not r["ok"]:
        return r
    warnings: list[str] = []
    try:
        if not await HOOKS.dnd(True, device):
            warnings.append("could not turn do-not-disturb on")
    except Exception as e:  # noqa: BLE001 - a device problem must not lose the logged block
        warnings.append(f"do-not-disturb failed: {type(e).__name__}")
    try:
        alarm = HOOKS.ring(f"Study block over: {label}", r["minutes"], device)
        if alarm is None:
            warnings.append("could not set the end-of-block alarm")
        else:
            sessions.set_alarm(r["id"], alarm)
    except Exception as e:  # noqa: BLE001
        warnings.append(f"end alarm failed: {type(e).__name__}")
    r["ends_in_minutes"] = r["minutes"]
    r["warnings"] = warnings
    return r


async def _stop(args: dict, device: str | None) -> dict:
    r = sessions.stop(args.get("reflection"))
    if not r["ok"]:
        return r
    warnings: list[str] = []
    try:
        if r.get("alarm_id") is not None:
            HOOKS.cancel(r["alarm_id"])
    except Exception as e:  # noqa: BLE001
        warnings.append(f"alarm not cancelled: {type(e).__name__}")
    try:
        await HOOKS.dnd(False, device)
    except Exception as e:  # noqa: BLE001
        warnings.append(f"do-not-disturb not cleared: {type(e).__name__}")
    if r.get("reflection"):
        try:
            if not HOOKS.resume(r["course"], r["reflection"]):
                warnings.append("resume note not written (is a notes vault set up?)")
        except Exception as e:  # noqa: BLE001
            warnings.append(f"resume note failed: {type(e).__name__}")
    r["warnings"] = warnings
    return r


def _report(args: dict) -> dict:
    wb = args.get("weeks_back", 0)
    wb = wb if isinstance(wb, int) and not isinstance(wb, bool) and 0 <= wb <= 52 else 0
    return {"ok": True, **sessions.weekly_totals(time.time(), wb)}


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    if name == "study_start":
        return await _start(a, origin_device_id)
    if name == "study_stop":
        return await _stop(a, origin_device_id)
    if name == "study_report":
        return _report(a)
    return {"ok": False, "error": f"unknown tool: {name}"}
