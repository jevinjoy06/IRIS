"""In-memory registry of devices that can be targeted by cross-device commands.

Each device has up to two live connections:
- a chat session (the GUI/CLI the user talks to), and
- an agent connection (the background process that actually runs commands).

The hub itself is registered as an always-connected device with no WebSocket.
This module holds no persistent state; entries vanish when the process exits.
"""

from __future__ import annotations

import os
import re
import socket
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fastapi import WebSocket


# Self-reported identity strings are rendered into the LLM system prompt, so
# only a conservative charset and length are accepted. Anything else is
# rejected outright (the registration is a no-op), never sanitized or truncated.
_SAFE_IDENTITY = re.compile(r"[A-Za-z0-9._ -]{1,64}")


def _is_safe_identity(value: str) -> bool:
    # fullmatch, not match/$: "$" would accept a trailing newline.
    return _SAFE_IDENTITY.fullmatch(value) is not None


def _is_valid_registration(device_id: str, device_name: str | None) -> bool:
    if not device_id or not _is_safe_identity(device_id):
        return False
    return device_name is None or _is_safe_identity(device_name)


@dataclass
class DeviceEntry:
    device_id: str
    device_name: str | None = None
    chat_ws: WebSocket | None = None
    agent_ws: WebSocket | None = None
    is_hub: bool = False
    # Latest live context reported by the device agent ({window, process,
    # idle_s}); filled in by the proactive engine's context sensor.
    context: dict | None = None

    def is_live(self) -> bool:
        return self.is_hub or self.chat_ws is not None or self.agent_ws is not None


_devices: dict[str, DeviceEntry] = {}
# Secondary chat sockets that speak "as" a device without displacing its real chat
# connection (the live-device check tool). socket -> device_id; never makes a device live.
_aliases: dict[Any, str] = {}


def _notify() -> None:
    """Publish the current registry on the event bus (``devices`` topic).

    Done here rather than in server.py so every mutation path — chat, agent,
    hub self-registration — is covered without the callers remembering to.
    """
    from hub import events
    events.publish_devices(list_connected())


def _get_or_create(
    device_id: str, device_name: str | None, *, protect_hub_identity: bool = True
) -> DeviceEntry:
    """Fetch or create the entry for ``device_id``, updating its name.

    ``protect_hub_identity`` (default True) refuses to overwrite the name of
    an entry that is already the hub's own (``entry.is_hub``) — a chat or
    agent connection claiming the hub's device_id (e.g. a laptop-client
    chat session run on the hub machine itself) must not silently rename
    the hub's shared registry entry. ``register_hub_self`` passes False so
    it can still set/update the hub's own configured name.
    """
    entry = _devices.get(device_id)
    if entry is None:
        entry = DeviceEntry(device_id=device_id, device_name=device_name)
        _devices[device_id] = entry
    elif device_name is not None and not (protect_hub_identity and entry.is_hub):
        entry.device_name = device_name
    return entry


def register_hub_self() -> str:
    """Register the hub's own machine as an always-connected device.

    The hub's device_id is reserved. A chat connection may claim it only if
    it is genuinely local (loopback): that is a client run on the hub
    machine, which reports the same hostname and must be recognized as the
    hub's own chat session so default targeting works. A remote connection
    cannot claim it, and no agent ever can (the hub executes in-process, not
    over ``/ws/agent``). See ``register_chat`` / ``register_agent``.
    """
    device_id = socket.gethostname()
    device_name = os.environ.get("HUB_DEVICE_NAME", "hub")
    entry = _get_or_create(device_id, device_name, protect_hub_identity=False)
    entry.is_hub = True
    _notify()
    return device_id


def get_hub_device_id() -> str | None:
    for entry in _devices.values():
        if entry.is_hub:
            return entry.device_id
    return None


def _is_hub_id(device_id: str) -> bool:
    return device_id == get_hub_device_id()


def register_chat(
    device_id: str, device_name: str | None, ws: Any, *, is_local: bool = False
) -> None:
    """Attach chat connection ``ws`` to ``device_id``.

    Ignored for an empty ``device_id``, for a ``device_id``/``device_name``
    outside the safe identity charset, and for a claim of the hub's own
    device_id from a non-local connection. A socket re-registering under a
    new id is detached from its previous entry first.
    """
    if not _is_valid_registration(device_id, device_name):
        return
    if _is_hub_id(device_id) and not is_local:
        return
    _detach_chat(ws)
    _get_or_create(device_id, device_name).chat_ws = ws
    _notify()


def register_chat_alias(device_id: str, ws: Any, *, is_local: bool = False) -> bool:
    """Let ``ws`` speak as an ALREADY-LIVE device (origin resolution only).

    Unlike ``register_chat`` this never replaces the device's own chat socket, so a
    diagnostic client run on a machine cannot knock that machine's GUI off the registry.
    Refused for an unknown/offline device, an unsafe id, or the hub's id from a non-local peer.
    """
    if not _is_valid_registration(device_id, None):
        return False
    entry = _devices.get(device_id)
    if entry is None or not entry.is_live():
        return False
    if entry.is_hub and not is_local:
        return False
    _detach_chat(ws)
    _aliases[ws] = device_id
    return True


