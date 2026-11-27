"""R2-15 K1: find owner skills on disk, pin them by SHA-256, and track their health.

Trust model
* Skills load ONLY from the owner's folder (``IRIS_SKILLS_DIR``, else ``<data dir>/owner_skills``; named so it can
  never be the ``hub/skills`` source package in a dev checkout). Nothing is fetched, imported or executed: a skill is
  one data file (``skill.json`` only, <= 64 KB; YAML is not accepted because alias/anchor expansion can exhaust memory) and a folder holding code
  (``.py .js .ps1 .bat ...``) is refused.
* A skill runs only while its current file hash equals the hash the owner approved (the pin). Any change, even a
  whitespace edit, puts it back to ``pending`` until the owner approves that exact hash again (``approve`` takes the
  hash the owner reviewed, so a file swapped after the review cannot ride the approval).
* Three runtime failures in a row disable it (``record_failure``); only the owner re-enables it.
* Links/junctions, hidden folders and anything outside the folder are skipped. Local-only mode blocks a skill that
  declares cloud egress.

Statuses: ``approved`` (runnable), ``pending`` (new or changed), ``disabled``, ``blocked`` (local-only mode),
``invalid`` (error text in ``error``).
"""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import time
from pathlib import Path

from hub import memory, paths
from hub.skills import manifest as mf

log = logging.getLogger("iris.skills")

MAX_FILE = 64 * 1024
MAX_SKILLS = 50
MAX_FAILURES = 3
FILE_NAMES = ("skill.json",)
CODE_SUFFIXES = {".py", ".pyw", ".js", ".mjs", ".cjs", ".ts", ".ps1", ".psm1", ".bat", ".cmd", ".sh", ".exe", ".dll",
                 ".vbs", ".wsf", ".jar", ".msi", ".com", ".scr", ".lnk"}
SKILLS_DIR: Path | None = None  # tests override

_SCHEMA = """CREATE TABLE IF NOT EXISTS skill_pins (
    name TEXT PRIMARY KEY, sha256 TEXT NOT NULL, approved_text TEXT NOT NULL, approved_at REAL NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, failures INTEGER NOT NULL DEFAULT 0, last_error TEXT, updated REAL NOT NULL)"""


class SkillError(ValueError):
    """Refused skill operation; the message is safe to show the owner."""


def skills_dir() -> Path:
    env = os.environ.get("IRIS_SKILLS_DIR", "").strip()
    return SKILLS_DIR or (Path(env) if env else paths.data_dir() / "owner_skills")


def _conn() -> sqlite3.Connection:
    c = memory._connect()
    c.execute(_SCHEMA)
    return c


def _is_link(p: Path) -> bool:
    try:
        if p.is_symlink():
            return True
        st = os.lstat(p)
        return bool(getattr(st, "st_file_attributes", 0) & 0x400)  # Windows reparse point (junction)
    except OSError:
        return True


def _parse(text: str) -> object:
    return json.loads(text)


def _read_skill_file(folder: Path) -> tuple[str, bytes]:
    found = [n for n in FILE_NAMES if (folder / n).exists()]
    if not found:
        other = next((c.name for c in folder.iterdir() if c.name.lower().startswith("skill.")), None)
        raise mf.ManifestError("skill.yaml is not supported; use skill.json" if other and other.lower().endswith(
            (".yaml", ".yml")) else "no skill.json in this folder")
    f = folder / found[0]
    if _is_link(f) or not f.is_file():
        raise mf.ManifestError("the skill file must be a plain file")
    if f.stat().st_size > MAX_FILE:
        raise mf.ManifestError(f"the skill file is larger than {MAX_FILE // 1024} KB")
    return found[0], f.read_bytes()


def _pin(name: str) -> sqlite3.Row | None:
    with _conn() as c:
        return c.execute("SELECT * FROM skill_pins WHERE name=?", (name,)).fetchone()


def _load_one(folder: Path, tools: frozenset[str] | None, local_only: bool) -> dict:
    name = folder.name
    info: dict = {"name": name, "status": "invalid", "sha256": None, "manifest": None, "error": None, "text": None,
                  "source": "owner"}
    try:
        code = next((c.name for c in folder.iterdir() if c.suffix.lower() in CODE_SUFFIXES), None)
        if code:
            raise mf.ManifestError(f"{code}: skills are data only; code files are not supported")
        _fname, raw = _read_skill_file(folder)
    except mf.ManifestError as e:
        info["error"] = str(e)
        return info
    except OSError as e:
        info["error"] = f"could not read the folder: {type(e).__name__}"
        return info
    return _evaluate(info, raw, name, tools, local_only)


