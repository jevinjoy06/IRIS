"""Conversation continuity: one live thread, many sockets.

Facts/settings/activity are hub-wide, but the *conversation* used to be per
WebSocket. This module owns the "active conversation" for a user (design for
multi-user later: everything is keyed by ``user_id``, default ``"owner"``):

* A new socket ATTACHES to the live conversation if one has sockets, else to
  the user's most recent session when its last turn is newer than the
  ``conversation_resume_minutes`` setting, else starts a new session.
* Several sockets can be attached at once. ``Conversation.fan`` is a ws-like
  object whose ``send_json`` broadcasts to every attached socket, so the brain,
  the risk gate and ask_user keep talking to "a ws" while every UI mirrors.
* Turns serialize per conversation: while one runs, another socket's message
  is refused with "IRIS is busy on <device>".
* Short-term safety (injected-content taint, pending confirmations) is
  per-connection: a socket that becomes the first on a session starts clean.

Pure bookkeeping + memory calls; no server import (server.py drives it).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from hub import memory, settings
from hub.tools import ask_user

log = logging.getLogger("iris.conversation")

DEFAULT_USER = "owner"
# Diagnostic threads (scripts/live_devices_check.py) live under their own user id so they can
# never become, or be mistaken for, the owner's shared "active conversation".
TEST_USER = "live-test"
TEST_LABEL_PREFIX = "LIVE-TEST"
HISTORY_REPLAY = 30  # turns sent to a client on attach so its UI shows the thread


class Fan:
    """ws-like broadcaster over a conversation's sockets (what the brain sees)."""

    is_fan = True

    def __init__(self, conv: "Conversation") -> None:
        self._conv = conv
        self.origin: Any = None  # socket that started the running turn

    async def send_json(self, msg: dict) -> None:
        conv = self._conv
        targets = list(conv.sockets)
        if msg.get("type") == "audio":
            # Speech plays where the user spoke (or where a handoff moved it), not on every device in the room.
            if conv.audio_ws in conv.sockets:
                keep = conv.audio_ws
            else:
                keep = self.origin if self.origin in conv.sockets else (targets[0] if targets else None)
            targets = [keep] if keep is not None else []
        for sock in targets:
            try:
                await sock.send_json(msg)
            except Exception as e:  # noqa: BLE001 - one dead socket must not break the rest
                log.info("fan-out to a socket failed: %s", e)


class Conversation:
    def __init__(self, session_id: str, user_id: str) -> None:
        self.session_id = session_id
        self.user_id = user_id
        self.sockets: dict[Any, str] = {}  # ws -> device display name
        self.fan = Fan(self)
        self.turn_count = 0
        self.busy_device: str | None = None  # device running the in-flight turn
        self.retired: str | None = None      # session id replaced by the last rotate()
        self.turn: Any = None                # asyncio.Task of the in-flight turn
        self.audio_ws: Any = None            # socket a handoff moved spoken output to (R2-01); cleared when another device starts a turn

    @property
    def devices(self) -> list[str]:
        return list(dict.fromkeys(self.sockets.values()))

    def try_begin_turn(self, ws: Any) -> str | None:
        """Claim the conversation for ``ws``. None on success, else the busy device name."""
        if self.busy_device is not None:
            return self.busy_device
        self.busy_device = self.sockets.get(ws, "another device")
        self.fan.origin = ws
        if self.audio_ws is not ws:
            self.audio_ws = None
        return None

    def end_turn(self) -> None:
        self.busy_device = None

    async def broadcast(self, msg: dict, exclude: Any = None) -> None:
        for sock in list(self.sockets):
            if sock is exclude:
                continue
            try:
                await sock.send_json(msg)
            except Exception as e:  # noqa: BLE001
                log.info("broadcast to a socket failed: %s", e)


# Off-the-record: sessions whose turns are not stored and from which nothing is learned.
# Context for follow-ups lives only in this process (cleared when the mode ends).
_off_record: dict[str, list[dict]] = {}
_EPHEMERAL_MAX = 40


def set_off_record(session_id: str, enabled: bool) -> None:
    if enabled:
        _off_record.setdefault(session_id, [])
    else:
        _off_record.pop(session_id, None)


def is_off_record(session_id: str) -> bool:
    return session_id in _off_record


