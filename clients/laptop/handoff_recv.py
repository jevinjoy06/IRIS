"""R2-01 H3: device-side receiver for an accepted handoff (frames from hub/handoff_ws.py).

Only reached after the owner pressed Accept on this device; the hub then sends ``handoff_items`` (links and app
names) and ``handoff_file_start / _chunk / _end`` frames. Everything is re-validated here because the agent must
stay safe even if the hub link is hostile:

* links: plain http(s), no embedded credentials, opened through the existing fixed ``open_url`` devtool;
* app names: a plain name (no path, no shell characters), opened by name;
* files: (allow-list of types, Mark-of-the-Web, only images/pdf/txt auto-open) saved ONLY under ``Downloads/IRIS handoff/`` (a bare, sanitised file name, never a path), at most 25 MB,
  the byte count and SHA-256 must match the announcement or the partial file is deleted, an existing file is never
  overwritten, and an executable/script type is saved with a ``.blocked`` suffix so it cannot be launched by
  double-click. After a verified save only an allow-listed document/image type is opened (existing OS handler).
No shell is involved anywhere. Nothing is written for a transfer that fails.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

MAX_FILE_BYTES = 25 * 1024 * 1024
CHUNK_BYTES = 96 * 1024
MAX_TRANSFERS = 4
MAX_ITEMS = 8
MAX_URL = 2048
FOLDER_NAME = "IRIS handoff"
APP = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,39}$")
# Allow-list: only these types are saved under their own name; everything else gets ".blocked" appended so it cannot
# be launched by double-click. Only the AUTO_OPEN subset is ever opened after saving (never Office files).
SAFE_SAVE = frozenset({".txt", ".md", ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".csv", ".json", ".docx",
                       ".xlsx", ".pptx", ".zip"})
AUTO_OPEN = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".txt"})
MAX_STEM = 100
_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.I)

UrlOpener = Callable[[str], Awaitable[dict]]


def default_dest() -> Path:
    return Path.home() / "Downloads" / FOLDER_NAME


def split_name(name: str) -> tuple[str, str]:
    """(stem, suffix) with the suffix normalised the way Windows sees it (no trailing dots/spaces, lower case)."""
    stem, dot, suf = name.rpartition(".")
    if not dot:
        return name, ""
    return stem, "." + suf.rstrip(" .").lower()


def safe_name(raw: object) -> str | None:
    """A bare file name from whatever the hub sent, or None when it must be refused.

    Normalise first, then cut only the STEM (the extension is kept), then strip trailing dots/spaces again, so
    padding can never push a dangerous extension out of sight. ':' (NTFS alternate data streams) is refused."""
    name = re.split(r"[\\/]", str(raw or ""))[-1]
    if ":" in name:
        return None
    name = re.sub(r'[\x00-\x1f<>"|?*]', "", name).strip(" .")
    if not name or name in (".", ".."):
        return None
    stem, suffix = split_name(name)
    stem = stem[:MAX_STEM].rstrip(" .")
    if not stem and not suffix:
        return None
    out = (stem + suffix) if stem else suffix.lstrip(".")
    if not out or _RESERVED.match(out) or _RESERVED.match(stem):
        return None
    return out[:120]


def mark_of_the_web(path: Path) -> None:
    """Zone.Identifier (ZoneId=3, 'Internet') so Windows warns before running anything. Best effort off NTFS."""
    if sys.platform != "win32":
        return
    try:
        with open(str(path) + ":Zone.Identifier", "w", encoding="ascii") as f:
            f.write("[ZoneTransfer]\r\nZoneId=3\r\n")
    except OSError:
        pass


def _unique(dest: Path, name: str) -> Path:
    p = dest / name
    stem, suf, n = p.stem, p.suffix, 1
    while p.exists():
        p = dest / f"{stem} ({n}){suf}"
        n += 1
    return p


def _default_open_file(path: Path) -> None:
    if sys.platform != "win32":
        raise OSError("opening files is only supported on Windows")
    os.startfile(str(path))  # noqa: S606 - the type was allow-listed and the file hash-verified


def _default_open_app(name: str) -> None:
    if sys.platform != "win32":
        raise OSError("opening apps is only supported on Windows")
    os.startfile(name)  # noqa: S606 - name matched APP: no path, no shell characters


class Receiver:
    """One per agent connection. ``handle`` never raises; it returns a small result dict (or None for a no-op frame)."""

    def __init__(self, open_url: UrlOpener | None = None, *, dest: Path | None = None,
                 open_file: Callable[[Path], Any] | None = None, open_app: Callable[[str], Any] | None = None,
                 mark_web: Callable[[Path], Any] | None = None) -> None:
        self._open_url = open_url
        self._dest = Path(dest) if dest is not None else None
        self._open_file = open_file or _default_open_file
        self._open_app = open_app or _default_open_app
        self._mark_web = mark_web or mark_of_the_web
        self._xfers: dict[tuple[str, int], dict] = {}

    # ------------------------------------------------------------ dispatch
    async def handle(self, msg: dict) -> dict | None:
        try:
            kind = msg.get("type")
            if kind == "handoff_items":
                return await self._items(msg)
            if kind == "handoff_file_start":
                return self._start(msg)
            if kind == "handoff_file_chunk":
                return self._chunk(msg)
            if kind == "handoff_file_end":
                return await self._end(msg)
        except Exception as e:  # noqa: BLE001 - one bad frame must never take the agent down
            return {"ok": False, "error": f"handoff frame failed: {type(e).__name__}"}
        return None

    # ------------------------------------------------------------ links and apps
    async def _items(self, msg: dict) -> dict:
        items = msg.get("items")
        if not isinstance(items, list):
            return {"ok": False, "error": "bad handoff items"}
        opened, refused = [], []
        for it in items[:MAX_ITEMS]:
            if not isinstance(it, dict):
                continue
            kind, value = it.get("kind"), it.get("value")
            try:
                if kind == "url":
                    url = self.check_url(value)
                    if self._open_url is None:
                        raise OSError("no way to open links")
                    res = await self._open_url(url)
                    if isinstance(res, dict) and res.get("ok") is False:
                        raise OSError(str(res.get("error") or "could not open")[:80])
                    opened.append(url)
                elif kind == "app":
                    name = self.check_app(value)
                    self._open_app(name)
                    opened.append("app:" + name)
                else:
                    refused.append("unknown item")
            except (ValueError, OSError) as e:
                refused.append(str(e)[:100])
        return {"ok": not refused, "opened": opened, "refused": refused}

    @staticmethod
    def check_url(value: object) -> str:
        v = str(value or "").strip()
        parts = urlsplit(v)
        if (not v or len(v) > MAX_URL or any(ord(c) < 32 for c in v) or parts.scheme not in ("http", "https")
                or not parts.hostname or parts.username or parts.password):
            raise ValueError("not a plain http(s) link")
        return v

    @staticmethod
    def check_app(value: object) -> str:
        v = str(value or "").strip()
        if not APP.match(v) or ".." in v:
            raise ValueError("not a plain app name")
        return v

    # ------------------------------------------------------------ files
    def _dest_dir(self) -> Path:
        return self._dest if self._dest is not None else default_dest()

    def _start(self, msg: dict) -> dict:
        oid, idx = msg.get("id"), msg.get("index")
        size, chunks, digest = msg.get("size"), msg.get("chunks"), msg.get("sha256")
        name = safe_name(msg.get("name"))
        ints = all(isinstance(x, int) and not isinstance(x, bool) for x in (idx, size, chunks))
        if (not isinstance(oid, str) or not ints or name is None or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)):
            return {"ok": False, "error": "bad file announcement"}
        if size < 0 or size > MAX_FILE_BYTES:
            return {"ok": False, "error": f"{name}: larger than the {MAX_FILE_BYTES // (1024 * 1024)} MB limit"}
        if chunks < 1 or chunks > size // CHUNK_BYTES + 2:
            return {"ok": False, "error": f"{name}: bad chunk count"}
        if len(self._xfers) >= MAX_TRANSFERS and (oid, idx) not in self._xfers:
            return {"ok": False, "error": "too many files at once"}
        self._xfers[(oid, idx)] = {"name": name, "size": size, "chunks": chunks, "sha": digest.lower(),
                                   "parts": {}, "bytes": 0}
        return {"ok": True, "receiving": name}

    def _chunk(self, msg: dict) -> dict | None:
        x = self._xfers.get((msg.get("id"), msg.get("index")))
        seq, data = msg.get("seq"), msg.get("data")
        if x is None or not isinstance(seq, int) or isinstance(seq, bool) or not isinstance(data, str):
            return None
        if not 0 <= seq < x["chunks"] or seq in x["parts"] or len(data) > CHUNK_BYTES * 2:
            self._xfers.pop((msg.get("id"), msg.get("index")), None)
            return {"ok": False, "error": f"{x['name']}: unexpected data; not saved"}
        try:
            raw = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            self._xfers.pop((msg.get("id"), msg.get("index")), None)
            return {"ok": False, "error": f"{x['name']}: damaged data; not saved"}
        x["bytes"] += len(raw)
        if x["bytes"] > x["size"]:
            self._xfers.pop((msg.get("id"), msg.get("index")), None)
            return {"ok": False, "error": f"{x['name']}: more data than announced; not saved"}
        x["parts"][seq] = raw
        return None

    async def _end(self, msg: dict) -> dict:
        x = self._xfers.pop((msg.get("id"), msg.get("index")), None)
        if x is None:
            return {"ok": False, "error": "unexpected end of file"}
        name = x["name"]
        if len(x["parts"]) != x["chunks"] or x["bytes"] != x["size"]:
            return {"ok": False, "error": f"{name}: incomplete; not saved"}
        body = b"".join(x["parts"][i] for i in range(x["chunks"]))
        if hashlib.sha256(body).hexdigest() != x["sha"]:
            return {"ok": False, "error": f"{name}: did not match its checksum; not saved"}
        suffix = split_name(name)[1]
        final = name if suffix in SAFE_SAVE else name + ".blocked"
        dest = self._dest_dir()
        try:
            dest.mkdir(parents=True, exist_ok=True)
            target = _unique(dest, final)
            if target.resolve().parent != dest.resolve():
                return {"ok": False, "error": f"{name}: unsafe file name; not saved"}
            tmp = target.with_name(target.name + ".part")
            tmp.write_bytes(body)
            os.replace(tmp, target)
            try:
                self._mark_web(target)
            except Exception:  # noqa: BLE001 - the mark is best effort
                pass
        except OSError as e:
            return {"ok": False, "error": f"{name}: could not be saved ({type(e).__name__})"}
        result: dict = {"ok": True, "saved": str(target), "opened": False}
        if suffix in AUTO_OPEN and final == name:
            try:
                self._open_file(target)
                result["opened"] = True
            except OSError as e:
                result["note"] = f"saved, but could not open it: {str(e)[:80]}"
        elif final != name:
            result["note"] = "saved with a .blocked suffix because this file type is not on the safe list"
        return result
