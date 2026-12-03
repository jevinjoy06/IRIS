"""R2-01 H2: the WebSocket side of cross-device handoff.

Out (hub -> receiving device's chat socket):
  ``handoff_offer``       {id, from, expires, artifacts:[{kind, value | name,size,sha256}]}  (file paths never leave the hub)
  ``handoff_items``       {id, items:[{kind:url|app, value}]}                               (after accept)
  ``handoff_file_start``  {id, index, name, size, sha256, chunks}
  ``handoff_file_chunk``  {id, index, seq, data}   base64, <= CHUNK_BYTES raw so a frame stays under MAX_FRAME_CHARS
  ``handoff_file_end``    {id, index}
  ``handoff_result``      {id, status}             to the offering device as well
In (from the receiving device only): ``handoff_accept`` {id}, ``handoff_decline`` {id}. A voice socket may only decline.

The offer is the owner's confirmation card: nothing is sent until the target accepts. Files are re-validated and
re-hashed at send time (allowlisted roots, protected paths, 25 MB, SHA-256 must still match). Accepting also moves the
conversation's spoken output to the accepting socket (``Conversation.audio_ws``).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
from pathlib import Path
from typing import Any

from hub import conversation, devices, handoff, pending_confirmations

log = logging.getLogger("iris.handoff")

CHUNK_BYTES = 96 * 1024          # base64 -> ~128K chars, well under server.MAX_FRAME_CHARS (256K)
_tasks: set[asyncio.Task] = set()


def offer_frame(offer: dict) -> dict:
    arts = [{k: v for k, v in a.items() if not (a["kind"] == "file" and k == "value")} for a in offer["artifacts"]]
    return {"type": "handoff_offer", "id": offer["id"], "from": offer["source"], "expires": offer["expires"],
            "artifacts": arts}


async def _send(ws: Any, frame: dict) -> bool:
    try:
        await ws.send_json(frame)
        return True
    except Exception as e:  # noqa: BLE001 - a dead socket must not break the caller
        log.info("handoff frame to a socket failed: %s", type(e).__name__)
        return False


async def deliver_offer(offer: dict) -> bool:
    """Push an offer to the target device's chat socket. False when the device is not connected."""
    ws = devices.get_chat_ws(offer["target"])
    if ws is None:
        return False
    return await _send(ws, offer_frame(offer))


def schedule_offer(offer: dict) -> None:
    """Fire-and-forget ``deliver_offer`` from sync code inside the event loop; a no-op when no loop is running."""
    try:
        task = asyncio.get_running_loop().create_task(deliver_offer(offer))
    except RuntimeError:
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def _read(path: str) -> bytes:
    return Path(path).read_bytes()


async def _send_file(ws: Any, offer_id: str, index: int, art: dict) -> str | None:
    """Send one file artifact; returns an error text or None."""
    try:
        fresh = await asyncio.to_thread(handoff.check_file, art["value"])     # roots, protected, size, hash again
    except handoff.HandoffError as e:
        return f"{art.get('name', 'file')}: {e}"
    if fresh["sha256"] != art["sha256"] or fresh["size"] != art["size"]:
        return f"{art.get('name', 'file')} changed after the offer; not sent"
    data = await asyncio.to_thread(_read, fresh["value"])
    if hashlib.sha256(data).hexdigest() != art["sha256"]:
        return f"{art.get('name', 'file')} changed while sending; not sent"
    chunks = [data[i:i + CHUNK_BYTES] for i in range(0, len(data), CHUNK_BYTES)] or [b""]
    ok = await _send(ws, {"type": "handoff_file_start", "id": offer_id, "index": index, "name": art["name"],
                          "size": art["size"], "sha256": art["sha256"], "chunks": len(chunks)})
    for seq, ch in enumerate(chunks):
        ok = ok and await _send(ws, {"type": "handoff_file_chunk", "id": offer_id, "index": index, "seq": seq,
                                     "data": base64.b64encode(ch).decode("ascii")})
    ok = ok and await _send(ws, {"type": "handoff_file_end", "id": offer_id, "index": index})
    return None if ok else "connection lost while sending"


def _move_audio(ws: Any) -> None:
    conv = conversation.get(ws)
    if conv is not None:
        conv.audio_ws = ws


async def _answer(ws: Any, data: dict, accept: bool) -> None:
    if accept and pending_confirmations.voice_originated(ws, data):      # voice can only deny
        await _send(ws, {"type": "error", "text": "a handoff cannot be accepted by voice; accept it on screen"})
        return
    offer_id = data.get("id")
    device = devices.get_device_id_for_chat_ws(ws)
    if not isinstance(offer_id, str) or not device:
        await _send(ws, {"type": "error", "text": "handoff reply needs an offer id from a registered device"})
        return
    try:
        offer = handoff.accept(offer_id, device) if accept else handoff.decline(offer_id, device)
    except handoff.HandoffError as e:
        await _send(ws, {"type": "error", "text": str(e)})
        return
    await _send(ws, {"type": "handoff_result", "id": offer_id, "status": offer["status"]})
    src = devices.get_chat_ws(offer["source"])
    if src is not None and src is not ws:
        await _send(src, {"type": "handoff_result", "id": offer_id, "status": offer["status"]})
    if not accept:
        return
    _move_audio(ws)
    # Items and files are carried out by the target's device agent (clients/laptop/agent.py) when it is connected:
    # it can write to Downloads and open things. Without one they go to the chat socket as before.
    agent = devices.get_agent_ws(device)
    out = agent if agent is not None else ws
    items = [{"kind": a["kind"], "value": a["value"]} for a in offer["artifacts"] if a["kind"] in ("url", "app")]
    if items:
        await _send(out, {"type": "handoff_items", "id": offer_id, "items": items})
    for i, art in enumerate(offer["artifacts"]):
        if art["kind"] != "file":
            continue
        err = await _send_file(out, offer_id, i, art)
        if err:
            await _send(ws, {"type": "error", "text": f"handoff: {err}"})


async def on_accept(ws: Any, data: dict, agent_state: dict) -> None:
    await _answer(ws, data, True)


async def on_decline(ws: Any, data: dict, agent_state: dict) -> None:
    await _answer(ws, data, False)


HANDLERS = {"handoff_accept": on_accept, "handoff_decline": on_decline}


async def dispatch(ws: Any, data: dict, agent_state: dict) -> None:
    handler = HANDLERS.get(str(data.get("type")))
    if handler is None:
        return
    try:
        await handler(ws, data, agent_state)
    except Exception:  # noqa: BLE001 - one bad handoff frame must not drop the client
        log.exception("handoff handler %s failed", data.get("type"))
