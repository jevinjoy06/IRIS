"""R3-11b speculative prefetch: deterministic work on stable partial transcripts ("listen while thinking").

Hard rules (this module is the whole attack surface of the feature):

* NO LLM ever sees a partial. Partials are never stored and never logged with their text.
* Only a fixed table of owner-data READ tools with FIXED arguments can be prefetched (``system_info``, ``alarm_list``,
  ``calendar_agenda`` for today). No argument is ever taken from partial text. The tool runs through the same
  ``registry`` dispatch (egress policy, validation) as a real call.
* The whole stable prefix must be one of the known phrases (whole-utterance match, fillers aside). A phrase that
  matches two tools is ambiguous: nothing is prefetched. A deterministic repair intent ("why was that slow") is not
  a task at all: nothing is prefetched and no model is loaded.
* Nothing is prefetched for a session whose context is tainted by outside content (email, web, files), while GPU
  courtesy "light" mode is on, when the device list / settings say speculation is off, or more than once per utterance.
* The result lives in a turn-scoped cache for ``TTL_S`` (10 s) and is used ONLY when the real call asks for the
  same tool with exactly the same arguments from the same device (``take``). A cache hit is consumed once.
* At most ONE early model load per utterance, only for a predicted task, only when the agent model is not resident,
  the GPU is idle and not in light mode.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

log = logging.getLogger("iris.speculate")

TTL_S = 10.0
MAX_ENTRIES = 16
MAX_PARTIAL_CHARS = 500
MIN_GAP_S = 2.0

_FILLER = r"(?:(?:hey |ok |okay )?iris[, ]+)?(?:please )?(?:can you |could you )?"
# phrase -> (tool, fixed args). Patterns are whole-utterance after normalization.
PHRASES: tuple[tuple[str, str, dict], ...] = (
    (r"(?:what(?:'s| is)? )?(?:on )?(?:my )?(?:calendar|agenda|schedule)(?: for)? today|what do i have (?:on )?today"
     r"|what(?:'s| is) on my (?:calendar|agenda|schedule)", "calendar_agenda", {}),     # the tool's own default is 1 day, so a real call with {} matches exactly
    (r"how much battery(?: (?:do i have|is left|have i got))?(?: left)?|what(?:'s| is) my battery(?: level| at)?"
     r"|battery (?:level|status|left)|how(?:'s| is) my battery", "system_info", {}),
    (r"(?:what|which) alarms (?:do i have|are set)(?: today)?|list my alarms|show my alarms|what alarms", "alarm_list", {}),
)
_COMPILED = tuple((re.compile(rf"^{_FILLER}(?:{pat})[?.!]*$"), tool, args) for pat, tool, args in PHRASES)
_NORM = re.compile(r"[^a-z0-9' ?.!,]+")


def normalize(text: str) -> str:
    return " ".join(_NORM.sub(" ", (text or "").lower()[:MAX_PARTIAL_CHARS]).replace(",", " ").split())


def match_tool(text: str) -> tuple[str, dict] | None:
    """The single (tool, fixed args) a whole stable prefix names, or None (no match OR ambiguous)."""
    t = normalize(text)
    if not t:
        return None
    hits = {(tool, json.dumps(args, sort_keys=True)) for rx, tool, args in _COMPILED if rx.match(t)}
    if len(hits) != 1:
        return None
    tool, args_json = next(iter(hits))
    return tool, json.loads(args_json)


def _key(tool: str, args: dict, device: str | None) -> str:
    return json.dumps([tool, args, device or ""], sort_keys=True, separators=(",", ":"))


@dataclass
class Utterance:
    """Per-connection state of the utterance in progress."""
    seq: int = 0
    last_at: float | None = None
    prefetched: bool = False
    preloaded: bool = False
    task: "asyncio.Task | None" = None


@dataclass
class Speculator:
    clock: Callable[[], float] = time.monotonic
    ttl_s: float = TTL_S
    _cache: dict = field(default_factory=dict)
    _utts: dict = field(default_factory=dict)
    stats: dict = field(default_factory=lambda: {"prefetch": 0, "hit": 0, "preload": 0, "skipped": 0})

    # ------------------------------------------------------------- cache
    def _purge(self) -> None:
        now = self.clock()
        for k in [k for k, (exp, _r) in self._cache.items() if exp <= now]:
            self._cache.pop(k, None)
        while len(self._cache) > MAX_ENTRIES:
            self._cache.pop(next(iter(self._cache)))

    def put(self, tool: str, args: dict, device: str | None, result: str) -> None:
        if not device:
            return      # no device identity: the key would be shared by every unregistered socket
        self._purge()
        self._cache[_key(tool, args, device)] = (self.clock() + self.ttl_s, result)

    def take(self, tool: str, args: dict | None, device: str | None) -> str | None:
        """The cached result iff the tool, the exact arguments and the device match; consumed on use."""
        if not device:
            return None
        self._purge()
        entry = self._cache.pop(_key(tool, args or {}, device), None)
        if entry is None:
            return None
        self.stats["hit"] += 1
        return entry[1]

    def clear(self) -> None:
        self._cache.clear()
        self._utts.clear()

    # --------------------------------------------------------- utterances
    def end_utterance(self, conn: Any) -> None:
        """The final transcript arrived (or the socket closed): forget the utterance state; the cache stays for
        its TTL so the real call can use it."""
        u = self._utts.pop(conn, None)
        if u is not None and u.task is not None and not u.task.done():
            pass  # an in-flight prefetch may still land in the cache; it is bounded by the tool's own timeout

    async def on_partial(self, conn: Any, frame: dict, *, device: str | None, tainted: bool,
                         light: bool, dispatch: Callable[..., Awaitable[str]],
                         agent_resident: Callable[[], Awaitable[bool]] | None = None,
                         gpu_idle: Callable[[], bool] | None = None,
                         preload: Callable[[], Awaitable[Any]] | None = None,
                         tool_exists: Callable[[str], bool] | None = None,
                         deterministic_intent: Callable[[str], bool] | None = None) -> str:
        """Handle one ``partial`` frame. Returns what happened (for logs/tests): ``prefetch``, ``preload``,
        ``skip:<why>`` or ``none``. Never raises."""
        try:
            return await self._on_partial(conn, frame, device, tainted, light, dispatch, agent_resident, gpu_idle,
                                          preload, tool_exists, deterministic_intent)
        except Exception as exc:  # noqa: BLE001 - speculation must never disturb the real turn
            log.info("speculation skipped: %s", type(exc).__name__)
            return "skip:error"

    async def _on_partial(self, conn, frame, device, tainted, light, dispatch, agent_resident, gpu_idle, preload,
                          tool_exists, deterministic_intent) -> str:
        if not isinstance(frame, dict):
            return "skip:malformed"
        seq = frame.get("seq")
        text = frame.get("stable_prefix")
        if isinstance(seq, bool) or not isinstance(seq, int) or not isinstance(text, str):
            return "skip:malformed"
        u = self._utts.get(conn)
        if u is None or seq == 1:                      # seq restarts at 1 for each utterance
            if len(self._utts) >= 64:
                self._utts.clear()
            u = self._utts[conn] = Utterance(last_at=u.last_at if u is not None else None)
        if seq <= u.seq:
            return "skip:stale"
        u.seq = seq
        text = text[:MAX_PARTIAL_CHARS].strip()
        if not text:
            return "none"
        if deterministic_intent is not None and deterministic_intent(text):
            return self._skip("intent")           # a repair/scene/alarm phrase: no model, no prefetch
        if tainted:
            return self._skip("tainted")
        if light:
            return self._skip("light")
        hit = match_tool(text)
        if hit is None:
            return "none"                         # no match or ambiguous
        tool, args = hit
        if tool_exists is not None and not tool_exists(tool):
            return self._skip("unavailable")
        now = self.clock()
        if u.prefetched or (u.last_at is not None and now - u.last_at < MIN_GAP_S):
            return self._skip("once")             # one per utterance, and a replayed seq 1 cannot loop it
        u.prefetched = True
        u.last_at = now
        self.stats["prefetch"] += 1
        result = await dispatch(tool, dict(args))
        if isinstance(result, str) and _usable(result):
            self.put(tool, args, device, result)
        out = "prefetch"
        if (not u.preloaded and preload is not None and agent_resident is not None
                and (gpu_idle is None or gpu_idle()) and not await agent_resident()):
            u.preloaded = True
            self.stats["preload"] += 1
            await preload()
            out = "prefetch+preload"
        return out

    def _skip(self, why: str) -> str:
        self.stats["skipped"] += 1
        return f"skip:{why}"


def _usable(result: str) -> bool:
    """Cache only a successful JSON object result; an error is re-run for real."""
    try:
        obj = json.loads(result)
    except ValueError:
        return False
    return isinstance(obj, dict) and obj.get("ok", True) is not False and "error" not in obj


# One process-wide instance: the registry's ``take`` hook and the server's ``partial`` handler share it.
SPEC = Speculator()
