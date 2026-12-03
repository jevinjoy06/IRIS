"""R4-05b: ``GET /api/health``, the read-only summary behind the client's status dot. Any signed-in client may read it.

Seven checks, none of which calls a model, loads one, or leaves this machine unless the owner's own Ollama is remote:

  hub (answering at all), model runner (Ollama ``/api/version`` only), disk space, memory file (``PRAGMA quick_check``),
  backup age, update available (reads ``runtime/update_available.json`` if the update checker left one; NO network call),
  devices connected.

Every check is ``{id, state, side, words}``: ``state`` ok | warn | bad | info, ``side`` names WHICH part is the problem
("hub", "model", "disk", "memory", "backup", "update", "devices") so the app can say which side is down (the hub is fine
but Ollama is not; this device can not reach the hub at all is the client's own wording when this route is unreachable).
``words`` are fixed templates: no paths, tokens, exception text or device ids ever appear in the answer. Results are
cached for a few seconds so a status dot polling from many clients cannot become load.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import threading
import time
import urllib.request
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from hub import backup, devices, paths

router = APIRouter(prefix="/api/health")

GiB = 1024 ** 3
CACHE_S = 5.0
DB_CACHE_S = 300.0     # quick_check reads the whole file; once per 5 minutes is plenty
OLLAMA_TIMEOUT_S = 1.5
RANK = {"ok": 0, "info": 0, "warn": 1, "bad": 2}

_cache: dict[str, tuple[float, object]] = {}
_locks: dict[str, threading.Lock] = {}


def _chk(id_: str, state: str, side: str, words: str) -> dict:
    return {"id": id_, "state": state, "side": side, "words": words}


# ------------------------------------------------------------------------------------------------ pure evaluators
def eval_ollama(answering: bool | None) -> dict:
    if answering is None:
        return _chk("model", "info", "model", "Not checked yet.")
    if answering:
        return _chk("model", "ok", "model", "The model runner (Ollama) is answering.")
    return _chk("model", "bad", "model", "The hub is running, but the model runner (Ollama) is not answering, so IRIS "
                                         "cannot think right now. It will answer again as soon as Ollama is back.")


def eval_disk(free_bytes: int | None) -> dict:
    if free_bytes is None:
        return _chk("disk", "info", "disk", "Disk space could not be checked.")
    if free_bytes < 2 * GiB:
        return _chk("disk", "bad", "disk", "The hub PC's disk is almost full, so IRIS may not be able to save new memory.")
    if free_bytes < 10 * GiB:
        return _chk("disk", "warn", "disk", "The hub PC's disk space is getting low.")
    return _chk("disk", "ok", "disk", "There is plenty of disk space on the hub PC.")


def eval_database(ok: bool | None) -> dict:
    if ok is None:
        return _chk("memory", "info", "memory", "IRIS's memory file could not be checked just now.")
    if ok:
        return _chk("memory", "ok", "memory", "IRIS's memory file is healthy.")
    return _chk("memory", "bad", "memory", "IRIS's memory file failed its check. Restore a backup from Settings.")


def eval_backup(age_s: float | None, have_db: bool = True) -> dict:
    if age_s is None:
        if have_db:
            return _chk("backup", "warn", "backup", "There is no backup of IRIS's memory yet.")
        return _chk("backup", "info", "backup", "Nothing to back up yet.")
    if age_s > 7 * 86400:
        return _chk("backup", "warn", "backup", "There has been no backup for over a week.")
    if age_s > 36 * 3600:
        return _chk("backup", "warn", "backup", "The last backup is a few days old.")
    return _chk("backup", "ok", "backup", "A recent backup exists.")


def eval_update(version: str | None) -> dict:
    if version:
        return _chk("update", "info", "update", f"IRIS {version} is ready to install.")
    return _chk("update", "info", "update", "No update is waiting.")


def eval_clients(n: int) -> dict:
    if n <= 0:
        return _chk("clients", "info", "devices", "No device is connected right now.")
    return _chk("clients", "ok", "devices", f"{n} device{'s' if n != 1 else ''} connected.")


def overall(checks: list[dict]) -> str:
    worst = max((RANK[c["state"]] for c in checks), default=0)
    return {0: "ok", 1: "warn", 2: "bad"}[worst]


# --------------------------------------------------------------------------------------------------------- probes
def _ollama_answering() -> bool:
    try:
        from hub import models
        root = models._ollama_root()
        with urllib.request.urlopen(root + "/api/version", timeout=OLLAMA_TIMEOUT_S) as r:  # noqa: S310 - owner's own config
            return 200 <= r.status < 300
    except Exception:  # noqa: BLE001 - any failure = "not answering"; never surfaced verbatim
        return False


def _free_bytes() -> int | None:
    try:
        return shutil.disk_usage(paths.data_dir()).free
    except OSError:
        return None


def _quick_check(db: Path) -> bool | None:
    if not db.is_file():
        return None
    try:
        conn = sqlite3.connect(paths.sqlite_ro_uri(db), uri=True, timeout=2)
        try:
            return conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        finally:
            conn.close()
    except sqlite3.OperationalError:
        return None      # busy / locked / unreadable right now: not proof of damage
    except sqlite3.DatabaseError:
        return False     # not a database / malformed


def _backup_age() -> float | None:
    try:
        newest = backup.list_backups()
        return max(0.0, time.time() - newest[-1].stat().st_mtime) if newest else None
    except OSError:
        return None


def _update_version() -> str | None:
    try:
        d = json.loads((paths.data_dir() / "runtime" / "update_available.json").read_text(encoding="utf-8"))
        v = str(d.get("version", ""))[:32]
        return v if v and all(c.isalnum() or c in ".-+" for c in v) else None
    except (OSError, ValueError, AttributeError):
        return None


def _cached(key: str, ttl: float, fn):
    """One probe at a time per key: a burst of polls waits for the running probe instead of each starting its own
    (a PRAGMA quick_check holds a read transaction on the live database for as long as it runs)."""
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    with _locks.setdefault(key, threading.Lock()):
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
        val = fn()
        _cache[key] = (time.monotonic(), val)
        return val


def collect() -> dict:
    """Blocking; call from a thread. Never raises."""
    db = paths.db_path()
    checks = [
        _chk("hub", "ok", "hub", "The IRIS hub is running."),
        eval_ollama(_cached("ollama", CACHE_S, _ollama_answering)),
        eval_disk(_cached("disk", CACHE_S, _free_bytes)),
        eval_database(_cached("db", DB_CACHE_S, lambda: _quick_check(db))),
        eval_backup(_cached("backup", CACHE_S, _backup_age), have_db=db.is_file()),
        eval_update(_update_version()),
        eval_clients(sum(1 for d in devices.list_connected() if not d["is_hub"])),
    ]
    return {"overall": overall(checks), "checks": checks, "checked_at": time.time()}


@router.get("")
async def get_health() -> JSONResponse:
    try:
        body = await asyncio.to_thread(collect)
    except Exception:  # noqa: BLE001 - the dot must still get an answer; details stay in the hub log
        import logging
        logging.getLogger("iris.health").exception("health summary failed")
        body = {"overall": "warn", "checks": [_chk("hub", "warn", "hub", "IRIS could not finish its self-check just now.")],
                "checked_at": time.time()}
    return JSONResponse(body, headers={"Cache-Control": "no-store"})
