"""Opt-in file watcher: reports file NAMES appearing/changing/vanishing in allowlisted directories.

Design (autonomy v2 R12; every point is security-relevant):
  * off unless config ``file_watch`` is ``{"enabled": true, "dirs": [...]}``; no dirs = no watching
  * allowlisted directories only, non-recursive, symlinks never followed, drive roots / home refused
  * NEVER opens a file: only directory listings and ``stat`` (mtime, size) are read
  * protected paths (iris.db, hub/.env, config.json, secrets, mcp.json, runtime/, audit) are skipped entirely
  * debounced per (dir, name) and globally rate-limited; excess is dropped and counted
  * the message carries the directory *label* (last component) and a sanitised file name, never a full path
The hub re-sanitises and re-limits everything (a paired device can lie), see hub/autonomy/sources.py.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

POLL_INTERVAL_S = 5.0
DEBOUNCE_S = 3.0
MAX_EVENTS_PER_MIN = 20
MAX_ENTRIES_PER_DIR = 2000
NAME_MAX = 120
_STRIP = re.compile(r"[\x00-\x1f\x7f-\x9f<>`]+")

_PROTECTED_NAMES = {"iris.db", ".env", "config.json", "mcp.json", "runtime", "audit.db", "token", "tokens.json"}
_PROTECTED_SUBSTR = ("secret", "credential", "iris.db", ".env", "audit", "known_hosts", ".npmrc", ".netrc", ".pgpass", "wallet.dat", "login data", "~1", "id_rsa", "id_ed25519", "password")
_PROTECTED_SUFFIX = (".pem", ".key", ".pfx", ".kdbx", ".db-wal", ".db-shm", ".ovpn", ".p12", ".jks")

Snapshot = dict  # name -> (mtime_ns, size)


def clean_name(name: Any) -> str:
    return " ".join(_STRIP.sub(" ", str(name or "")).split())[:NAME_MAX]


def is_protected(path: str | os.PathLike) -> bool:
    """True for any path that is, or sits under, something the safety machinery lives in."""
    parts = [p.lower() for p in re.split(r"[\\/]+", str(path)) if p]
    for p in parts:
        if p in _PROTECTED_NAMES or p.endswith(_PROTECTED_SUFFIX) or any(s in p for s in _PROTECTED_SUBSTR):
            return True
    return False


def usable_dir(path: str) -> bool:
    """A watch directory must be an explicit, non-root, non-home, non-protected absolute folder."""
    if not isinstance(path, str) or not path.strip() or is_protected(path):
        return False
    p = Path(path).expanduser()
    return p.is_absolute() and p != Path(p.anchor) and p != Path.home()


def scan_dir(path: str) -> Snapshot:
    """Real scan: names + (mtime, size) only. Never opens a file; symlinks and protected names skipped."""
    snap: Snapshot = {}
    with os.scandir(path) as it:
        for entry in it:
            if len(snap) >= MAX_ENTRIES_PER_DIR:
                break
            if is_protected(entry.name):
                continue
            try:
                if entry.is_symlink():
                    continue
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            snap[entry.name] = (st.st_mtime_ns, st.st_size)
    return snap


class FileWatcher:
    def __init__(
        self,
        dirs: list[str],
        send: Callable[[str], Awaitable[None]],
        *,
        scan: Callable[[str], Snapshot] = scan_dir,
        clock: Callable[[], float] = time.monotonic,
        interval: float = POLL_INTERVAL_S,
        debounce_s: float = DEBOUNCE_S,
        max_per_min: int = MAX_EVENTS_PER_MIN,
    ) -> None:
        self.dirs = [d for d in dirs if usable_dir(d)]
        self._send, self._scan, self._clock = send, scan, clock
        self.interval, self.debounce_s, self.max_per_min = interval, debounce_s, max_per_min
        self._snaps: dict[str, Snapshot] = {}
        self._pending: dict[tuple[str, str], tuple[str, float]] = {}  # (dir, name) -> (op, last_change)
        self._sent: list[float] = []
        self.dropped = 0

    @staticmethod
    def _label(d: str) -> str:
        return clean_name(Path(d).name or "dir")

    def _diff(self, d: str, new: Snapshot, now: float) -> None:
        old = self._snaps.get(d)
        self._snaps[d] = new
        if old is None:
            return  # first scan is a silent baseline
        for name, sig in new.items():
            if name not in old:
                self._pending[(d, name)] = ("created", now)
            elif old[name] != sig:
                prev = self._pending.get((d, name))
                op = "created" if prev and prev[0] == "created" else "modified"
                self._pending[(d, name)] = (op, now)
        for name in old.keys() - new.keys():
            self._pending[(d, name)] = ("deleted", now)

    async def tick(self) -> int:
        """One poll; returns the number of messages sent."""
        now = self._clock()
        for d in self.dirs:
            try:
                self._diff(d, self._scan(d), now)
            except OSError:
                self._snaps.pop(d, None)  # vanished/denied: re-baseline when it comes back
        sent = 0
        for key in [k for k, (_op, t) in self._pending.items() if now - t >= self.debounce_s]:
            op, _t = self._pending.pop(key)
            self._sent = [t for t in self._sent if now - t < 60.0]
            if len(self._sent) >= self.max_per_min:
                self.dropped += 1
                continue
            self._sent.append(now)
            await self._send(json.dumps({"type": "file_event", "dir": self._label(key[0]),
                                         "op": op, "name": clean_name(key[1])}))
            sent += 1
        return sent

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # send failed: connection is gone, caller reconnects
                print(f"File watcher stopping: {e}")
                return
            await asyncio.sleep(self.interval)


def start_watch(config: dict, send: Callable[[str], Awaitable[None]]) -> asyncio.Task | None:
    """Start the watcher task, or None when not opted in / no usable directory."""
    cfg = config.get("file_watch")
    if not isinstance(cfg, dict) or cfg.get("enabled") is not True:
        return None
    dirs = cfg.get("dirs")
    if not isinstance(dirs, list):
        return None
    w = FileWatcher([d for d in dirs if isinstance(d, str)], send)
    if not w.dirs:
        return None
    return asyncio.create_task(w.run())
