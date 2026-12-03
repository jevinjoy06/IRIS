"""Registry of pending destructive-action confirmations.

A coroutine calls ``create(request_id)`` and awaits the returned future. A
separate message handler calls ``resolve(request_id, approved)`` when the
client replies. If the wait times out, the waiter calls ``discard`` so a late
reply cannot resolve a future nobody awaits anymore.
"""

import asyncio
import time
from typing import Awaitable, Callable

_pending: dict[str, asyncio.Future] = {}
# request_id -> the scope the user chose ('once' | 'task'), recorded at resolve
# time and read once by the waiter via take_scope(). Fail closed: see parse_scope.
_scopes: dict[str, str] = {}
MAX_SCOPES = 256
# request_id -> the row ids the owner left ticked on a BATCH card (mail batch send, week plan). None/absent means
# "no per-row answer" (a plain approve covers every row the card showed). Only ever narrows what was shown.
_rows: dict[str, list[str]] = {}
MAX_ROWS = 100
# request_id -> {"origin", "target"}: the only devices that may answer it (R3-02a). A request that was never
# registered keeps the legacy behaviour (the server's own session binding still applies on top).
_routes: dict[str, dict[str, str | None]] = {}
PRESENT_WITHIN_S = 60.0  # a device counts as "someone is here" when its physical input is this fresh
BASE_DEADLINE_S = 90.0
EXTENDED_DEADLINE_S = 600.0
# answer channels that can never approve, whatever device they claim to be
_NEVER_APPROVE_VIA = {"voice", "voice_idle"}
# request_id -> {"risk", "tool", "forever_gated"}: what the presence key (R3-02b) needs to decide whether ONE
# physical keypress may approve it. Cleared with the request. Absent meta means "unknown": the key refuses.
_meta: dict[str, dict] = {}
# tools whose card may be answered ONLY by an ordinary on-screen reply: any other channel (presence key, toast, voice...)
# is refused, even when that channel would be allowed for the same risk class elsewhere.
_SCREEN_ONLY_TOOLS = frozenset({"checkpoint_rollback"})
# request_id -> {"ttl_min"?: 5|15|60, "stepwise": bool}: the plan card's extra answers (lane P3), read once by take_extras().
_extras: dict[str, dict] = {}
PLAN_TTL_OPTIONS = (5, 15, 60)
_vias: dict[str, str] = {}     # request_id -> channel that answered ("presence_key", ...), read once by take_via()
_router: Callable[..., Awaitable[None]] | None = None
_presence: Callable[[], bool] | None = None  # () -> True when NO device has had recent input


def idle_seconds(entry, now: float) -> float | None:
    """Seconds since the last physical input on a device: the sensor's ``idle_s`` plus the age of that report."""
    if not isinstance(entry, dict):
        return None
    idle, at = entry.get("idle_s"), entry.get("updated_at")
    if isinstance(idle, bool) or not isinstance(idle, (int, float)) or isinstance(at, bool)             or not isinstance(at, (int, float)):
        return None
    return float(idle) + max(0.0, now - float(at))


def pick_target(idle_by_device: dict, origin: str | None, max_idle: float = PRESENT_WITHIN_S) -> str | None:
    """The device with the freshest physical input (idle < ``max_idle``); the origin wins ties and is the
    fallback when nobody has had recent input."""
    best, best_idle = origin, None
    for dev, idle in idle_by_device.items():
        if isinstance(idle, bool) or not isinstance(idle, (int, float)) or idle < 0 or idle >= max_idle:
            continue
        if best_idle is None or idle < best_idle or (idle == best_idle and dev == origin):
            best, best_idle = dev, idle
    return best


def register(request_id: str, origin: str | None, target: str | None) -> None:
    """Record who may answer ``request_id``: its target (freshest-input device) and its originating device."""
    if len(_routes) >= MAX_SCOPES:
        _routes.clear()
    _routes[request_id] = {"origin": origin, "target": target}


def _names_voice(value) -> bool:
    return isinstance(value, str) and value.strip().lower() in _NEVER_APPROVE_VIA


def mark_voice_socket(ws) -> None:
    """Remember for the life of the socket that a voice client is on it (it said so: hello role / message origin)."""
    ws.state.voice_socket = True


def voice_originated(ws, frame: dict) -> bool:
    """True when a frame must be treated as spoken. Any one marker is enough, and every marker only takes rights away,
    so the self-declared ones are safe to trust: the grant's server-side component, the sticky socket mark, or
    ``origin``/``via`` on the frame."""
    state = getattr(ws, "state", None)
    if getattr(getattr(state, "principal", None), "component", None) == "voice":
        return True
    if getattr(state, "voice_socket", False) is True:
        return True
    return _names_voice(frame.get("origin")) or _names_voice(frame.get("via"))