def _detach_chat(ws: Any) -> bool:
    changed = _aliases.pop(ws, None) is not None

    for entry in _devices.values():
        if entry.chat_ws is ws:
            entry.chat_ws = None
            changed = True
    return changed


def unregister_chat(ws: Any) -> None:
    if _detach_chat(ws):
        _notify()


def register_agent(device_id: str, device_name: str | None, ws: Any) -> None:
    """Attach agent connection ``ws`` to ``device_id``.

    Ignored for an empty ``device_id``, for a ``device_id``/``device_name``
    outside the safe identity charset, and, unconditionally, for the hub's
    own device_id. A socket re-registering under a new id is detached from
    its previous entry first.
    """
    if not _is_valid_registration(device_id, device_name) or _is_hub_id(device_id):
        return
    _detach_agent(ws)
    _get_or_create(device_id, device_name).agent_ws = ws
    _notify()


def _detach_agent(ws: Any) -> bool:
    changed = False
    for entry in _devices.values():
        if entry.agent_ws is ws:
            entry.agent_ws = None
            entry.context = None  # the context sensor lives in the agent process
            changed = True
    return changed


def unregister_agent(ws: Any) -> None:
    if _detach_agent(ws):
        _notify()


def set_context(device_id: str, context: dict | None) -> None:
    """Attach the latest live context to a device and publish the change."""
    entry = _devices.get(device_id)
    if entry is None:
        return
    entry.context = context
    _notify()


def get_device_id_for_chat_ws(ws: Any) -> str | None:
    for entry in _devices.values():
        if entry.chat_ws is ws:
            return entry.device_id
    return _aliases.get(ws)


def is_hub_device(device_id: str) -> bool:
    entry = _devices.get(device_id)
    return entry is not None and entry.is_hub


def refers_to_hub(ref: str | None) -> bool:
    """True when a model/user supplied device reference names the hub's own machine.

    Same matching as ``resolve_device`` (case-insensitive id, then device_name) but
    also true when a *client* on the hub machine registered the id in a different
    case (Windows reports COMPUTERNAME upper-case, ``socket.gethostname()`` does
    not), which makes ``resolve_device`` return that client's entry, not the hub's.
    Read-only uses only (``look``): ``is_hub_device`` stays exact because it gates
    command execution.
    """
    if not isinstance(ref, str) or not ref.strip():
        return False
    low = ref.strip().casefold()
    hub = next((e for e in _devices.values() if e.is_hub), None)
    if hub is None:
        return False
    if low in (hub.device_id.casefold(), (hub.device_name or "").casefold()):
        return True
    resolved, _err = resolve_device(ref)
    return resolved is not None and (is_hub_device(resolved)
                                     or resolved.casefold() == hub.device_id.casefold())


def get_chat_ws(device_id: str) -> Any:
    entry = _devices.get(device_id)
    return entry.chat_ws if entry is not None else None


def get_agent_ws(device_id: str) -> Any:
    entry = _devices.get(device_id)
    return entry.agent_ws if entry is not None else None


def is_connected(device_id: str) -> bool:
    entry = _devices.get(device_id)
    return entry is not None and entry.is_live()


def list_connected() -> list[dict]:
    """Return every device with a live connection, flagged by whether it can execute."""
    return [
        {
            "device_id": entry.device_id,
            "device_name": entry.device_name,
            "can_execute": entry.is_hub or entry.agent_ws is not None,
            "is_hub": entry.is_hub,
            "context": entry.context,
        }
        for entry in _devices.values()
        if entry.is_live()
    ]


def _describe_connected() -> str:
    live = list_connected()
    if not live:
        return "no devices are connected"
    return "connected devices: " + ", ".join(
        f"{d['device_id']} (name: {d['device_name'] or 'unnamed'})" for d in live
    )


def resolve_device(ref: str | None) -> tuple[str | None, str | None]:
    """Resolve a model/user supplied device reference to a connected device_id.

    Order: exact id, case-insensitive id, case-insensitive device_name, then a
    unique prefix, then a unique substring of id or name. Returns
    ``(device_id, None)`` or ``(None, error)``; the error lists the connected
    devices (id + name) so the model can retry. Only live devices match.
    """
    if not isinstance(ref, str) or not ref.strip():
        return None, "no device specified; " + _describe_connected()
    ref = ref.strip()
    live = [e for e in _devices.values() if e.is_live()]
    exact = next((e for e in live if e.device_id == ref), None)
    if exact is not None:
        return exact.device_id, None
    low = ref.lower()
    for pred in (
        lambda e: e.device_id.lower() == low,
        lambda e: (e.device_name or "").lower() == low,
        lambda e: e.device_id.lower().startswith(low) or (e.device_name or "").lower().startswith(low),
        lambda e: low in e.device_id.lower() or low in (e.device_name or "").lower(),
    ):
        hits = [e for e in live if pred(e)]
        if len(hits) == 1:
            return hits[0].device_id, None
        if len(hits) > 1:
            names = ", ".join(f"{e.device_id} (name: {e.device_name or 'unnamed'})" for e in hits)
            return None, (f"device reference '{ref}' is ambiguous; it matches: {names}. "
                          "Retry with the exact device_id")
    return None, f"device '{ref}' is not currently connected; {_describe_connected()}"


def reset_for_tests() -> None:
    """Clear all module state. Test-only."""
    _devices.clear()
    _aliases.clear()
