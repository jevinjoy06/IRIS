"""NF-17 latency masking: one spoken progress line when a tool runs long on a voice turn.

``ProgressLines.tool_started`` arms a timer (default 1.5 s); if the tool is still running when it
fires, a single ``{"type": "progress", "text": "Checking your calendar."}`` frame is sent. At most
one line per turn, and never on typed turns. Pure asyncio; the sender is injected.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

from hub.persona import lines

log = logging.getLogger("iris.progress")

DELAY_S = 1.5
DEFAULT_LINE = lines.variants("progress.default")[0].text

# Longest prefix wins.
_PHRASES: tuple[tuple[str, str], ...] = (
    ("calendar_", "Checking your calendar."),
    ("gcal_", "Checking your calendar."),
    ("email_", "Checking your email."),
    ("gmail_", "Checking your email."),
    ("gtasks_", "Checking your tasks."),
    ("gdrive_", "Looking in your Drive."),
    ("web_search", "Searching the web."),
    ("web_fetch", "Reading that page."),
    ("web_browse", "Reading that page."),
    ("file_search", "Searching your files."),
    ("github", "Checking GitHub."),
    ("course_", "Checking your course info."),
    ("system_info", "Checking your system."),
    ("run_python", "Running that."),
    ("execute_command", "Running that."),
)


def phrase_for(tool: str, session_id: str | None = None) -> str:
    for prefix, line in _PHRASES:
        if tool.startswith(prefix):
            return line
    return lines.pick("progress.default", session_id=session_id)


class ProgressLines:
    def __init__(self, send: Callable[[dict], Awaitable[None]], *, voice: bool, delay: float = DELAY_S) -> None:
        self._send = send
        self.voice = voice
        self.delay = delay
        self.spoken = False
        self._timer: asyncio.Task | None = None

    def tool_started(self, tool: str) -> None:
        if not self.voice or self.spoken or self._timer is not None:
            return
        self._timer = asyncio.get_running_loop().create_task(self._fire(tool))

    def tool_finished(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    async def _fire(self, tool: str) -> None:
        try:
            await asyncio.sleep(self.delay)
            self.spoken = True
            await self._send({"type": "progress", "text": phrase_for(tool)})
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - a masking nicety must never hurt the turn
            log.info("progress line not sent: %s", e)
        finally:
            self._timer = None