def ephemeral_history(session_id: str) -> list[dict]:
    return list(_off_record.get(session_id, []))


def add_ephemeral(session_id: str, role: str, content: str) -> None:
    buf = _off_record.get(session_id)
    if buf is not None and content:
        buf.append({"role": role, "content": content})
        del buf[:-_EPHEMERAL_MAX]


_live: dict[str, Conversation] = {}      # session_id -> Conversation (has >= 1 socket)
_by_ws: dict[Any, Conversation] = {}     # socket -> its conversation


def get(ws: Any) -> Conversation | None:
    return _by_ws.get(ws)


def live_for_user(user_id: str = DEFAULT_USER) -> Conversation | None:
    for conv in _live.values():
        if conv.user_id == user_id:
            return conv
    return None


def resume_window_s() -> float:
    try:
        return float(settings.get("conversation_resume_minutes")) * 60.0
    except Exception as e:  # noqa: BLE001 - settings trouble must not block connecting
        log.warning("resume window unreadable, using 120 min: %s", e)
        return 120 * 60.0


def _fresh_session(user_id: str) -> str:
    """Start a new session, retiring the user's previous one if it is still open/warm."""
    prev = memory.get_resumable_session(float("inf"), user_id)
    if prev and prev not in _live:
        memory.close_session(prev, None)
    return memory.start_session(user_id)


def _resolve_target(resume: str | None, user_id: str) -> tuple[str, bool]:
    """Pick the session a socket should join. Returns (session_id, resumed)."""
    if resume == "new":
        return _fresh_session(user_id), False
    if isinstance(resume, str) and resume:
        sess = memory.get_session(resume)
        if sess is not None and (sess.get("user_id") or DEFAULT_USER) == user_id:
            return resume, True
        log.info("hello resume %r unknown; falling back to automatic choice", resume[:40])
    live = live_for_user(user_id)
    if live is not None:
        return live.session_id, True
    sid = memory.get_resumable_session(resume_window_s(), user_id)
    if sid is not None:
        return sid, True
    return _fresh_session(user_id), False


def attach(ws: Any, device_name: str | None, resume: str | None = None,
           user_id: str = DEFAULT_USER) -> tuple[Conversation, bool]:
    """Join ``ws`` to a conversation (detaching it from any current one first)."""
    if resume == "new":
        # "New conversation" starts a fresh thread for everyone attached: the live
        # conversation's sockets move together, so the mirrors stay in sync.
        cur = _by_ws.get(ws) or live_for_user(user_id)
        if cur is not None and cur.busy_device is None:
            old = cur.session_id
            rotate(cur)
            cur.sockets.setdefault(ws, device_name or "unknown device")
            _by_ws[ws] = cur
            cur.retired = old
            return cur, False
    detach(ws)
    sid, resumed = _resolve_target(resume, user_id)
    conv = _live.get(sid)
    if conv is None:
        conv = Conversation(sid, user_id)
        _live[sid] = conv
        # First socket on this session: short-term safety state starts clean, so a
        # reconnect/other device never inherits another connection's taint.
        from hub.agent import taint
        taint.clear(sid)
        if resumed:
            memory.reopen_session(sid)
        conv.turn_count = sum(1 for t in memory.get_recent_turns(sid, 1000) if t["role"] == "user")
    conv.sockets[ws] = device_name or "unknown device"
    _by_ws[ws] = conv
    return conv, resumed


def is_test_label(label: str | None) -> bool:
    return isinstance(label, str) and label.startswith(TEST_LABEL_PREFIX)


def normalize_test_label(label: str | None) -> str:
    """Only a LIVE-TEST label can be set through the wire; clean and bound it."""
    clean = "".join(ch for ch in str(label or "") if ch.isalnum() or ch in " ._:-")[:60].strip()
    return clean if clean.startswith(TEST_LABEL_PREFIX) else (TEST_LABEL_PREFIX + " " + clean).strip()


