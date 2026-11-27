"""Frame decoding for live ingest (design section 3.2).

* JPEG/MJPEG frames are decoded with Pillow only (no ffmpeg). ``Image.MAX_IMAGE_PIXELS`` is capped and a
  decompression-bomb error is a refusal.
* HLS segments need ffmpeg, run as a child process that NEVER sees a URL: the hub fetched the bytes, they go in on
  stdin (``-protocol_whitelist pipe``), one JPEG comes out on stdout. Wall timeout, stdout cap, minimal environment
  (no secrets), one decode at a time hub-wide, killed on timeout/cancel. (A Windows Job object memory cap is a
  documented follow-up: the wall timeout and stdout cap bound the child today.)
* Every frame is normalised to JPEG q75, longest side <= 768 px (watch checks use 512), metadata stripped.
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import shutil
import sys
from pathlib import Path

log = logging.getLogger("iris.livecams.decode")

MAX_PIXELS = 40_000_000
MAX_SIDE = 768
WATCH_SIDE = 512
JPEG_QUALITY = 75
FFMPEG_TIMEOUT_S = 10.0
FFMPEG_STDOUT_CAP = 2 * 1024 * 1024
FFMPEG_MAX_ALLOC = 512 * 1024 * 1024      # a stream declaring 16k x 16k frames fails instead of eating RAM
_DECODE_LOCK: asyncio.Lock | None = None


class DecodeError(Exception):
    """A frame could not be decoded safely (corrupt, oversized, or no decoder)."""


def _pil():
    try:
        from PIL import Image
    except ImportError as e:  # pragma: no cover - environment dependent
        raise DecodeError("Pillow is not installed (needed for live ingest)") from e
    return Image


def normalize_jpeg(data: bytes, max_side: int = MAX_SIDE) -> tuple[bytes, int, int]:
    """(jpeg bytes, width, height): re-encoded, downscaled, EXIF/metadata dropped. Refuses decompression bombs."""
    Image = _pil()
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG", "MPO"]) as im:     # only the format the fetchers vetted
            if im.width * im.height > MAX_PIXELS:       # checked from the header, before any pixel is decoded
                raise DecodeError("image dimensions exceed the pixel cap")
            im.load()
            rgb = im.convert("RGB")
    except DecodeError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as e:
        raise DecodeError("decompression bomb refused") from e
    except Exception as e:  # noqa: BLE001 - any decoder fault is a refusal of this frame, never a crash
        raise DecodeError(f"undecodable image ({type(e).__name__})") from e
    if max(rgb.size) > max_side:
        scale = max_side / max(rgb.size)
        rgb = rgb.resize((max(1, round(rgb.width * scale)), max(1, round(rgb.height * scale))), Image.LANCZOS)
    out = io.BytesIO()
    rgb.save(out, "JPEG", quality=JPEG_QUALITY)          # a fresh encode carries no EXIF/ICC/XMP
    return out.getvalue(), rgb.width, rgb.height


def find_ffmpeg() -> str | None:
    """IRIS_FFMPEG, then PATH, then <data dir>/bin/ffmpeg(.exe)."""
    env = os.environ.get("IRIS_FFMPEG", "").strip()
    if env and Path(env).is_file():
        return env
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        from hub import paths
        cand = paths.data_dir() / "bin" / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
        if cand.is_file():
            return str(cand)
    except Exception as e:  # noqa: BLE001
        log.debug("ffmpeg data-dir lookup failed: %s", e)
    return None


def build_argv(ffmpeg: str, container: str, max_side: int = MAX_SIDE) -> list[str]:
    """The ffmpeg command line. It contains NO URL: input is ``pipe:0`` and only the pipe protocol is whitelisted."""
    fmt = "mpegts" if container == "mpegts" else "mp4"
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-protocol_whitelist", "pipe",
            "-max_alloc", str(FFMPEG_MAX_ALLOC), "-probesize", "2000000", "-analyzeduration", "2000000",
            "-threads", "1", "-f", fmt, "-skip_frame", "nokey", "-i", "pipe:0", "-an", "-sn", "-dn",
            "-frames:v", "1", "-vf", f"scale='min({max_side},iw)':-2", "-f", "image2pipe", "-vcodec", "mjpeg",
            "-q:v", "5", "pipe:1"]


async def _run(argv: list[str], stdin: bytes, timeout: float) -> bytes:
    """Run the child, feed stdin, return capped stdout. Injectable in tests (``decode._run``)."""
    from hub.tools.safe_env import build_minimal_env
    proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.DEVNULL, env=build_minimal_env())

    async def _io() -> bytes:
        assert proc.stdin and proc.stdout
        try:
            proc.stdin.write(stdin)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
        out = bytearray()
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            out.extend(chunk)
            if len(out) > FFMPEG_STDOUT_CAP:
                raise DecodeError("decoder output exceeded the size cap")
        await proc.wait()
        return bytes(out)

    try:
        return await asyncio.wait_for(_io(), timeout)
    except asyncio.TimeoutError as e:
        raise DecodeError("decoder timed out") from e
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        transport = getattr(proc, "_transport", None)       # drop any undrained pipes so wait() cannot hang on them
        if transport is not None:
            transport.close()
        try:
            await asyncio.wait_for(proc.wait(), 2.0)
        except asyncio.TimeoutError:
            log.warning("ffmpeg child did not exit within 2 s of being killed")


async def decode_segment(segment: bytes, container: str, init: bytes | None = None, max_side: int = MAX_SIDE
                         ) -> tuple[bytes, int, int]:
    """One normalised keyframe from an HLS segment (fMP4 init segment prepended). One decode at a time."""
    global _DECODE_LOCK
    ff = find_ffmpeg()
    if not ff:
        raise DecodeError("ffmpeg is not installed: HLS feeds need it (set IRIS_FFMPEG or install ffmpeg)")
    if _DECODE_LOCK is None:
        _DECODE_LOCK = asyncio.Lock()
    async with _DECODE_LOCK:
        raw = await _run(build_argv(ff, container, max_side), (init or b"") + segment, FFMPEG_TIMEOUT_S)
    if not raw:
        raise DecodeError("no frame decoded from the segment")
    return normalize_jpeg(raw, max_side)
