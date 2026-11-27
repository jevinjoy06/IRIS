"""R3-03a: GPU courtesy detector + state machine (pure logic; no model or routing side effects).

States: normal -> yielding (trigger seen, holding) -> light (yielded) -> recovering (below threshold)
-> normal. ``observe`` returns the card to show ("enter" on entering light, "exit" on returning to
normal), at most one of each per episode. Time comes from the caller (fake clock in tests); the
only external call is ``query_nvidia_smi``, which tests never use.
"""
from __future__ import annotations

import ntpath
import subprocess

from hub.tools.safe_env import build_minimal_env
from dataclasses import dataclass, field

from hub.tools.safe_env import build_minimal_env

NORMAL, YIELDING, LIGHT, RECOVERING = "normal", "yielding", "light", "recovering"
QUERY_ARGS = ["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory",
              "--format=csv,noheader,nounits"]
POLL_SECONDS = 10.0
TRIGGER_MIB = 3 * 1024
TRIGGER_HOLD_S = 30.0
EXIT_HOLD_S = 60.0
FULLSCREEN_UTIL_PCT = 50
OLLAMA_EXES = frozenset({"ollama.exe", "ollama", "ollama app.exe", "ollama_llama_server.exe"})


@dataclass(frozen=True)
class GpuProc:
    pid: int
    exe: str  # lowercase basename
    mib: int


def parse_nvidia_smi(text: str) -> list[GpuProc]:
    """Parse ``--format=csv,noheader,nounits`` rows. Malformed rows are skipped, never raised."""
    procs: list[GpuProc] = []
    for line in (text or "").splitlines():
        try:
            head, mem = line.rsplit(",", 1)
            pid_s, name = head.split(",", 1)
            pid, mib = int(pid_s.strip()), int(mem.strip())
        except ValueError:
            continue  # blank/garbage line, or "[N/A]" memory
        procs.append(GpuProc(pid, ntpath.basename(name.strip().replace("/", "\\")).lower(), mib))
    return procs


def query_nvidia_smi(timeout: float = 5.0) -> str:
    """Run nvidia-smi. Returns "" when it is missing or fails (treated as 'no GPU pressure')."""
    try:
        r = subprocess.run(QUERY_ARGS, capture_output=True, text=True, timeout=timeout, check=False,
                           env=build_minimal_env())
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


@dataclass
class Courtesy:
    allow: frozenset = frozenset()   # exe names the owner wants beside IRIS (never trigger)
    deny: frozenset = frozenset()    # exe names that trigger at any VRAM size
    state: str = NORMAL
    _since: float | None = field(default=None, repr=False)
    _clear_since: float | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.allow = frozenset(x.lower() for x in self.allow)
        self.deny = frozenset(x.lower() for x in self.deny)

    def triggered(self, procs: list[GpuProc], fullscreen: bool = False, gpu_util: float = 0.0) -> bool:
        others = [p for p in procs if p.exe not in OLLAMA_EXES and p.exe not in self.allow]
        if any(p.exe in self.deny or p.mib >= TRIGGER_MIB for p in others):
            return True
        return bool(fullscreen and gpu_util > FULLSCREEN_UTIL_PCT and others)

    def observe(self, procs: list[GpuProc], now: float, fullscreen: bool = False,
                gpu_util: float = 0.0) -> str | None:
        """Advance one poll. Returns "enter" / "exit" when a card should be shown, else None."""
        hot = self.triggered(procs, fullscreen, gpu_util)
        if self.state == NORMAL:
            if hot:
                self.state, self._since = YIELDING, now
        elif self.state == YIELDING:
            if not hot:
                self.state, self._since = NORMAL, None
            elif now - (now if self._since is None else self._since) >= TRIGGER_HOLD_S:
                self.state, self._clear_since = LIGHT, None
                return "enter"
        elif self.state == LIGHT:
            if not hot:
                self.state, self._clear_since = RECOVERING, now
        elif self.state == RECOVERING:
            if hot:
                self.state, self._clear_since = LIGHT, None  # no new card: same episode
            elif now - (now if self._clear_since is None else self._clear_since) >= EXIT_HOLD_S:
                self.state, self._since, self._clear_since = NORMAL, None, None
                return "exit"
        return None

    @property
    def yielded(self) -> bool:
        """True while GPU-role calls must be avoided (light and recovering)."""
        return self.state in (LIGHT, RECOVERING)
