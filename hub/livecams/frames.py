"""RAM-only frame ring buffer and change gate for live ingest (design sections 3.3 and 4; rule S5).

Frames live only in this process's memory: no disk path API, no pickling, never logged. Anything that formats a
``Frame`` (repr, str, logging, json via ``describe``) shows ``sha12`` and the byte size, never the pixels.
Caps: 8 frames per feed, 32 MB in total (oldest evicted across feeds), 120 s TTL after last access.
"""
from __future__ import annotations

import hashlib
import io
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

MAX_PER_FEED = 8
MAX_TOTAL_BYTES = 32 * 1024 * 1024
TTL_S = 120.0
GATE_MEAN_DIFF = 6.0          # mean absolute difference of 64x36 grayscale, out of 255
GATE_DHASH_BITS = 8           # Hamming distance out of 64

NOW: Callable[[], float] = time.monotonic


@dataclass(eq=False)
class Frame:
    feed: str
    ts: float
    jpeg: bytes = field(repr=False)
    w: int
    h: int
    sha12: str
    source_age_s: float = 0.0
    last_access: float = 0.0

    def __repr__(self) -> str:                      # never the pixels
        return f"Frame(feed={self.feed!r}, sha12={self.sha12}, bytes={len(self.jpeg)})"

    __str__ = __repr__

    def __reduce__(self):                           # no pickling: frames never leave this process
        raise TypeError("Frame is not serialisable")

    def describe(self) -> dict:
        return {"frame": self.sha12, "bytes": len(self.jpeg)}

    @property
    def ref(self) -> str:
        return f"{self.feed}:{self.sha12}"


def redact(obj: object) -> object:
    """Recursively replace Frame objects and raw image bytes with {"frame": sha12, "bytes": n} (for trace/log hooks)."""
    if isinstance(obj, Frame):
        return obj.describe()
    if isinstance(obj, (bytes, bytearray)) and bytes(obj[:3]) == b"\xff\xd8\xff":
        return {"frame": hashlib.sha256(bytes(obj)).hexdigest()[:12], "bytes": len(obj)}
    if isinstance(obj, dict):
        return {k: ("<image>" if k in ("images", "image") and isinstance(v, (list, str)) else redact(v))
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact(v) for v in obj]
    return obj


class FrameBuffer:
    def __init__(self, max_per_feed: int = MAX_PER_FEED, max_total: int = MAX_TOTAL_BYTES, ttl_s: float = TTL_S):
        self.max_per_feed, self.max_total, self.ttl_s = max_per_feed, max_total, ttl_s
        self._feeds: dict[str, deque[Frame]] = {}
        self._lock = threading.Lock()

    def _bytes(self) -> int:
        return sum(len(f.jpeg) for d in self._feeds.values() for f in d)

    def _expire(self, now: float) -> None:
        for feed in list(self._feeds):
            d = self._feeds[feed]
            while d and now - d[0].last_access > self.ttl_s:
                d.popleft()
            if not d:
                del self._feeds[feed]

    def add(self, feed: str, jpeg: bytes, w: int, h: int, source_age_s: float = 0.0) -> Frame:
        now = NOW()
        if len(jpeg) > self.max_total:
            raise ValueError("frame larger than the whole buffer")
        fr = Frame(feed, now, jpeg, w, h, hashlib.sha256(jpeg).hexdigest()[:12], source_age_s, now)
        with self._lock:
            self._expire(now)
            d = self._feeds.setdefault(feed, deque())
            d.append(fr)
            while len(d) > self.max_per_feed:
                d.popleft()
            while self._bytes() > self.max_total:
                oldest = min((dq[0] for dq in self._feeds.values() if dq), key=lambda f: f.ts)
                self._feeds[oldest.feed].popleft()
                if not self._feeds[oldest.feed]:
                    del self._feeds[oldest.feed]
        return fr

    def latest(self, feed: str, max_age_s: float | None = None) -> Frame | None:
        now = NOW()
        with self._lock:
            self._expire(now)
            d = self._feeds.get(feed)
            if not d:
                return None
            fr = d[-1]
            if max_age_s is not None and now - fr.ts > max_age_s:
                return None
            fr.last_access = now
            return fr

    def get_ref(self, ref: str) -> Frame | None:
        """The still-buffered frame for ``feed:sha12`` or None (caller answers 410)."""
        feed, _, sha = ref.partition(":")
        now = NOW()
        with self._lock:
            self._expire(now)
            for fr in self._feeds.get(feed, ()):
                if fr.sha12 == sha:
                    fr.last_access = now
                    return fr
        return None

    def clear(self, feed: str | None = None) -> None:
        with self._lock:
            if feed is None:
                self._feeds.clear()
            else:
                self._feeds.pop(feed, None)

    def stats(self) -> dict:
        with self._lock:
            return {"feeds": len(self._feeds), "frames": sum(len(d) for d in self._feeds.values()),
                    "bytes": self._bytes()}


BUFFER = FrameBuffer()


def clear_all() -> None:
    """Kill-switch / local-only / disable hook: drop every buffered frame."""
    BUFFER.clear()


# --------------------------------------------------------------------------- change gate
def _thumb(jpeg: bytes, size: tuple[int, int]):
    from PIL import Image
    with Image.open(io.BytesIO(jpeg)) as im:
        return list(im.convert("L").resize(size, Image.BILINEAR).getdata())


def _dhash(jpeg: bytes) -> int:
    px = _thumb(jpeg, (9, 8))
    bits = 0
    for y in range(8):
        for x in range(8):
            bits = (bits << 1) | (1 if px[y * 9 + x] > px[y * 9 + x + 1] else 0)
    return bits


def changed(prev_jpeg: bytes | None, new_jpeg: bytes, mean_diff: float = GATE_MEAN_DIFF,
            dhash_bits: int = GATE_DHASH_BITS) -> bool:
    """Change gate: True when ``new`` differs enough from the last ANALYSED frame (mean abs diff > 6/255 on a 64x36
    grayscale thumbnail, or dHash Hamming distance >= 8 of 64). Identical bytes are closed. No previous = open."""
    if prev_jpeg is None:
        return True
    if prev_jpeg == new_jpeg:
        return False
    a, b = _thumb(prev_jpeg, (64, 36)), _thumb(new_jpeg, (64, 36))
    if sum(abs(x - y) for x, y in zip(a, b)) / len(a) > mean_diff:
        return True
    return bin(_dhash(prev_jpeg) ^ _dhash(new_jpeg)).count("1") >= dhash_bits