def allowed_sources(request_id: str) -> set[str] | None:
    """Device ids allowed to answer, or None when the request was never registered."""
    r = _routes.get(request_id)
    return None if r is None else {d for d in (r["origin"], r["target"]) if d}


_card_route: Callable[[], tuple[str | None, str | None]] | None = None


def set_card_route(fn: Callable[[], tuple[str | None, str | None]] | None) -> None:
    """Server hook: () -> (origin, target) device ids entitled to answer an unattended task's approval card."""
    global _card_route
    _card_route = fn


def card_route() -> tuple[str | None, str | None]:
    if _card_route is None:
        return None, None
    try:
        return _card_route()
    except Exception:  # noqa: BLE001 - cannot tell who may answer: nobody (fail closed), never everybody
        return "\x00nobody", None


# Cards raised for an UNATTENDED task (card_confirmer): approving one needs a writer credential (admin scope + owner /
# admin_client kind), whatever socket or device id it comes from. Attended confirmations keep the session-owner binding.
_card_ids: set[str] = set()


def register_card(request_id: str) -> None:
    if len(_card_ids) >= MAX_SCOPES:       # evict only ids that are no longer pending: never fail open for a live card
        for rid in [r for r in _card_ids if r not in _pending]:
            _card_ids.discard(rid)
    _card_ids.add(request_id)


def is_pending(request_id: str) -> bool:
    return request_id in _pending


def set_router(router: Callable[..., Awaitable[None]] | None, presence: Callable[[], bool] | None = None) -> None:
    """Server hook: ``router(ws, request)`` delivers a card to the target device; ``presence()`` -> nobody here."""
    global _router, _presence
    _router, _presence = router, presence


async def send_request(ws, request: dict) -> None:
    """Deliver a confirm_required card: via the server's router when installed, else straight to ``ws``."""
    if _router is not None:
        await _router(ws, request)
    else:
        await ws.send_json(request)


async def _real_wait(fut, tick: float) -> None:
    await asyncio.wait({fut}, timeout=tick)


async def wait_for_decision(fut, *, base: float = BASE_DEADLINE_S, extended: float = EXTENDED_DEADLINE_S,
                            nobody_here: Callable[[], bool] | None = None, clock=time.monotonic,
                            tick: float = 1.0, waiter=_real_wait):
    """Await ``fut``. At ``base`` seconds, if no device has had physical input the card persists until ``extended``
    ("nobody is here" waits instead of failing); otherwise it times out as before. Raises asyncio.TimeoutError."""
    start = clock()
    while not fut.done():
        elapsed = clock() - start
        if elapsed >= extended or (elapsed >= base and not (nobody_here and nobody_here())):
            raise asyncio.TimeoutError()
        await waiter(fut, tick)
    return fut.result()


async def await_answer(fut, timeout: float):
    """The wait used by the risk gate: plain ``timeout`` unless the server installed a presence probe, in which
    case the deadline extends to ``EXTENDED_DEADLINE_S`` while no device has had input."""
    if _presence is None:
        return await asyncio.wait_for(fut, timeout=timeout)
    return await wait_for_decision(fut, base=timeout, extended=max(timeout, EXTENDED_DEADLINE_S),
                                   nobody_here=_presence)


def parse_scope(approved, scope) -> str:
    """Only a literal ``approved is True`` AND the literal string 'task' grants
    task scope; everything else (missing, wrong type, denied) is 'once'."""
    return "task" if (approved is True and scope == "task") else "once"


# request_id -> key of the session (or lone socket) the question was asked of. A reply from any other session is
# ignored, so a second paired device cannot approve another session's pending action just by knowing its id.
_owners: dict[str, str] = {}


def owner_key(ws) -> str:
    """Identity of the session a socket (or a conversation fan-out) belongs to; ``ws:<id>`` for a lone socket."""
    from hub import conversation
    conv = getattr(ws, "_conv", None) if getattr(ws, "is_fan", False) else conversation.get(ws)
    return conv.session_id if conv is not None else f"ws:{id(ws)}"


def create(request_id: str, owner: str | None = None) -> asyncio.Future:
    """Create and register a future for ``request_id``. Must run inside an event loop.

    Raises ValueError if ``request_id`` is already pending, so an existing
    waiter is never silently orphaned.
    """
    if request_id in _pending:
        raise ValueError(f"request_id {request_id!r} already pending")
    future = asyncio.get_running_loop().create_future()
    _pending[request_id] = future
    if owner is not None:
        _owners[request_id] = owner
    return future


def set_meta(request_id: str, *, risk: str, tool: str, forever_gated: bool) -> None:
    """Record the facts about a pending request that the presence key checks (R3-02b)."""
    if len(_meta) >= MAX_SCOPES:
        for rid in [r for r in _meta if r not in _pending]:
            _meta.pop(rid, None)
    _meta[request_id] = {"risk": str(risk), "tool": str(tool)[:100], "forever_gated": bool(forever_gated),
                         "at": time.monotonic()}