def attach_isolated(ws: Any, device_name: str | None, label: str | None) -> Conversation:
    """Move ``ws`` onto a brand-new labelled thread of its own (hello isolated).

    The owner's live conversation is not touched, its other sockets are not moved, and the new
    thread is invisible to ``live_for_user("owner")`` / automatic resume.
    """
    cur = _by_ws.get(ws)
    name = device_name or (cur.sockets.get(ws) if cur is not None else None)
    detach(ws)
    sid = memory.start_session(TEST_USER)
    memory.label_session(sid, normalize_test_label(label))
    conv = Conversation(sid, TEST_USER)
    _live[sid] = conv
    from hub.agent import taint
    taint.clear(sid)
    conv.sockets[ws] = name or "unknown device"
    _by_ws[ws] = conv
    return conv


def rename_device(ws: Any, device_name: str) -> None:
    conv = _by_ws.get(ws)
    if conv is not None and device_name:
        conv.sockets[ws] = device_name


def detach(ws: Any) -> Conversation | None:
    """Remove ``ws``. When it was the last socket the live conversation ends:
    pending questions are cancelled and an unused session row is dropped, else warm."""
    conv = _by_ws.pop(ws, None)
    if conv is None:
        return None
    conv.sockets.pop(ws, None)
    if not conv.sockets:
        _live.pop(conv.session_id, None)
        set_off_record(conv.session_id, False)  # scratch context never outlives the conversation
        ask_user.cancel_for_ws(conv.fan)
        try:
            if not memory.delete_empty_session(conv.session_id):
                sess = memory.get_session(conv.session_id)
                if conv.user_id == TEST_USER:
                    memory.close_session(conv.session_id, None)  # never resumable by anyone
                elif sess and sess.get("status") == "open":
                    memory.set_session_warm(conv.session_id)
        except Exception as e:  # noqa: BLE001 - bookkeeping only
            log.warning("detach bookkeeping failed: %s", e)
    return conv


def rotate(conv: Conversation) -> str:
    """The conversation was closed (goodbye / idle timeout): move its sockets to a
    brand-new session and return its id."""
    old = conv.session_id
    conv.retired = old
    if not memory.delete_empty_session(old):
        memory.close_session(old, None)
    new = memory.start_session(conv.user_id)
    _live.pop(old, None)
    carry_off_record = is_off_record(old)  # privacy mode survives rotation (fail closed)
    set_off_record(old, False)
    if carry_off_record:
        set_off_record(new, True)
    conv.session_id = new
    conv.turn_count = 0
    _live[new] = conv
    return new


def _iso_local(ts: str | None) -> str:
    try:
        return datetime.fromisoformat(ts).astimezone().strftime("%H:%M")
    except (TypeError, ValueError):
        return ""


def snapshot(conv: Conversation, resumed: bool) -> dict:
    """The ``conversation`` frame a socket gets when it attaches/switches."""
    turns = memory.get_recent_turns(conv.session_id, HISTORY_REPLAY)
    sess = memory.get_session(conv.session_id) or {}
    return {
        "type": "conversation",
        "session_id": conv.session_id,
        "resumed": resumed,
        "off_record": is_off_record(conv.session_id),
        "label": sess.get("label"),
        "devices": conv.devices,
        "history": [{"role": t["role"], "text": t["content"], "device": t.get("device"),
                     "at": t["created_at"]} for t in turns],
    }


def previous_turn_note(session_id: str, current_device: str | None) -> str:
    """One line for the model: where/when the latest earlier user turn came from,
    only when that was another device (empty otherwise)."""
    users = [t for t in memory.get_recent_turns(session_id, 40) if t["role"] == "user"]
    if not users:
        return ""
    last = users[-1]
    dev = last.get("device")
    if not dev or dev == current_device:
        return ""
    when = _iso_local(last.get("created_at"))
    return (f"\n\n## Conversation continuity\nThis conversation is shared across devices. "
            f"Previous turn from {dev}{' at ' + when if when else ''}; "
            f"the current message is from {current_device or 'another device'}.")


def list_for_api(limit: int = 20, user_id: str = DEFAULT_USER) -> list[dict]:
    live = {c.session_id: c for c in _live.values() if c.user_id == user_id}
    out = memory.list_conversations(limit=limit, user_id=user_id)
    for item in out:
        conv = live.get(item["session_id"])
        item["live"] = conv is not None
        if conv is not None:
            item["connected_devices"] = conv.devices
    return out


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def announce_busy(conv: Conversation) -> dict:
    return {"type": "error", "text": f"IRIS is busy on {conv.busy_device}. Try again in a moment.",
            "code": "busy", "busy_device": conv.busy_device}


