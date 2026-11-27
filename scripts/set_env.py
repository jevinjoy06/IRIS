"""Safely set values in hub/.env without pasting secrets into chat or hand-editing the file.

Usage (run from the IRIS folder):
    python scripts/set_env.py TAVILY_API_KEY            # prompts with HIDDEN input (for secrets)
    python scripts/set_env.py HUB_HOST=100.64.0.5      # non-secret KEY=VALUE, no prompt
    python scripts/set_env.py --show                    # list keys; secret values are masked
    python scripts/set_env.py --export IRIS_TOKEN iris-token.txt
                                                       # write one value to a file (to send to another device)
    python scripts/set_env.py --unset HUB_HOST          # remove a key

Updates an existing KEY in place or appends it, keeps a one-generation backup (.env.bak), and never prints secrets.
Override the target file with the IRIS_ENV_FILE environment variable (used by tests).
"""
from __future__ import annotations

import argparse
import getpass
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
SECRET_HINTS = ("TOKEN", "KEY", "SECRET", "PASSWORD", "PASS")


def env_path() -> Path:
    return Path(os.environ.get("IRIS_ENV_FILE") or (ROOT / "hub" / ".env"))


def is_secret(key: str) -> bool:
    return any(h in key for h in SECRET_HINTS)


def mask(value: str) -> str:
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:3]}...{value[-2:]} ({len(value)} chars)"


def read_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def parse(lines: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for ln in lines:
        m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", ln)
        if m and not ln.lstrip().startswith("#"):
            out[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return out


def restrict(path: Path) -> None:
    """Best-effort owner-only permissions (these files hold secrets)."""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    if sys.platform == "win32":  # chmod barely affects Windows ACLs; drop inherited access instead
        user = os.environ.get("USERNAME")
        if user:
            try:
                subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
                               capture_output=True, timeout=10, check=False)
            except (OSError, subprocess.SubprocessError):
                pass


def _write_private(path: Path, text: str, exclusive: bool = False) -> None:
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)  # created owner-only from the start: no world-readable window
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    restrict(path)


def write_lines(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_name(path.name + ".bak")
        shutil.copy2(path, backup)
        restrict(backup)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    _write_private(tmp, "\n".join(lines) + "\n")
    os.replace(tmp, path)
    restrict(path)


def set_key(path: Path, key: str, value: str) -> str:
    if not KEY_RE.match(key):
        raise SystemExit("Invalid setting name (use UPPER_SNAKE_CASE, e.g. TAVILY_API_KEY); nothing was saved.")
    if "\n" in value or "\r" in value:
        raise SystemExit("Value must be a single line.")
    lines = read_lines(path)
    new = f"{key}={value}"
    for i, ln in enumerate(lines):
        if re.match(rf"^\s*{re.escape(key)}\s*=", ln):
            lines[i] = new
            write_lines(path, lines)
            return "updated"
    lines.append(new)
    write_lines(path, lines)
    return "added"


def unset_key(path: Path, key: str) -> bool:
    lines = read_lines(path)
    kept = [ln for ln in lines if not re.match(rf"^\s*{re.escape(key)}\s*=", ln)]
    if len(kept) == len(lines):
        return False
    write_lines(path, kept)
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("items", nargs="*", help="KEY (hidden prompt) or KEY=VALUE")
    ap.add_argument("--show", action="store_true", help="list keys (secrets masked)")
    ap.add_argument("--unset", metavar="KEY", help="remove a key")
    ap.add_argument("--export", nargs=2, metavar=("KEY", "FILE"), help="write one value to FILE")
    args = ap.parse_args(argv)
    path = env_path()

    if args.show:
        vals = parse(read_lines(path))
        print(f"{path}  ({len(vals)} keys)")
        for k, v in vals.items():
            print(f"  {k} = {mask(v) if is_secret(k) else v}")
        return 0
    if args.unset:
        print("removed" if unset_key(path, args.unset) else "not set", args.unset)
        return 0
    if args.export:
        key, dest = args.export
        vals = parse(read_lines(path))
        if key not in vals:
            raise SystemExit(f"{key} is not set in {path}")
        try:
            _write_private(Path(dest), vals[key] + "\n", exclusive=True)  # never clobber or follow a planted file
        except FileExistsError:
            raise SystemExit(f"{dest} already exists; choose a new file name (it holds a secret).")
        print(f"wrote {key} to {dest}. Send it to the other device, then DELETE the file.")
        return 0
    if not args.items:
        ap.print_help()
        return 1

    for item in args.items:
        if "=" in item:
            key, value = item.split("=", 1)
        else:
            key = item
            if not KEY_RE.match(key):
                # The argument is a NAME, not a value. If someone passed the secret itself, never echo it back.
                raise SystemExit("That is not a valid setting name (use UPPER_SNAKE_CASE, e.g. TAVILY_API_KEY). "
                                 "If you pasted a key as the argument, it was NOT saved or shown; run: "
                                 "python scripts/set_env.py TAVILY_API_KEY  and paste the key at the hidden prompt.")
            if not sys.stdin.isatty():
                raise SystemExit("A hidden prompt needs a terminal; use KEY=VALUE for non-secrets.")
            value = getpass.getpass(f"{key} (input hidden): ").strip()
            if not value:
                print(f"skipped {key} (empty)")
                continue
        what = set_key(path, key, value)
        shown = mask(value) if is_secret(key) else value
        print(f"{what} {key} = {shown}")
    print(f"saved to {path}. Restart the hub for changes to take effect.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