def _load_library(name: str, path: Path, local_only: bool) -> dict:
    """A built-in library skill: same validation and pin as an owner skill, plus the library-only rules."""
    from hub.skills import library
    info: dict = {"name": name, "status": "invalid", "sha256": None, "manifest": None, "error": None, "text": None,
                  "source": "library"}
    try:
        if path.stat().st_size > MAX_FILE:
            raise mf.ManifestError(f"the skill file is larger than {MAX_FILE // 1024} KB")
        raw = path.read_bytes()
    except mf.ManifestError as e:
        info["error"] = str(e)
        return info
    except OSError as e:
        info["error"] = f"could not read the file: {type(e).__name__}"
        return info
    return _evaluate(info, raw, name, library.ALLOWED_TOOLS, local_only, library.extra_checks)


def _evaluate(info: dict, raw: bytes, name: str, tools: frozenset[str] | None, local_only: bool, extra=None) -> dict:
    try:
        info["sha256"] = hashlib.sha256(raw).hexdigest()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise mf.ManifestError("the skill file is not UTF-8 text") from None
        info["text"] = text
        try:
            data = _parse(text)
        except mf.ManifestError:
            raise
        except Exception as e:  # noqa: BLE001 - JSON syntax errors, RecursionError on hostile nesting
            raise mf.ManifestError(f"could not read the skill file: {type(e).__name__}") from None
        info["manifest"] = mf.validate(data, folder_name=name, tools=tools)
        if extra:
            extra(info["manifest"])
    except mf.ManifestError as e:
        info["error"] = str(e)
        info["manifest"] = None
        return info
    pin = _pin(name)
    if pin is None or pin["sha256"] != info["sha256"]:
        info["status"] = "pending"
    elif not pin["enabled"]:
        info["status"] = "disabled"
    else:
        info["status"] = "approved"
    if info["status"] == "approved" and local_only and info["manifest"]["permissions"]["egress"] == "cloud":
        info["status"] = "blocked"
        info["error"] = "blocked by local-only mode (this skill sends data to an outside service)"
    info["failures"] = pin["failures"] if pin else 0
    return info


def scan(root: Path | None = None, tools: frozenset[str] | None = None, local_only: bool | None = None) -> list[dict]:
    """Every skill folder under the owner folder, with status. Never raises; a bad folder is an ``invalid`` row."""
    base = Path(root) if root else skills_dir()
    if local_only is None:
        from hub.connectors import egress
        local_only = egress.local_only()
    folders: list[Path] = []
    try:
        if base.is_dir() and not _is_link(base):
            folders = sorted((p for p in base.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))
                              and not _is_link(p)), key=lambda p: p.name)
    except OSError as e:
        log.warning("skills folder unreadable: %s", type(e).__name__)
    infos = [_load_one(folder, tools, bool(local_only)) for folder in folders[:MAX_SKILLS]]
    if root is None:  # W6-19: built-in library skills; never trusted, pending until the owner approves
        from hub.skills import library
        taken = {i["name"] for i in infos}
        infos += [_load_library(n, p, bool(local_only)) for n, p in library.entries() if n not in taken]
    out, phrases = [], {}
    for info in infos:
        m = info["manifest"]
        if m and info["status"] != "invalid":
            clash = next((phrases[p] for p in m["phrases"] if p in phrases), None)
            if clash:
                info.update(status="invalid", error=f"a trigger phrase is already used by the skill {clash!r}")
            else:
                phrases.update({p: info["name"] for p in m["phrases"]})
        out.append(info)
    return out


def get(name: str, **kw) -> dict | None:
    return next((s for s in scan(**kw) if s["name"] == name), None)


def active(**kw) -> dict[str, dict]:
    """name -> validated manifest of every skill that may run right now (approved, enabled, not blocked)."""
    return {s["name"]: s["manifest"] for s in scan(**kw) if s["status"] == "approved"}