def pending_count() -> int:
    """Number of confirmation requests still awaiting an answer (any session, any kind)."""
    return sum(1 for f in _pending.values() if not f.done())


def sole_pending() -> tuple[str, dict | None] | None:
    """``(request_id, meta)`` when EXACTLY ONE request is pending, else None (zero or ambiguous)."""
    live = [rid for rid, f in _pending.items() if not f.done()]
    if len(live) != 1:
        return None
    return live[0], _meta.get(live[0])


def take_via(request_id: str) -> str | None:
    """The channel that answered ``request_id`` (None for the ordinary card), read once."""
    return _vias.pop(request_id, None)


def parse_rows(approved, rows) -> list[str] | None:
    """The ticked row ids of a batch answer: a list of short strings (capped), only when approved; else None."""
    if approved is not True or not isinstance(rows, list):
        return None
    return [r for r in rows if isinstance(r, str) and 0 < len(r) <= 64][:MAX_ROWS]


def parse_ttl_min(ttl_min) -> int | None:
    """Fail closed: only the literal integers 5, 15 or 60 (never a bool, a string or a float); anything else is None."""
    if isinstance(ttl_min, bool) or not isinstance(ttl_min, int) or ttl_min not in PLAN_TTL_OPTIONS:
        return None
    return ttl_min


def resolve(request_id: str, approved: bool, scope=None, rows=None, source: str | None = None,
            via: str | None = None, *, by: str | None = None, writer: bool | None = None,
            ttl_min=None) -> bool:
    """Resolve the pending future for ``request_id``.

    Returns False if the id is unknown (already resolved, discarded, or never
    created); True otherwise. A routed (registered) request is answered only by its target or originating
    device (``source``) and never over a voice channel (``via``); a rejected answer leaves it pending.
    """
    if request_id in _card_ids and writer is not True:
        return False          # an unattended card: only a writer credential may answer it, approve OR deny
    if via and (_meta.get(request_id) or {}).get("tool") in _SCREEN_ONLY_TOOLS:
        return False          # a screen-only card (a rollback): no presence key / toast / voice channel can answer it
    allowed = allowed_sources(request_id)
    if via in _NEVER_APPROVE_VIA or (allowed is not None and (not source or source not in allowed)):
        return False
    owner = _owners.get(request_id)
    # A routed request is answered by its target/origin device (checked above); the session-owner binding
    # (M1) applies to every request that was not routed elsewhere.
    if allowed is None and by is not None and owner is not None and by != owner:
        return False          # someone else's question: leave it pending for its real owner
    _routes.pop(request_id, None)
    future = _pending.pop(request_id, None)
    _owners.pop(request_id, None)
    _meta.pop(request_id, None)
    _card_ids.discard(request_id)
    if future is None:
        return False
    if not future.done():
        if via:
            if len(_vias) >= MAX_SCOPES:
                _vias.clear()
            _vias[request_id] = str(via)[:32]
        if len(_scopes) >= MAX_SCOPES:
            _scopes.clear()
        _scopes[request_id] = parse_scope(approved, scope)
        extras: dict = {"stepwise": scope == "stepwise"}       # only the literal string; anything else is False
        ttl = parse_ttl_min(ttl_min)
        if ttl is not None:
            extras["ttl_min"] = ttl
        if extras["stepwise"] or ttl is not None:           # ordinary cards leave nothing behind
            if len(_extras) >= MAX_SCOPES:
                _extras.clear()
            _extras[request_id] = extras
        ticked = parse_rows(approved, rows)
        if ticked is not None:
            if len(_rows) >= MAX_SCOPES:
                _rows.clear()
            _rows[request_id] = ticked
        future.set_result(approved)
    return True


def take_scope(request_id: str) -> str:
    """The scope chosen for ``request_id`` ('once' when none was recorded)."""
    return _scopes.pop(request_id, "once")


def take_extras(request_id: str) -> dict:
    """The plan card's extra answers for ``request_id`` (``{"stepwise": bool, "ttl_min"?: int}``), read once."""
    return _extras.pop(request_id, {"stepwise": False})


def take_rows(request_id: str) -> list[str] | None:
    """The ticked row ids chosen for ``request_id`` (None when the answer carried none), read once."""
    return _rows.pop(request_id, None)


def discard(request_id: str) -> None:
    """Forget ``request_id`` without resolving its future."""
    _pending.pop(request_id, None)
    _routes.pop(request_id, None)
    _owners.pop(request_id, None)
    _meta.pop(request_id, None)
    _card_ids.discard(request_id)
