"""R4-06a: encrypted identity bundle -- move IRIS to another PC, or keep an off-disk backup that is safe to copy
to a cloud folder.

``python -m hub move export --out FILE [--no-keys] [--keep-running] | import FILE | status``

A bundle is ONE file: ``IRISBND1`` + JSON header (kdf params, salt, nonce) + AES-256-GCM ciphertext (the header is the
AAD, so it cannot be edited). The key is scrypt(passphrase, N=2**17). The plaintext is a zip of an ALLOW-LISTED set of
files plus ``manifest.json`` with a SHA-256 for each. The passphrase is never stored; it is shown once on export.

What goes in (``kind="move"``): a SQLite backup-API copy of the database (grants, refresh families, facts), the hub
signing key + public key, the OAuth secret, ``hub_id``, ``network.json``, ``models.json``. NEVER: ``.env``,
``local_owner.key``, connector credential files, logs. ``include_keys=False`` ("backup" flavour) leaves the signing key,
OAuth secret and hub_id out, so a restored hub would be a NEW identity; the manifest records ``keys: false`` so the
importer says so.

Import is fail-closed: a wrong passphrase, a tampered or truncated file, a member outside the allow-list, an oversized
member, a hash mismatch, a database that fails integrity_check or has a NEWER schema than this hub (downgrade), or a
bundle from a newer hub version, all stop before ANY destination file is touched. Files are staged, then swapped in,
and every file replaced is kept as ``<name>.pre-import``. Export with ``mark_moved`` writes ``moved.json`` so the old
hub can refuse to serve the same identity from two machines (``is_moved``).
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import io
import json
import os
import secrets
import sqlite3
import sys
import tempfile
import time
import zipfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from hub import backup, paths, version

MAGIC = b"IRISBND1"
FORMAT = 1
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 17, 8, 1
MAX_HEADER = 4096
MAX_BUNDLE = 2 * 1024 ** 3          # ciphertext cap before decrypting (1 GiB DBs are already extreme)
MAX_MEMBER = 1536 * 1024 ** 2       # per member, declared AND actually read (zip-bomb guard)
MIN_PASSPHRASE = 12
MOVED = "moved.json"
MAX_KDF_MEM = 512 * 1024 ** 2       # scrypt memory (128*N*r) a header may demand; ours is 128 MiB
MAX_KDF_WORK = 2 ** 22              # N*r*p; ours is 2**20
MAX_TOTAL = 2 * 1024 ** 3           # all decompressed members together
# settings that RAISE what IRIS may do unattended: a bundle never carries them over (SEC-L2-03), the owner re-enables them
RESET_SETTINGS = ("allow_autonomous_exec", "autonomy_executor_enabled", "autonomy_dial", "mcp_enabled",
                  "live_ingest_enabled", "approval_exec_window_s", "proactive_speak")

# member name -> destination file name relative to the data dir ("@db" = the database path)
_SECRET_MEMBERS = {"hub_signing.key": "hub_signing.key", "hub_signing.pub": "hub_signing.pub",
                   "oauth_secret": "@db.oauth_secret", "hub_id": "hub_id"}
_PLAIN_MEMBERS = {"network.json": "network.json", "models.json": "models.json"}
ALLOWED = {"iris.db": "@db", **_SECRET_MEMBERS, **_PLAIN_MEMBERS}

_WORDS = ("amber anchor apple arrow aspen badge baker basil beach birch bison blaze bloom brave brook cabin camel candy "
          "cedar chair chalk charm cliff cloud clover coast comet coral crane creek crown daisy delta dune eagle ember "
          "fable falcon fern field flame flint forest fox frost garden gecko ginger glade grain grove harbor hazel heron "
          "honey island ivory jade jelly kettle koala lake lantern lemon lilac lotus maple marble meadow mint moss "
          "nectar noble oasis olive onyx orchid otter pearl pebble pine plum pond poppy quartz quill raven reef ridge "
          "river robin saddle sage sand shell silver sky spruce stone storm swan thistle tiger topaz tulip valley velvet "
          "violet willow wren yarrow zephyr").split()


class BundleError(Exception):
    """Any refusal. The message is safe to show the owner (never contains key material or the passphrase)."""


def new_passphrase(words: int = 8) -> str:
    """Eight words from a 112-word list is ~54 bits (six was ~41: too little for a file people copy to a cloud folder),
    on top of scrypt N=2**17. Owners may still pass their own passphrase via IRIS_BUNDLE_PASSPHRASE."""
    return "-".join(secrets.choice(_WORDS) for _ in range(words))


def _kdf(passphrase: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(passphrase.encode("utf-8"))


# ---------------------------------------------------------------------------------------------------------------- export
def _db_copy(src: Path) -> bytes:
    tmp = Path(tempfile.mkdtemp(prefix="iris-move-")) / "iris.db"
    try:
        s = sqlite3.connect(paths.sqlite_ro_uri(src), uri=True)
        d = sqlite3.connect(str(tmp))
        try:
            s.backup(d)
        finally:
            d.close()
            s.close()
        if not backup.verify(tmp):
            raise BundleError("the database failed its integrity check; restore a backup before exporting")
        return tmp.read_bytes()
    finally:
        tmp.unlink(missing_ok=True)
        try:
            tmp.parent.rmdir()
        except OSError:
            pass


def _user_version(db: Path) -> int:
    c = sqlite3.connect(paths.sqlite_ro_uri(db), uri=True)
    try:
        return int(c.execute("PRAGMA user_version").fetchone()[0])
    finally:
        c.close()


def _sources(data: Path, db: Path, include_keys: bool) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for member, dest in ALLOWED.items():
        if member in _SECRET_MEMBERS and not include_keys:
            continue
        p = db if dest == "@db" else (Path(str(db) + ".oauth_secret") if dest == "@db.oauth_secret" else data / dest)
        if p.is_file():
            found[member] = p
    return found


def export_bundle(out: Path, passphrase: str, data: Path | None = None, db: Path | None = None,
                  include_keys: bool = True, mark_moved: bool = False, running: bool | None = None,
                  scrypt_n: int = SCRYPT_N) -> dict:
    """Write the encrypted bundle to ``out`` (owner-only, atomic). Returns a summary (no secrets)."""
    data = data or paths.data_dir()
    db = db or paths.db_path()
    if len(passphrase) < MIN_PASSPHRASE:
        raise BundleError(f"the passphrase must be at least {MIN_PASSPHRASE} characters")
    if not db.is_file():
        raise BundleError("there is no database to export")
    if mark_moved and (backup._hub_running() if running is None else running):
        raise BundleError("stop the hub before a move export (it would keep serving this identity)")
    files = _sources(data, db, include_keys)
    members: dict[str, bytes] = {"iris.db": _db_copy(db)}
    for m, p in files.items():
        if m != "iris.db":
            members[m] = p.read_bytes()
    schema = _user_version(db)
    manifest = {"format": FORMAT, "created": time.time(), "hub_version": version.get_version(),
                "schema": schema, "keys": include_keys,
                "files": {k: hashlib.sha256(v).hexdigest() for k, v in members.items()}}
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, sort_keys=True))
        for k, v in members.items():
            z.writestr(k, v)
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    header = json.dumps({"v": FORMAT, "kdf": "scrypt", "n": scrypt_n, "r": SCRYPT_R, "p": SCRYPT_P,
                         "salt": salt.hex(), "nonce": nonce.hex()}, sort_keys=True).encode()
    ct = AESGCM(_kdf(passphrase, salt, scrypt_n, SCRYPT_R, SCRYPT_P)).encrypt(nonce, zbuf.getvalue(), MAGIC + header)
    blob = MAGIC + len(header).to_bytes(4, "big") + header + ct
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    old = os.umask(0o077)
    try:
        with open(tmp, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise BundleError(f"could not write the bundle ({exc.strerror or exc}); nothing was changed") from exc
    finally:
        os.umask(old)
    paths.restrict_to_owner(tmp)
    tmp.replace(out)
    if mark_moved:
        (data / MOVED).write_text(json.dumps({"moved": time.time(), "bundle": out.name}), encoding="utf-8")
    return {"out": str(out), "bytes": len(blob), "keys": include_keys, "schema": schema, "members": sorted(members)}


# ---------------------------------------------------------------------------------------------------------------- import
def _open(blob: bytes, passphrase: str) -> tuple[dict, dict[str, bytes]]:
    if len(blob) > MAX_BUNDLE or not blob.startswith(MAGIC) or len(blob) < len(MAGIC) + 4 + 16:
        raise BundleError("this is not an IRIS bundle")
    hl = int.from_bytes(blob[len(MAGIC):len(MAGIC) + 4], "big")
    if hl <= 0 or hl > MAX_HEADER or len(MAGIC) + 4 + hl >= len(blob):
        raise BundleError("this is not an IRIS bundle")
    raw = blob[len(MAGIC) + 4:len(MAGIC) + 4 + hl]
    try:
        h = json.loads(raw)
        n, r, p = int(h["n"]), int(h["r"]), int(h["p"])
        salt, nonce = bytes.fromhex(h["salt"]), bytes.fromhex(h["nonce"])
        if h.get("v") != FORMAT or h.get("kdf") != "scrypt" or len(salt) != 16 or len(nonce) != 12:
            raise ValueError("header")
        if not (2 ** 12 <= n <= 2 ** 20 and n & (n - 1) == 0 and 1 <= r <= 16 and 1 <= p <= 4
                and 128 * n * r <= MAX_KDF_MEM and n * r * p <= MAX_KDF_WORK):
            raise ValueError("kdf cost")   # a hostile header must not pick a cost that hangs or exhausts memory
    except (ValueError, KeyError, TypeError) as exc:
        raise BundleError("this is not a bundle this version of IRIS can read") from exc
    try:
        plain = AESGCM(_kdf(passphrase, salt, n, r, p)).decrypt(nonce, blob[len(MAGIC) + 4 + hl:], MAGIC + raw)
    except InvalidTag as exc:
        raise BundleError("wrong passphrase, or the file was damaged or altered") from exc
    members: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(plain)) as z:
            infos = z.infolist()
            if len(infos) > len(ALLOWED) + 1 or len({i.filename for i in infos}) != len(infos):
                raise BundleError("the bundle holds unexpected files")
            total = 0
            for info in infos:
                if info.filename != "manifest.json" and info.filename not in ALLOWED:
                    raise BundleError("the bundle holds unexpected files")   # also stops ../ and absolute names
                if info.file_size > MAX_MEMBER:
                    raise BundleError("the bundle holds an oversized file")
                with z.open(info) as f:
                    body = f.read(MAX_MEMBER + 1)
                if len(body) > MAX_MEMBER:
                    raise BundleError("the bundle holds an oversized file")
                total += len(body)
                if total > MAX_TOTAL:
                    raise BundleError("the bundle holds an oversized file")
                members[info.filename] = body
    except zipfile.BadZipFile as exc:
        raise BundleError("the bundle is damaged") from exc
    try:
        manifest = json.loads(members.pop("manifest.json"))
        want = manifest["files"]
    except (KeyError, ValueError, TypeError) as exc:
        raise BundleError("the bundle has no valid manifest") from exc
    if set(want) != set(members) or "iris.db" not in members:
        raise BundleError("the bundle contents do not match its manifest")
    for k, body in members.items():
        if hashlib.sha256(body).hexdigest() != want[k]:
            raise BundleError(f"the file {k} in the bundle does not match its checksum")
    return manifest, members


def inspect_bundle(path: Path, passphrase: str) -> dict:
    manifest, members = _open(Path(path).read_bytes(), passphrase)
    return {k: manifest.get(k) for k in ("format", "created", "hub_version", "schema", "keys")} | {
        "members": sorted(members)}


def import_bundle(path: Path, passphrase: str, data: Path | None = None, db: Path | None = None,
                  running: bool | None = None, current_schema: int | None = None, force: bool = False) -> dict:
    """Verify everything, stage, then swap in. Existing files are kept as ``<name>.pre-import``."""
    data = data or paths.data_dir()
    db = db or paths.db_path()
    if (backup._hub_running() if running is None else running) and not force:
        raise BundleError("stop the hub before importing (it is answering on its port)")
    manifest, members = _open(Path(path).read_bytes(), passphrase)
    if version.parse(str(manifest.get("hub_version", "0"))) > version.parse(version.get_version()):
        raise BundleError(f"this bundle comes from a newer IRIS ({manifest.get('hub_version')}); update this PC first")
    if current_schema is None:
        from hub import memory
        current_schema = memory.SCHEMA_VERSION
    if int(manifest.get("schema") or 0) > current_schema:
        raise BundleError("the bundle's database is newer than this IRIS understands; update this PC first")
    stage = Path(tempfile.mkdtemp(prefix=".iris-import-", dir=str(data if data.is_dir() else None)))
    try:
        staged: list[tuple[Path, Path]] = []
        for k, body in members.items():
            dest = ALLOWED[k]
            target = db if dest == "@db" else (Path(str(db) + ".oauth_secret") if dest == "@db.oauth_secret"
                                               else data / dest)
            sp = stage / k
            sp.write_bytes(body)
            if k in _SECRET_MEMBERS or k == "iris.db":
                paths.restrict_to_owner(sp)
            staged.append((sp, target))
        if not backup.verify(stage / "iris.db"):
            raise BundleError("the bundled database failed its integrity check; nothing was imported")
        if _user_version(stage / "iris.db") > current_schema:
            raise BundleError("the bundled database is newer than this IRIS understands")
        reset = _neutralize(stage / "iris.db")
        db.parent.mkdir(parents=True, exist_ok=True)
        _swap_in(staged, [Path(str(db) + sfx) for sfx in ("-wal", "-shm")])
        (data / MOVED).unlink(missing_ok=True)   # this PC is now the live home of the identity
    finally:
        for p in stage.glob("*"):
            p.unlink(missing_ok=True)
        try:
            stage.rmdir()
        except OSError:
            pass
    return {"imported": sorted(members), "keys": bool(manifest.get("keys")), "schema": manifest.get("schema"),
            "reset_settings": reset}


def _neutralize(db: Path) -> list[str]:
    """A bundle is data from wherever it came from. Settings that widen unattended authority are dropped (back to their
    safe defaults) so a bundle cannot switch autonomy on; the owner turns them on again deliberately."""
    c = sqlite3.connect(str(db))
    try:
        try:
            have = [r[0] for r in c.execute("SELECT key FROM settings").fetchall()]
        except sqlite3.Error:
            return []
        hit = [k for k in RESET_SETTINGS if k in have]
        for k in hit:
            c.execute("DELETE FROM settings WHERE key=?", (k,))
        c.commit()
        return hit
    finally:
        c.close()


def _swap_in(staged: list[tuple[Path, Path]], sidecars: list[Path]) -> None:
    """All-or-nothing: each live file (and the db's -wal/-shm) is moved to ``<name>.pre-import`` (an older one is kept as
    ``.pre-import.old``), the staged file takes its place, and if ANY step fails every move is undone so the hub is
    never half-restored."""
    done: list[tuple[Path, Path | None]] = []     # (target, its backup or None)
    try:
        for sp, target in [(None, s) for s in sidecars] + staged:
            keep: Path | None = None
            if target.is_file():
                keep = target.with_name(target.name + ".pre-import")
                if keep.exists():
                    os.replace(keep, keep.with_name(keep.name + ".old"))
                os.replace(target, keep)
            done.append((target, keep))
            if sp is not None:
                os.replace(sp, target)
    except BaseException:
        for target, keep in reversed(done):
            try:
                target.unlink(missing_ok=True) if keep is None else os.replace(keep, target)
            except OSError as exc:  # noqa: BLE001 - keep rolling back the rest; the .pre-import files remain
                print(f"[iris] move import rollback: could not restore {target.name}: {exc.strerror or exc}",
                      file=sys.stderr)
        raise


# ----------------------------------------------------------------------------------------------------------- moved marker
def is_moved(data: Path | None = None) -> bool:
    """True when this hub exported a move and has not been re-activated (``import`` or ``--force`` clears it)."""
    return ((data or paths.data_dir()) / MOVED).is_file()


def moved_message() -> str:
    return ("This IRIS hub moved to another PC, so it will not start here (two hubs with one identity would fight over "
            "your devices). Nothing was deleted. To use this PC as the hub again, run: python -m hub move reactivate")


def refuse_if_moved(data: Path | None = None) -> None:
    """Startup guard (``hub/__main__.py`` and the server lifespan): an exported hub is not an active hub."""
    if is_moved(data):
        raise BundleError(moved_message())


def reactivate(data: Path | None = None) -> bool:
    """Owner action (CLI only, hub stopped): clear ``moved.json`` without touching any other file."""
    p = (data or paths.data_dir()) / MOVED
    existed = p.is_file()
    p.unlink(missing_ok=True)
    return existed


# ------------------------------------------------------------------------------------------------------------------- CLI
def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m hub move", description="Move IRIS to another PC (encrypted bundle).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("--out", required=True)
    e.add_argument("--no-keys", action="store_true", help="leave the identity keys out (a restored hub is a NEW hub)")
    e.add_argument("--keep-running", action="store_true", help="do not mark this hub as moved")
    i = sub.add_parser("import")
    i.add_argument("file")
    i.add_argument("--yes", action="store_true", help="do not ask for confirmation (scripts)")
    sub.add_parser("status")
    sub.add_parser("reactivate")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "status":
            print("moved: this hub exported its identity to another PC" if is_moved() else "active")
            return 0
        if a.cmd == "reactivate":
            if backup._hub_running():
                raise BundleError("stop the hub first")
            print("this PC is the active hub again" if reactivate() else "this hub was not marked as moved")
            return 0
        if a.cmd == "export":
            pw = os.environ.pop("IRIS_BUNDLE_PASSPHRASE", "")
            gen = not pw
            pw = pw or new_passphrase()
            info = export_bundle(Path(a.out), pw, include_keys=not a.no_keys, mark_moved=not (a.keep_running or a.no_keys))
            print(f"bundle written: {info['out']} ({info['bytes']} bytes)")
            if gen:
                print(f"passphrase (shown once, write it down): {pw}")
            return 0
        pw = os.environ.pop("IRIS_BUNDLE_PASSPHRASE", "") or getpass.getpass("bundle passphrase: ")
        if not a.yes:
            seen = inspect_bundle(Path(a.file), pw)
            print(f"This bundle was made by IRIS {seen['hub_version']} and holds: {', '.join(seen['members'])}"
                  f"{'' if seen['keys'] else ' (no keys)'}.")
            print("Importing REPLACES this PC's IRIS identity, grants and memory with the bundle's (your current files "
                  "are kept as *.pre-import). Only continue if you made this bundle yourself.")
            if input("type 'import' to continue: ").strip() != "import":
                print("cancelled; nothing was changed")
                return 1
        info = import_bundle(Path(a.file), pw)
        print(f"imported {', '.join(info['imported'])}" + ("" if info["keys"] else " (no keys: this is a new identity)")
              + (f"; reset to safe defaults: {', '.join(info['reset_settings'])}" if info["reset_settings"] else ""))
        return 0
    except (BundleError, OSError, sqlite3.Error) as exc:
        print(f"move error: {exc}", file=sys.stderr)
        return 1
