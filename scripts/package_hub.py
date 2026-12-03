#!/usr/bin/env python
"""Stage the hub for packaging: python scripts/package_hub.py [--out dist] [--checksums] [--check-lock]

Produces (all under dist/, gitignored):
  dist/hub-bundle/             hub/ sources + static + models.json + requirements(+lock) + packaging/hubctl.py
                               + the few client and script files the hub loads (OUTSIDE_HUB_FILES)
                               + hub/VERSION stamp + MANIFEST.json (per-file sha256/size). The Electron
                               installer ships this folder as resources/hub-bundle.
  dist/iris-hub-<ver>.zip      the same bundle as a deterministic zip (fixed timestamps, sorted entries)
  dist/SHA256SUMS.txt          checksums of the zip and of every installer artifact in dist/installer
  dist/size-report.txt         sizes of the above

Reproducible: sorted traversal, no timestamps in the manifest, fixed zip dates. The version is
clients/laptop/package.json's "version" (the single source of truth); the git commit is recorded
if available.

What ships is an ALLOW-LIST (``ships``): hub/ Python modules inside real packages, plus the data files named in
HUB_DATA_FILES, plus PACKAGING_FILES and OUTSIDE_HUB_FILES. hub/ is also a dev hub's data directory (keys, databases, secrets,
attachments, ...), so anything not named is left out, including files that do not exist yet.

Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXED_ZIP_DATE = (2020, 1, 1, 0, 0, 0)

# QW-01: this spawns `git` with a cwd the caller controls (ROOT); it must not hand it the
# packager's full environment (CI secrets, publish tokens, ...). Minimal allowlist only,
# kept inline (not imported from hub.tools.safe_env) so this script stays standard-library-only.
_ENV_ALLOW = {
    "PATH", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "TEMP", "TMP",
    "HOME", "HOMEDRIVE", "HOMEPATH", "USERPROFILE", "USERNAME",
}


def _minimal_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k in _ENV_ALLOW}

# Every non-Python file under hub/ that ships. tests/test_package_leak.py fails when a tracked file is missing here.
# Never add a file the hub writes at run time.
HUB_DATA_FILES = frozenset({
    ".env.template", "mcp.json.example", "models.json", "model_tiers.json", "safety_words.txt", "sensitive_lexicon.json",
    "requirements.txt", "requirements.lock.txt", "requirements-optional.txt",
    "static/index.html", "livecams/catalog.json",
    "skills/library/grocery-list.json", "skills/library/journal.json", "skills/library/meal-plan.json",
    "skills/library/meeting-prep.json", "skills/library/read-later.json", "skills/library/study-session.json",
    "forge/WIRING.md", "integrations/README.md", "proactive/README.md", "watch/README.md", "docs/tunnel.md",
})
PACKAGING_FILES = ("packaging/hubctl.py", "packaging/lkg.py")
# Files outside hub/ that the running hub loads, shipped at the same relative path. One by one, never a folder: these
# folders also hold client config and developer tools. tests/test_package_runtime_files.py fails when one is missing.
OUTSIDE_HUB_FILES = (
    "clients/laptop/devtools_helper.py",   # hub/tools/devtools.py: process, volume, media, network, battery, OCR tools
    "clients/laptop/sys_actions.py",       # imported by devtools_helper.py
    "clients/laptop/sys_health.py",        # hub/tools/machine_health.py
    "scripts/tools_inventory.py",          # hub/tools/meta_tools.py: tool_inventory, find_tools
    "scripts/tools_doc.py",                # imported by tools_inventory.py
)


def read_version(root: Path = ROOT) -> str:
    return json.loads((root / "clients" / "laptop" / "package.json").read_text(encoding="utf-8"))["version"]


def git_commit(root: Path = ROOT) -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=root, capture_output=True,
                              text=True, timeout=10, check=True, env=_minimal_env()).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def ships(rel: str, packages: set[str]) -> bool:
    """May ``rel`` (posix, relative to hub/) leave this machine? ``packages``: the hub/-relative directories that hold
    an ``__init__.py``. A module counts only when every directory above it is a package, so Python files the hub stores
    as data (attachments, checkpoint copies, a runtime venv) are refused."""
    if rel in HUB_DATA_FILES:
        return True
    *dirs, name = rel.split("/")
    if not (name.endswith(".py") and name[:-3].isidentifier()):
        return False
    return all("/".join(dirs[:i]) in packages for i in range(1, len(dirs) + 1))


def packages_of(rels: list[str]) -> set[str]:
    return {r.rsplit("/", 1)[0] for r in rels if r.endswith("/__init__.py")}


def collect(root: Path = ROOT) -> list[tuple[Path, str]]:
    """(source, bundle-relative posix path) for every file that ships, sorted."""
    hub = root / "hub"
    found = {p.relative_to(hub).as_posix(): p for p in hub.rglob("*") if p.is_file() and not p.is_symlink()}
    packages = packages_of(list(found))
    items = [(src, "hub/" + rel) for rel, src in found.items() if ships(rel, packages)]
    items += [(root / rel, rel) for rel in PACKAGING_FILES + OUTSIDE_HUB_FILES]
    return sorted(items, key=lambda t: t[1])


def check_lock(root: Path = ROOT) -> list[str]:
    """Names in hub/requirements.txt missing from the lock (stale lock => rebuild it)."""
    def names(text: str) -> set[str]:
        out = set()
        for line in text.splitlines():
            m = re.match(r"^([A-Za-z0-9_.-]+)", line.strip())
            if m and not line.strip().startswith(("#", "-")):
                out.add(re.sub(r"[-_.]+", "-", m.group(1)).lower())
        return out

    lock = root / "hub" / "requirements.lock.txt"
    if not lock.is_file():
        return ["<lock file missing>"]
    locked = {n for n in names(lock.read_text(encoding="utf-8"))}
    return sorted(names((root / "hub" / "requirements.txt").read_text(encoding="utf-8")) - locked)


def stage(out: Path, root: Path = ROOT) -> dict:
    version = read_version(root)
    missing = check_lock(root)
    if missing:
        raise RuntimeError("requirements.lock.txt is stale (missing: " + ", ".join(missing) + ").\n"
                         "Regenerate: pip-compile --generate-hashes --strip-extras "
                         "--output-file=hub/requirements.lock.txt hub/requirements.txt")
    bundle = out / "hub-bundle"
    if bundle.exists():
        shutil.rmtree(bundle)
    files = []
    for src, rel in collect(root):
        dst = bundle / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        files.append({"path": rel, "size": dst.stat().st_size, "sha256": sha256_file(dst)})
    (bundle / "hub" / "VERSION").write_text(version + "\n", encoding="utf-8")
    files.append({"path": "hub/VERSION", "size": len(version) + 1,
                  "sha256": sha256_file(bundle / "hub" / "VERSION")})
    files.sort(key=lambda f: f["path"])
    manifest = {"name": "iris-hub", "version": version, "commit": git_commit(root), "files": files}
    (bundle / "MANIFEST.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    zip_path = out / f"iris-hub-{version}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in sorted(bundle.rglob("*")):
            if p.is_file():
                info = zipfile.ZipInfo(p.relative_to(bundle).as_posix(), FIXED_ZIP_DATE)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                z.writestr(info, p.read_bytes())
    return {"bundle": bundle, "zip": zip_path, "manifest": manifest}


def write_checksums(out: Path) -> Path:
    targets = sorted(list(out.glob("iris-hub-*.zip")) + list((out / "installer").glob("*"))
                     if (out / "installer").is_dir() else list(out.glob("iris-hub-*.zip")))
    keep = [t for t in targets if t.is_file() and t.suffix in (".zip", ".exe", ".yml", ".blockmap")]
    lines = [f"{sha256_file(t)} *{t.relative_to(out).as_posix()}" for t in keep]
    path = out / "SHA256SUMS.txt"
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return path


def _dir_size(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


def size_report(out: Path) -> str:
    rows = []
    for p in sorted(out.iterdir()):
        size = _dir_size(p) if p.is_dir() else p.stat().st_size
        rows.append(f"{size / 1024 / 1024:10.2f} MB  {p.name}{'/' if p.is_dir() else ''}")
    inst = out / "installer"
    if inst.is_dir():
        for p in sorted(inst.iterdir()):
            if p.is_file():
                rows.append(f"{p.stat().st_size / 1024 / 1024:10.2f} MB  installer/{p.name}")
    text = "\n".join(rows) + "\n"
    (out / "size-report.txt").write_text(text, encoding="utf-8")
    return text


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Stage the IRIS hub bundle into dist/.")
    ap.add_argument("--out", default=str(ROOT / "dist"))
    ap.add_argument("--checksums", action="store_true", help="only (re)write SHA256SUMS.txt + size report")
    ap.add_argument("--check-lock", action="store_true", help="only verify requirements.lock.txt is current")
    args = ap.parse_args(argv)
    out = Path(args.out)
    if args.check_lock:
        missing = check_lock()
        print("lock is current" if not missing else "stale lock; missing: " + ", ".join(missing))
        return 1 if missing else 0
    out.mkdir(parents=True, exist_ok=True)
    if not args.checksums:
        try:
            r = stage(out)
        except RuntimeError as exc:
            print(exc, file=sys.stderr)
            return 1
        print(f"staged hub {r['manifest']['version']} ({len(r['manifest']['files'])} files) -> {r['bundle']}")
    print(f"checksums: {write_checksums(out)}")
    print(size_report(out), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