def review(name: str, **kw) -> dict:
    """What the Skills view shows before approval: hash, text, what changed since the approved version."""
    s = get(name, **kw)
    if s is None:
        raise SkillError("no such skill")
    pin = _pin(name)
    previous = pin["approved_text"] if pin else ""
    diff = "".join(difflib.unified_diff(previous.splitlines(True), (s["text"] or "").splitlines(True),
                                        "approved", "current", n=2))
    return {"name": name, "status": s["status"], "sha256": s["sha256"], "error": s["error"], "text": s["text"],
            "previous_text": previous or None, "diff": diff, "first_review": pin is None,
            "permissions": mf.describe_permissions(s["manifest"]) if s["manifest"] else []}


def approve(name: str, sha256: str, **kw) -> dict:
    """Owner action: pin exactly the reviewed hash. Refused if the file changed since, or if it is invalid."""
    s = get(name, **kw)
    if s is None:
        raise SkillError("no such skill")
    if s["manifest"] is None:
        raise SkillError(f"this skill cannot be approved: {s['error']}")
    if s["status"] == "invalid":
        raise SkillError(f"this skill cannot be approved: {s['error']}")
    if not isinstance(sha256, str) or sha256.lower() != s["sha256"]:
        raise SkillError("the skill changed since you reviewed it; review it again")
    now = time.time()
    with _conn() as c:
        c.execute("INSERT INTO skill_pins(name, sha256, approved_text, approved_at, enabled, failures, last_error, updated)"
                  " VALUES (?,?,?,?,1,0,NULL,?) ON CONFLICT(name) DO UPDATE SET sha256=excluded.sha256,"
                  " approved_text=excluded.approved_text, approved_at=excluded.approved_at, enabled=1, failures=0,"
                  " last_error=NULL, updated=excluded.updated", (name, s["sha256"], s["text"], now, now))
    return get(name, **kw)


def revoke(name: str) -> None:
    """Owner action: forget the approval (the skill goes back to pending)."""
    with _conn() as c:
        c.execute("DELETE FROM skill_pins WHERE name=?", (name,))


def set_enabled(name: str, enabled: bool) -> None:
    """Owner action: disable, or re-enable after auto-disable (resets the failure count)."""
    with _conn() as c:
        cur = c.execute("UPDATE skill_pins SET enabled=?, failures=0, updated=? WHERE name=?",
                        (int(bool(enabled)), time.time(), name))
    if cur.rowcount == 0:
        raise SkillError("approve the skill first")


def record_failure(name: str, error: str = "") -> dict:
    """A runtime failure. The third in a row disables the skill. Returns {failures, disabled}."""
    msg = str(error or "")[:200]
    with _conn() as c:
        c.execute("UPDATE skill_pins SET failures=failures+1, last_error=?, updated=? WHERE name=?",
                  (msg, time.time(), name))
        row = c.execute("SELECT failures, enabled FROM skill_pins WHERE name=?", (name,)).fetchone()
        if row is None:
            return {"failures": 0, "disabled": False}
        if row["failures"] >= MAX_FAILURES and row["enabled"]:
            c.execute("UPDATE skill_pins SET enabled=0 WHERE name=?", (name,))
            log.warning("skill %s disabled after %d failures", name, row["failures"])
            return {"failures": row["failures"], "disabled": True}
        return {"failures": row["failures"], "disabled": not row["enabled"]}


def record_success(name: str) -> None:
    with _conn() as c:
        c.execute("UPDATE skill_pins SET failures=0 WHERE name=?", (name,))


def delete(name: str) -> bool:
    """Owner action: remove the skill folder (plain folder directly under the owner folder only) and its pin."""
    base = skills_dir()
    if not name or name != Path(name).name or name.startswith((".", "_")) or _is_link(base):
        raise SkillError("no such skill")
    folder = base / name
    try:
        if not folder.is_dir() or _is_link(folder) or folder.resolve().parent != base.resolve():
            raise SkillError("no such skill")
        for p in folder.rglob("*"):
            if _is_link(p):
                raise SkillError("this folder contains a link; remove it by hand")
        shutil.rmtree(folder)
    except OSError as e:
        raise SkillError(f"could not delete the folder: {type(e).__name__}") from None
    revoke(name)
    return True
