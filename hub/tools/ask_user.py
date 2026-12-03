"""ask_user — let the agent ask a clarifying question mid-task.

The question is sent as a normal assistant reply (``token`` + ``done``, plus
TTS audio when available) so every existing client shows/speaks it. The
next ``message`` with words from the asking socket, the owner or the voice
pipeline (server.py ``_task_answer`` decides, then calls ``deliver``) is routed
here instead of starting a new turn, which is what unblocks the task.
"""
from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any

log = logging.getLogger("iris.ask_user")

DEFAULT_TIMEOUT_S = 120

_waiting: dict[int, tuple[Any, asyncio.Future]] = {}


def is_waiting(ws: Any) -> bool:
    entry = _waiting.get(id(ws))
    return entry is not None and entry[0] is ws and not entry[1].done()


def deliver(ws: Any, text: str) -> bool:
    """Hand a user message to a pending question on ``ws``. True if consumed."""
    entry = _waiting.get(id(ws))
    if entry is None or entry[0] is not ws or entry[1].done():
        return False
    entry[1].set_result(text)
    return True


def cancel_for_ws(ws: Any) -> None:
    """Socket closed: fail any pending question immediately."""
    entry = _waiting.pop(id(ws), None)
    if entry is not None and entry[0] is ws and not entry[1].done():
        entry[1].set_result(None)


async def _speak(ws: Any, text: str) -> None:
    try:
        from hub import tts
        if not tts.available():
            return
        wav = await asyncio.get_running_loop().run_in_executor(None, tts.synthesize_wav, text)
        if not wav:
            return
        await ws.send_json({"type": "audio", "format": "wav",
                            "data": base64.b64encode(wav).decode("ascii")})
    except Exception as e:  # speech is best-effort; the text already went out
        log.warning("ask_user tts failed: %s", e)


async def ask(ws: Any, question: str, timeout: float = DEFAULT_TIMEOUT_S) -> dict:
    """Send ``question`` and wait for the user's reply."""
    if not isinstance(question, str) or not question.strip():
        return {"ok": False, "error": "question is required"}
    if ws is None:
        return {"ok": False, "error": "nobody is connected to answer — decide with your best "
                                      "judgment if it's safe, otherwise stop and report"}
    if is_waiting(ws):
        return {"ok": False, "error": "already waiting on another question"}
    from hub import events
    future: asyncio.Future = asyncio.get_running_loop().create_future()
    _waiting[id(ws)] = (ws, future)
    try:
        await ws.send_json({"type": "token", "text": question.strip()})
        await ws.send_json({"type": "done"})
        asyncio.create_task(_speak(ws, question.strip()))
        events.set_state("attention")
        answer = await asyncio.wait_for(future, timeout=timeout)
    except asyncio.TimeoutError:
        return {"ok": False, "error": f"no answer within {int(timeout)}s"}
    except Exception as e:
        return {"ok": False, "error": f"could not ask: {e}"}
    finally:
        entry = _waiting.get(id(ws))
        if entry is not None and entry[1] is future:
            _waiting.pop(id(ws), None)
        events.set_state("thinking")
    if answer is None:
        return {"ok": False, "error": "user disconnected before answering"}
    return {"ok": True, "answer": answer}
