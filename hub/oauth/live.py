"""Registry of open WebSockets per grant, so revoking a grant can drop them immediately."""
from __future__ import annotations

import asyncio
import weakref

CLOSE_REVOKED = 4401

_sockets: dict[str, "weakref.WeakSet"] = {}


def register(grant_id: str, ws) -> None:
    _sockets.setdefault(grant_id, weakref.WeakSet()).add(ws)


def open_count(grant_id: str) -> int:
    return len(_sockets.get(grant_id, ()))


CLOSE_TIMEOUT = 2.0   # an unresponsive peer must not hold up a revocation


async def _close_one(ws) -> bool:
    try:
        await asyncio.wait_for(ws.close(code=CLOSE_REVOKED), CLOSE_TIMEOUT)
        return True
    except Exception:  # noqa: BLE001 - already closed, disconnected, or peer never answered the handshake
        return False


async def close_grant(grant_id: str) -> int:
    """Close every live socket authenticated by ``grant_id`` (concurrently). Returns how many closed."""
    socks = list(_sockets.pop(grant_id, ()))
    return sum(await asyncio.gather(*(_close_one(w) for w in socks))) if socks else 0


def reset() -> None:
    _sockets.clear()


async def close_all() -> int:
    """Close every OAuth-authenticated socket (hub secret rotated)."""
    return sum([await close_grant(g) for g in list(_sockets)])


def schedule_close(grant_ids) -> None:
    """From sync code (revoke helpers): close those grants' sockets on the running loop.
    No running loop means no hub is serving in this process (e.g. the CLI), so nothing is open here."""
    ids = list(grant_ids)
    if not ids:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    for gid in ids:
        task = loop.create_task(close_grant(gid))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)


_tasks: set = set()
