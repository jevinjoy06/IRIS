"""Task checkpoints (P05b, design P05; threat T15): before a file move / rename / delete inside a task, keep a copy of
the original so a multi-file edit can be restored for a day, long after the 10 minute undo window.

    task_scope(task_id)               context manager the runner enters per task (sets ``current_task``)
    before_op(tool, args)             the fileops hook: copy the original, append a manifest row. NEVER raises, never blocks
    sweep()                           delete checkpoints older than RETENTION_H (hub.clock)
    list_task(task_id)                manifest rows (path, sha256, mode, size, kind, status)
    await restore(task_id, ...)       put the originals back as ordinary attended writes through ``gate.decide``

Rules that carry the safety argument:
  * Outside ``task_scope`` (``current_task`` unset) the hook does nothing: no task, no checkpoint, no promise.
  * Protected paths (gate.is_protected_path: .env, iris.db, config.json, keys, the hub's own state) and symlinks are never
    copied, so a checkpoint can never become a way to read a secret, and are never restored onto (a tampered manifest
    cannot aim a restore at protected state).
  * Caps: 500 MB per rolling day across all tasks, 50 MB per file (a folder counts as one item of its total size, at most
    MAX_DIR_FILES files), 24 h retention. Over a cap the step PROCEEDS without a checkpoint and the manifest says so
    (``status: "skipped"``, fixed reason): no silent promise.
  * Crash safety: the copy lands under a temp name, is renamed, THEN the manifest row is written (tmp + ``os.replace``).
    A crash between copy and write leaves an orphan the sweep removes; a manifest row whose operation never ran restores
    as a no-op (the file already matches its checkpoint).
  * Restore verifies the stored copy against the manifest sha256 before writing, is gated (attended user call; ASK ->
    confirmation card; voice origin always asks; overwriting a different existing file always asks), and is journalled.
    The task id is reduced to a safe directory name; paths in messages are never echoed.
Time is ``hub.clock``; the directory is ``<data dir>/checkpoints`` (``hub.paths.data_dir``).

Wiring note: the runner (hotspot H2, another owner) enters ``task_scope(task_id)`` around a task; until then the hook is inert.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
import os
import re
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from hub import clock as hub_clock

log = logging.getLogger("iris.autonomy.checkpoints")

MAX_DAY_BYTES = 500 * 1024 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_DIR_FILES = 2000
RETENTION_H = 24
MUTATING_TOOLS = frozenset({"file_move", "file_rename", "file_delete"})
_PATH_KEY = {"file_move": "source", "file_rename": "path", "file_delete": "path"}
_SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]")

current_task: contextvars.ContextVar["str | None"] = contextvars.ContextVar("iris_checkpoint_task", default=None)


@contextlib.contextmanager
def task_scope(task_id: str | None) -> Iterator[None]:
    tok = current_task.set(task_id or None)
    try:
        yield
    finally:
        current_task.reset(tok)


def _now() -> datetime:
    return hub_clock.get().now().astimezone(timezone.utc)


def root() -> Path:
    from hub import paths
    return paths.data_dir() / "checkpoints"


def _safe_id(task_id: str) -> str:
    s = _SAFE_ID.sub("_", str(task_id))[:64].strip(".")
    return s or hashlib.sha256(str(task_id).encode()).hexdigest()[:16]


def _task_dir(task_id: str) -> Path:
    return root() / _safe_id(task_id)


def _manifest_path(task_id: str) -> Path:
    return _task_dir(task_id) / "manifest.json"


def _read_manifest(task_id: str) -> list[dict]:
    try:
        data = json.loads(_manifest_path(task_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []


def _write_manifest(task_id: str, rows: list[dict]) -> None:
    p = _manifest_path(task_id)
    tmp = p.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(rows), encoding="utf-8")
    os.replace(tmp, p)


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _tree(p: Path) -> tuple[str, int, int]:
    """(digest, bytes, files) of a folder; digest covers relative names and file hashes. Raises OSError past the cap."""
    h, total, n = hashlib.sha256(), 0, 0
    for dirpath, dirs, files in os.walk(p, followlinks=False):
        dirs.sort()
        for name in sorted(files):
            fp = Path(dirpath) / name
            n += 1
            if n > MAX_DIR_FILES or fp.is_symlink():
                raise OSError("tree too large or contains a link")
            total += fp.stat().st_size
            if total > MAX_FILE_BYTES:
                raise OSError("tree too large")
            h.update(fp.relative_to(p).as_posix().encode() + b"\0" + _sha256_file(fp).encode())
    return h.hexdigest(), total, n


def _used_bytes() -> int:
    total = 0
    cutoff = _now() - timedelta(hours=24)
    try:
        dirs = [d for d in root().iterdir() if d.is_dir()]
    except OSError:
        return 0
    for d in dirs:
        for r in _read_manifest(d.name):
            try:
                if r.get("status") == "kept" and datetime.fromisoformat(r["at"]) >= cutoff:
                    total += int(r.get("size") or 0)
            except (KeyError, ValueError, TypeError):
                continue
    return total


def _skip_row(path: str, op: str, reason: str) -> dict:
    return {"path": path, "op": op, "status": "skipped", "reason": reason, "at": _now().isoformat(timespec="seconds")}


def before_op(tool: str, args: dict) -> dict | None:
    """The fileops hook. Returns the manifest row (or None when there is no task / not a mutating file tool). Never raises."""
    task_id = current_task.get()
    if not task_id or tool not in MUTATING_TOOLS:
        return None
    try:
        return _checkpoint(task_id, tool, args if isinstance(args, dict) else {})
    except Exception:  # noqa: BLE001 - a checkpoint failure must never block or break the operation itself
        log.warning("checkpoint of %s failed", tool, exc_info=True)
        return None


def _checkpoint(task_id: str, tool: str, args: dict) -> dict | None:
    from hub.autonomy import gate
    from hub.tools import fileops
    try:
        src = fileops.literal_path(args.get(_PATH_KEY[tool]), "path")
    except Exception:  # noqa: BLE001 - the op will fail on its own; nothing to keep
        return None
    path = str(src)
    td = _task_dir(task_id)
    td.mkdir(parents=True, exist_ok=True)
    rows = _read_manifest(task_id)

    def record(row: dict) -> dict:
        rows.append(row)
        _write_manifest(task_id, rows)
        return row

    if gate.is_protected_path(path) or gate.is_protected_path(src.name):
        return record(_skip_row(path, tool, "protected"))
    if fileops._is_link(src):
        return record(_skip_row(path, tool, "link"))
    kind = "dir" if src.is_dir() else "file"
    try:
        if kind == "file":
            size = src.stat().st_size
            if size > MAX_FILE_BYTES:
                return record(_skip_row(path, tool, "too_large"))
            digest, nfiles = _sha256_file(src), 1
        else:
            digest, size, nfiles = _tree(src)
    except OSError:
        return record(_skip_row(path, tool, "too_large"))
    if _used_bytes() + size > MAX_DAY_BYTES:
        return record(_skip_row(path, tool, "daily_cap"))
    stored = uuid.uuid4().hex[:12]
    dest, tmp = td / stored, td / f"{stored}.part"
    try:
        if kind == "file":
            shutil.copy2(src, tmp)
        else:
            shutil.copytree(src, tmp, symlinks=True)
        os.replace(tmp, dest)
    except OSError:
        if tmp.is_dir():
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            tmp.unlink(missing_ok=True)
        return record(_skip_row(path, tool, "copy_failed"))
    try:
        mode = src.stat().st_mode & 0o7777
    except OSError:
        mode = None
    return record({"path": path, "op": tool, "kind": kind, "stored": stored, "sha256": digest, "size": size,
                   "files": nfiles, "mode": mode, "status": "kept", "at": _now().isoformat(timespec="seconds")})


def list_task(task_id: str) -> list[dict]:
    return _read_manifest(task_id)


def sweep() -> dict[str, int]:
    """Remove task checkpoint directories whose newest entry (or, for an orphan with no manifest, whose mtime) is older
    than RETENTION_H. Never raises."""
    removed = 0
    cutoff = _now() - timedelta(hours=RETENTION_H)
    try:
        dirs = [d for d in root().iterdir() if d.is_dir()]
    except OSError:
        return {"removed": 0}
    for d in dirs:
        try:
            ats = [datetime.fromisoformat(r["at"]) for r in _read_manifest(d.name) if r.get("at")]
            newest = max(ats) if ats else datetime.fromtimestamp(d.stat().st_mtime, tz=timezone.utc)
            if newest < cutoff:
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
        except (OSError, ValueError):
            log.debug("sweep skipped %s", d, exc_info=True)
    return {"removed": removed}


# ----------------------------------------------------------------------------------------------------- restore

def _reply(ok: bool, text: str, state: str, restored: int = 0, skipped: int = 0) -> dict:
    return {"ok": ok, "text": text, "state": state, "restored": restored, "skipped": skipped}


def _verified(td: Path, row: dict) -> Path | None:
    stored = str(row.get("stored") or "")
    p = td / stored
    if not re.fullmatch(r"[0-9a-f]{12}", stored) or not p.exists():
        return None
    try:
        got = _sha256_file(p) if row.get("kind") == "file" else _tree(p)[0]
    except OSError:
        return None
    return p if got == row.get("sha256") else None


def _same(target: Path, row: dict) -> bool:
    try:
        if row.get("kind") == "file":
            return target.is_file() and _sha256_file(target) == row.get("sha256")
        return target.is_dir() and _tree(target)[0] == row.get("sha256")
    except OSError:
        return False


def _default_write(src: Path, target: Path, kind: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if kind == "file":
        shutil.copy2(src, target)
    else:
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(src, target, symlinks=True)


async def restore(task_id: str, *, ws: Any = None, device: str | None = None, voice: bool = True,
                  confirmer: Any = None, writer: Callable[[Path, Path, str], None] | None = None) -> dict:
    """Restore every ``kept`` original of ``task_id`` (newest first). Each is an attended user write through the gate
    (confirmation card on ASK, always for a voice origin or when it would overwrite different content) and a journal
    row. Stops at the first declined or failed item. Never raises."""
    from hub.agent import risk as risk_gate
    from hub.autonomy import approvals, gate, journal
    from hub.tools import registry
    try:
        allrows = _read_manifest(task_id)
        rows = [r for r in reversed(allrows) if r.get("status") == "kept"]
        skipped = sum(1 for r in allrows if r.get("status") == "skipped")
        if not rows:
            return _reply(False, "I have no checkpoints for that task.", "none", 0, skipped)
        td, restored = _task_dir(task_id), 0
        write = writer or _default_write
        for row in rows:
            path = str(row.get("path") or "")
            if gate.is_protected_path(path) or gate.is_protected_path(Path(path).name):
                skipped += 1
                continue
            src = _verified(td, row)
            if src is None:
                return _reply(False, f"A saved copy is missing or damaged, so I stopped after restoring {restored}.",
                              "damaged", restored, skipped)
            target = Path(path)
            exists = os.path.lexists(target)
            if exists and _same(target, row):
                continue                                                  # the op never ran / already restored
            args = {"path": path}
            call = gate.build_call("file_write", args, device)
            decision = gate.decide(call, gate.GateContext(attended=True, initiator="user", taint="none"),
                                   gate.state_from_settings())
            if decision.verdict is gate.Verdict.DENY:
                return _reply(False, f"I can't restore that right now: {decision.reason}.", "denied", restored, skipped)
            if decision.verdict is gate.Verdict.ASK or voice or exists or gate.is_always_confirm(call):
                _approved, denied = await risk_gate.request_confirmation(
                    ws, tool="file_write", summary="Restore a file from this task's checkpoint",
                    log_summary="restore checkpointed file", preview=target.name,
                    risk=call.risk if call.risk != "none" else "destructive",
                    reason=("restoring over different content" if exists else "restore from a checkpoint"),
                    target_device=device, confirmer=confirmer, timeout=registry.CONFIRMATION_TIMEOUT_SECONDS)
                if denied is not None:
                    return _reply(False, f"Okay, I stopped after restoring {restored}.", "declined", restored, skipped)
            jctx = {"initiator": "user", "attended": True, "task_id": f"restore:{_safe_id(task_id)}", "taint": "none"}
            if gate.is_always_confirm(call):     # the human just confirmed on the card: record that as the I0 approval
                ap = approvals.request(mode="live", tool="file_write", args=args, device=device, risk=call.risk,
                                       summary="restore checkpointed file")
                approvals.decide(ap["id"], True, "user")
                approvals.consume(ap["id"], tool="file_write", args=args, device=device, attended=True)
                jctx["approval_id"] = ap["id"]
            call_d = {"tool": "file_write", "args": args, "device": device, "domain": call.domain, "risk": call.risk,
                      "always_confirm": call.always_confirm}

            async def go(src=src, target=target, kind=row.get("kind", "file"), mode=row.get("mode")) -> str:
                write(src, target, kind)
                if kind == "file" and isinstance(mode, int):
                    with contextlib.suppress(OSError):
                        os.chmod(target, mode)
                return "restored"
            try:
                await journal.dispatch(call_d, jctx, go)
            except (journal.JournalError, OSError):
                log.warning("restore of a checkpoint failed", exc_info=True)
                return _reply(False, f"I couldn't restore one file, so I stopped after {restored}.", "failed", restored, skipped)
            restored += 1
        return _reply(restored > 0, f"Restored {restored} item(s) from the task checkpoint."
                      + (f" {skipped} could not be checkpointed." if skipped else ""), "restored", restored, skipped)
    except Exception:  # noqa: BLE001 - report, never crash the socket
        log.exception("checkpoint restore crashed")
        return _reply(False, "I couldn't restore that.", "error")


COMPONENT = {"name": "checkpoints"}
