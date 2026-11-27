"""Out-of-process document extraction (TL-02 L3).

``attachment_read`` runs ``doc_text.extract_text`` here, in a child interpreter, so a hostile document that is slow or
memory hungry in the parser can be KILLED at a wall-clock deadline (a thread cannot be). The child only imports
``hub.tools.doc_text``; it prints one JSON line (``{"ok": true, "text": ...}`` or ``{"ok": false, "error": ...}``) and
nothing else.

What is ENFORCED (SA-RR2 R8): a wall-clock kill (``WALL_S``); a memory / process / CPU cap applied by the child to itself
before it opens the document (``hub.sandbox.job``: a Windows Job Object, ``setrlimit`` elsewhere; fail closed: if the cap
cannot be set the document is not read); isolated interpreter mode (``-I``); and a SCRUBBED environment (``child_env``:
PATH / SYSTEMROOT / TEMP / TMP only, so ``IRIS_TOKEN`` and API keys never reach a parser). What is NOT enforced: no network
or file-write sandbox exists for this child (it imports only ``hub.tools.doc_text``, which does neither). The stdout
buffer is read by the parent and only size-checked afterwards.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[2])
WALL_S = 15.0
MAX_OUT = 12 * 1024 * 1024
_SLOTS = threading.BoundedSemaphore(2)      # at most two extractions at a time (CPU / memory)
CHILD_MEMORY_MB = 1024
CHILD_CPU_S = 30
_ENV_ALLOW = ("PATH", "SYSTEMROOT", "TEMP", "TMP")        # nothing else is inherited (secrets, tokens, proxies, PYTHON*)
_BOOT = ("import sys; sys.path.insert(0, sys.argv[1]); from hub.tools import doc_worker; doc_worker.main(*sys.argv[2:])")


class WorkerError(Exception):
    """Extraction failed for a reason that is safe to show (short)."""


def child_env() -> dict[str, str]:
    """The minimal environment of the extraction child (an allowlist; the parent's secrets are never inherited)."""
    env = {k: v for k, v in ((k, os.environ.get(k)) for k in _ENV_ALLOW) if v}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def main(path: str, paged: str = "") -> None:
    from hub.sandbox import job
    ok, detail = job.apply_limits(CHILD_MEMORY_MB << 20, 2, CHILD_CPU_S)
    if not ok:                    # fail closed: an unlimited parser is not run
        sys.stdout.write(json.dumps({"ok": False, "error": "the document reader could not be limited"}))
        sys.stdout.flush()
        return
    from hub.tools import doc_text
    try:
        text = doc_text.extract_text(path, strict=True, mark_hidden=True, page_sep="\f" if paged else "\n")
        out = {"ok": True, "text": text}
    except doc_text.Unreadable as e:
        out = {"ok": False, "error": str(e)[:200]}
    except Exception as e:  # noqa: BLE001 - never a traceback with file content on stderr
        out = {"ok": False, "error": type(e).__name__}
    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()


def extract(path: str, timeout: float | None = None, paged: bool = False) -> str:
    """Blocking. Returns the text (``paged``: PDF pages are separated by a form feed so callers can cite page numbers); raises ``doc_text.Unreadable`` (reason) or WorkerError (timeout / crash)."""
    from hub.tools import doc_text
    wall = WALL_S if timeout is None else timeout
    if not _SLOTS.acquire(timeout=min(5.0, wall)):
        raise WorkerError("busy reading other attachments; try again in a moment")
    try:
        if getattr(sys, "frozen", False):          # a packaged build has no plain interpreter to spawn
            return doc_text.extract_text(path, strict=True, mark_hidden=True, page_sep="\f" if paged else "\n")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run([sys.executable, "-I", "-c", _BOOT, ROOT, path, *(["1"] if paged else [])], capture_output=True, timeout=wall,
                                  stdin=subprocess.DEVNULL, creationflags=flags, env=child_env())
        except subprocess.TimeoutExpired:       # subprocess.run kills the child it started
            raise WorkerError(f"reading took longer than {wall:g}s and was stopped") from None
        except OSError:
            raise WorkerError("the document reader could not start") from None
        if proc.returncode != 0 or not proc.stdout or len(proc.stdout) > MAX_OUT:
            raise WorkerError("the document reader failed (it may have run out of memory)")
        try:
            data = json.loads(proc.stdout.decode("utf-8", "replace"))
        except ValueError:
            raise WorkerError("the document reader returned garbage") from None
        if not data.get("ok"):
            raise doc_text.Unreadable(str(data.get("error") or "unreadable"))
        return str(data.get("text") or "")
    finally:
        _SLOTS.release()
