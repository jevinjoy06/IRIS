"""The single place IRIS-generated files (charts, later documents and audio) are written.

Rules (each has tests in ``tests/test_artifacts.py``):

* Everything lands in ONE directory, ``<hub data dir>/artifacts`` (``artifacts_dir()``; tests swap it). A tool never
  chooses a directory or a file name: it passes a ``kind`` from an allow-list and a ``name_hint`` that is only a
  cosmetic prefix, sanitised (ASCII fold, reserved device names, traversal, dots, length) and followed by a random
  token, so a name never collides and an existing file is NEVER overwritten (created with ``O_EXCL`` / mode ``xb``).
* ``artifact_path(ref)`` accepts only the exact shape this module generates (no separators, no dots games), resolves
  inside the directory and refuses symlinks and anything that is not a regular file.
* Quotas against disk-filling spam: per-file bytes, file count, total bytes and age. Every write first evicts expired
  files and then the OLDEST files until the new one fits; a single oversized file is refused.
* ``index.json`` (atomic replace) lists what exists; it is advisory and rebuilt from the directory when missing or
  corrupt, so it can never be used to name a file outside the directory.

Standard library only.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
import unicodedata
from dataclasses import dataclass, asdict
from pathlib import Path

# kind -> (extension, magic prefix the data must start with ("" = any text-ish bytes))
KINDS: dict[str, tuple[str, bytes]] = {
    "png": (".png", b"\x89PNG\r\n\x1a\n"),
    "svg": (".svg", b""),
    "txt": (".txt", b""),
    "json": (".json", b""),
}
MAX_ARTIFACT_BYTES = 8 * 1024 * 1024
MAX_FILES = 200
MAX_TOTAL_BYTES = 128 * 1024 * 1024
MAX_AGE_S = 7 * 24 * 3600
MAX_HINT_CHARS = 40
INDEX_NAME = "index.json"
_REF_RE = re.compile(r"^[a-z0-9](?:[a-z0-9_-]{0,60})-[0-9a-f]{16}\.(png|svg|txt|json)$")
_RESERVED = frozenset({"con", "prn", "aux", "nul", "conin", "conout", "index"} | {f"com{i}" for i in range(1, 10)}
                      | {f"lpt{i}" for i in range(1, 10)})
_LOCK = threading.RLock()


class ArtifactError(Exception):
    """Expected refusal; the message is safe to show the model."""


@dataclass(frozen=True)
class ArtifactRef:
    ref: str          # the file name inside the artifacts directory; the only handle callers keep
    kind: str
    size: int
    sha256: str
    created: float

    def as_dict(self) -> dict:
        return asdict(self)


# ---- seams ----------------------------------------------------------------------------------------------------------
def artifacts_dir() -> Path:
    """``<data dir>/artifacts`` (created on demand by ``write_artifact``). Tests monkeypatch this function."""
    from hub import paths
    return paths.data_dir() / "artifacts"


def _now() -> float:
    return time.time()


# ---- names ----------------------------------------------------------------------------------------------------------
def sanitize_hint(hint: object, fallback: str = "artifact") -> str:
    """A safe cosmetic file-name stem: ``[a-z0-9_-]`` only, never empty, never a Windows device name."""
    s = hint if isinstance(hint, str) else ""
    s = unicodedata.normalize("NFKD", s[:200]).encode("ascii", "ignore").decode("ascii").lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-_")[:MAX_HINT_CHARS].strip("-_")
    if not s or s.split("-")[0] in _RESERVED or s in _RESERVED:
        s = f"{fallback}-{s}" if s else fallback
    if not s[0].isalnum():
        s = "a" + s
    return s[:MAX_HINT_CHARS + 10]


def _valid_ref(ref: object) -> bool:
    return isinstance(ref, str) and len(ref) <= 90 and bool(_REF_RE.fullmatch(ref))


# ---- directory scan / index -----------------------------------------------------------------------------------------
def _scan(root: Path) -> list[dict]:
    """Every artifact-shaped regular file in ``root`` (symlinks and foreign names ignored), oldest first."""
    out = []
    try:
        entries = list(os.scandir(root))
    except OSError:
        return []
    for e in entries:
        try:
            if not _valid_ref(e.name) or e.is_symlink() or not e.is_file(follow_symlinks=False):
                continue
            st = e.stat(follow_symlinks=False)
        except OSError:
            continue
        out.append({"ref": e.name, "kind": e.name.rsplit(".", 1)[1], "size": st.st_size, "created": st.st_mtime})
    out.sort(key=lambda d: (d["created"], d["ref"]))
    return out


def _write_index(root: Path, items: list[dict], sha: dict[str, str]) -> None:
    body = [{**d, "sha256": sha.get(d["ref"], "")} for d in items]
    tmp = root / f".index-{secrets.token_hex(4)}.tmp"
    try:
        tmp.write_text(json.dumps({"version": 1, "artifacts": body}, indent=1), encoding="utf-8")
        os.replace(tmp, root / INDEX_NAME)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def _read_index_sha(root: Path) -> dict[str, str]:
    try:
        data = json.loads((root / INDEX_NAME).read_text(encoding="utf-8"))
        return {d["ref"]: d.get("sha256", "") for d in data.get("artifacts", []) if _valid_ref(d.get("ref"))}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}


def _evict(root: Path, items: list[dict], extra_bytes: int, extra_files: int, now: float) -> list[dict]:
    """Delete expired files, then the oldest until ``extra_*`` more would fit; returns the survivors."""
    keep = []
    for d in items:
        if now - d["created"] > MAX_AGE_S:
            _unlink(root / d["ref"])
        else:
            keep.append(d)
    total = sum(d["size"] for d in keep)
    while keep and (len(keep) + extra_files > MAX_FILES or total + extra_bytes > MAX_TOTAL_BYTES):
        old = keep.pop(0)
        total -= old["size"]
        _unlink(root / old["ref"])
    return keep


def _unlink(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass


# ---- public API -----------------------------------------------------------------------------------------------------
def write_artifact(kind: str, name_hint: object, data: bytes) -> ArtifactRef:
    """Store ``data`` as a brand-new file and return its handle. Raises ``ArtifactError`` on any refusal."""
    if kind not in KINDS:
        raise ArtifactError(f"unknown artifact kind {str(kind)[:20]!r}; allowed: {', '.join(sorted(KINDS))}")
    if not isinstance(data, (bytes, bytearray)):
        raise ArtifactError("artifact data must be bytes")
    data = bytes(data)
    if not data:
        raise ArtifactError("artifact is empty")
    if len(data) > MAX_ARTIFACT_BYTES:
        raise ArtifactError(f"artifact is too large ({len(data)} bytes; the limit is {MAX_ARTIFACT_BYTES})")
    ext, magic = KINDS[kind]
    if magic and not data.startswith(magic):
        raise ArtifactError(f"data is not a valid {kind} file")
    if b"\x00" in data and not magic:
        raise ArtifactError(f"a {kind} artifact must be text")
    stem = sanitize_hint(name_hint, fallback=kind)
    root = artifacts_dir()
    with _LOCK:
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise ArtifactError(f"cannot create the artifacts folder ({type(e).__name__})") from e
        now = _now()
        sha_known = _read_index_sha(root)
        existing = _scan(root)        # eviction runs only AFTER the new file is safely written (SA-W2a I3)
        sha = hashlib.sha256(data).hexdigest()
        for _ in range(8):
            ref = f"{stem}-{secrets.token_hex(8)}{ext}"
            if not _valid_ref(ref):   # cannot happen for a sanitised stem; fail closed rather than write
                raise ArtifactError("could not build a safe artifact name")
            try:
                fd = os.open(root / ref, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            except FileExistsError:
                continue
            except OSError as e:
                raise ArtifactError(f"cannot write the artifact ({type(e).__name__})") from e
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                os.utime(root / ref, (now, now))   # age is the file's mtime: keep it equal to the (injectable) clock
            except OSError as e:
                _unlink(root / ref)
                raise ArtifactError(f"cannot write the artifact ({type(e).__name__})") from e
            break
        else:
            raise ArtifactError("could not allocate a unique artifact name")
        entry = {"ref": ref, "kind": ext[1:], "size": len(data), "created": now}
        sha_known[ref] = sha
        survivors = _evict(root, existing + [entry], 0, 0, now)
        sha_known = {k: v for k, v in sha_known.items() if any(d["ref"] == k for d in survivors)}
        _write_index(root, survivors, sha_known)
        return ArtifactRef(ref=ref, kind=kind, size=len(data), sha256=sha, created=now)


def artifact_path(ref: "ArtifactRef | str") -> Path:
    """Absolute path of an existing artifact; only ever inside ``artifacts_dir()``. Raises ``ArtifactError``."""
    name = ref.ref if isinstance(ref, ArtifactRef) else ref
    if not _valid_ref(name):
        raise ArtifactError("not a valid artifact reference")
    root = artifacts_dir()
    try:
        root_r = root.resolve()
        p = root / name
        if p.is_symlink() or not p.is_file():
            raise ArtifactError("artifact not found")
        if p.resolve().parent != root_r:
            raise ArtifactError("artifact not found")
        return p.resolve()
    except OSError as e:
        raise ArtifactError(f"artifact not found ({type(e).__name__})") from e


def list_artifacts() -> list[dict]:
    root = artifacts_dir()
    with _LOCK:
        sha = _read_index_sha(root)
        return [{**d, "sha256": sha.get(d["ref"], "")} for d in _scan(root)]


def cleanup() -> int:
    """Apply the age and quota rules now; returns how many files were removed."""
    root = artifacts_dir()
    with _LOCK:
        before = _scan(root)
        if not before:
            return 0
        left = _evict(root, before, 0, 0, _now())
        _write_index(root, left, _read_index_sha(root))
        return len(before) - len(left)
