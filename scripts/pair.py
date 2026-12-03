#!/usr/bin/env python
"""Pair another machine with this hub: one command here, one command there.

    python scripts/pair.py [machine-name]        # on the hub (desktop)
    py scripts/setup.py --client-only            # on the other machine (finds the pairing file)

Writes a short-lived pairing file {hub_url, token, hub_device_name, created_at, expires_at, token_fp, mac}
to a private temp directory, sends it with Tailscale file sharing (`tailscale file cp`) and deletes the local
copy. The token is never printed; a 6-digit pairing code is printed instead. The file carries an HMAC keyed
by that code, so the receiver only accepts files made by someone who saw the code on the hub's screen.
The receiver only reads the Tailscale inbox (never Downloads or the current folder, where anyone could plant a file),
and only accepts a hub that is one of the user's own Tailscale machines. The receiving side's setup.py also uses the helpers in this module.

Standard library only.
"""
from __future__ import annotations

import argparse
import atexit
import datetime as dt
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("IRIS_ROOT") or HERE.parent).resolve()
sys.path.insert(0, str(HERE))

PAIR_NAME = "iris-pair.json"
TTL_MINUTES = 30
MAX_SKEW_SECONDS = 60
MIN_TOKEN_CHARS = 32
_LOOPBACK = {"", "localhost", "127.0.0.1", "::1", "0.0.0.0"}


class PairError(Exception):
    """A problem with a pairing file or the pairing process, phrased for the user."""


# --- tailscale ------------------------------------------------------------------

def tailscale_exe() -> str | None:
    if os.environ.get("IRIS_NO_TAILSCALE"):  # tests / opt-out: never touch the real Tailscale inbox
        return None
    exe = shutil.which("tailscale")
    if not exe and os.name == "nt":
        cand = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
        exe = str(cand) if cand.is_file() else None
    return exe


def _run(cmd: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def tailscale_status() -> dict:
    exe = tailscale_exe()
    if not exe:
        raise PairError("Tailscale is not installed (or not on PATH). Install it from tailscale.com and sign in on both machines.")
    try:
        p = _run([exe, "status", "--json"], 15)
        data = json.loads(p.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        raise PairError(f"could not read `tailscale status`: {e}") from e
    if p.returncode != 0 or not isinstance(data, dict) or not data.get("Self"):
        raise PairError("Tailscale is not connected. Sign in via the Tailscale tray icon on both machines, then retry.")
    return data


def peer_name(peer: dict) -> str:
    return str(peer.get("HostName") or str(peer.get("DNSName") or "").split(".")[0])


def own_peers(status: dict) -> list[dict]:
    """Peers signed in as the same Tailscale user as this machine (the only machines we trust)."""
    me = (status.get("Self") or {}).get("UserID")
    return [p for p in (status.get("Peer") or {}).values()
            if isinstance(p, dict) and me is not None and p.get("UserID") == me]


def pick_peer(status: dict, wanted: str | None, ask=input, interactive: bool | None = None) -> dict:
    peers = own_peers(status)
    if wanted:
        w = wanted.lower()
        match = [p for p in peers if w in (peer_name(p).lower(), str(p.get("DNSName", "")).lower().rstrip("."),
                                           str(p.get("DNSName", "")).lower().split(".")[0])
                 or w in [ip.lower() for ip in p.get("TailscaleIPs", [])]]
        if not match:
            names = ", ".join(sorted(peer_name(p) for p in peers)) or "none"
            raise PairError(f"no Tailscale machine named {wanted!r}. Machines on your tailnet: {names}")
        return match[0]
    online = [p for p in peers if p.get("Online")] or peers
    if not online:
        raise PairError("no other machines on your tailnet. Sign in to Tailscale on the other machine first.")
    if len(online) == 1:
        return online[0]
    interactive = sys.stdin.isatty() if interactive is None else interactive
    names = [peer_name(p) for p in online]
    if not interactive:
        raise PairError("several machines are online (" + ", ".join(names) + "); pass one: python scripts/pair.py <machine-name>")
    for i, n in enumerate(names, 1):
        print(f"  {i}. {n}")
    ans = ask("Which machine should be paired? [number] ").strip()
    if not ans.isdigit() or not 1 <= int(ans) <= len(online):
        raise PairError("no machine chosen")
    return online[int(ans) - 1]


# --- pairing file ---------------------------------------------------------------

def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.replace(microsecond=0).isoformat()


def hub_env(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        text = (root / "hub" / ".env").read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
        if m and not line.lstrip().startswith("#"):
            out[m.group(1)] = re.sub(r"^(['\"])(.*)\1$", r"\2", m.group(2))
    return out


def build_payload(root: Path, status: dict, now: dt.datetime | None = None, code: str = "") -> tuple[dict, str | None]:
    """(payload, warning). The warning says when the hub is not yet listening beyond this machine."""
    env = hub_env(root)
    token = (os.environ.get("IRIS_TOKEN") or env.get("IRIS_TOKEN") or "").strip()
    if len(token) < MIN_TOKEN_CHARS:
        raise PairError("hub/.env has no valid IRIS_TOKEN yet. Run: python scripts/setup.py")
    self_ips = [ip for ip in (status.get("Self") or {}).get("TailscaleIPs", []) if ":" not in ip]
    host = (os.environ.get("HUB_HOST") or env.get("HUB_HOST") or "").strip()
    warning = None
    if host in _LOOPBACK:
        if not self_ips:
            raise PairError("could not find this machine's Tailscale IP.")
        if host:
            warning = (f"HUB_HOST is {host}, so the hub only listens on this machine. Set it to {self_ips[0]} "
                       f"(python scripts/set_env.py HUB_HOST={self_ips[0]}) and restart the hub, or the other machine cannot connect.")
        else:
            warning = (f"HUB_HOST is not set, so the hub only listens on this machine. Set it to {self_ips[0]} "
                       f"(python scripts/set_env.py HUB_HOST={self_ips[0]}) and restart the hub.")
        host = self_ips[0]
    port = (os.environ.get("HUB_PORT") or env.get("HUB_PORT") or "7865").strip() or "7865"
    now = now or _now()
    name = str((status.get("Self") or {}).get("HostName") or socket.gethostname())
    shown = f"[{host}]" if ":" in host else host
    payload = {
        "version": 2,
        "hub_url": f"ws://{shown}:{port}/ws",
        "token": token,
        "hub_device_name": name,
        "created_at": _iso(now),
        "expires_at": _iso(now + dt.timedelta(minutes=TTL_MINUTES)),
    }
    payload["token_fp"] = token_fingerprint(token)
    payload["mac"] = make_mac(payload, code)
    return payload, warning


def endpoint_config(hub_url: str, hub_id: str | None = None, lan_ip: str | None = None,
                    lan_subnet: str | None = None) -> dict:
    """Client config keys for the endpoint ladder (R3-09a). The LAN rung exists only if the owner names a subnet."""
    urls = [hub_url]
    use_lan = bool(lan_ip and lan_subnet)
    if use_lan:
        port = hub_url.rsplit(":", 1)[-1].split("/")[0]
        urls.insert(0, f"ws://{lan_ip}:{port}/ws")
    return {"hub_urls": urls, "hub_id": hub_id, "allow_lan": use_lan, "lan_subnets": [lan_subnet] if use_lan else []}


def new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def make_mac(data: dict, code: str) -> str:
    """HMAC-SHA256 keyed by the pairing code over everything that decides where the token goes."""
    msg = "\n".join(str(data.get(k, "")) for k in ("hub_url", "token_fp", "hub_device_name", "created_at", "expires_at"))
    return hmac.new(str(code).strip().encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()


def _parse_time(text: str) -> dt.datetime:
    t = dt.datetime.fromisoformat(str(text))
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def load_pair_file(path: Path, now: dt.datetime | None = None) -> dict:
    """Parse and validate a pairing file; raise PairError (never echoing the token)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise PairError(f"{path} is not a readable pairing file") from e
    if not isinstance(data, dict) or not str(data.get("hub_url", "")).lower().startswith(("ws://", "wss://")):
        raise PairError(f"{path} is not a valid pairing file (no hub_url)")
    if len(str(data.get("token", "")).strip()) < MIN_TOKEN_CHARS:
        raise PairError(f"{path} is not a valid pairing file (token missing or too short)")
    try:
        created = _parse_time(data["created_at"])
        expires = _parse_time(data["expires_at"])
    except (KeyError, ValueError) as e:
        raise PairError(f"{path} has no valid created_at/expires_at") from e
    current = now or _now()
    if created > current + dt.timedelta(seconds=MAX_SKEW_SECONDS):
        raise PairError(f"the pairing file from {data.get('hub_device_name') or 'the hub'} is dated in the future; "
                        "check both machines' clocks, or run `python scripts/pair.py` again.")
    if expires - created > dt.timedelta(minutes=TTL_MINUTES) or expires <= created:
        raise PairError(f"the pairing file from {data.get('hub_device_name') or 'the hub'} has an invalid lifetime "
                        f"(must be at most {TTL_MINUTES} minutes); refusing it.")
    if current > expires:
        raise PairError(f"the pairing file from {data.get('hub_device_name') or 'the hub'} expired "
                        f"(it is only valid {TTL_MINUTES} minutes). Run `python scripts/pair.py` on the hub again.")
    data["_created"] = created
    return data


_TS_V4 = ipaddress.ip_network("100.64.0.0/10")
_TS_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")


def _host_of(hub_url: str) -> str:
    from urllib.parse import urlparse
    try:
        return (urlparse(hub_url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def host_is_tailscale(host: str, status: dict) -> bool:
    """A Tailscale address (100.64/10) or a MagicDNS name / hostname of a machine in `tailscale status`."""
    try:
        ip = ipaddress.ip_address(host)
        return ip in _TS_V4 or ip in _TS_V6
    except ValueError:
        pass
    names = set()
    for m in [status.get("Self") or {}] + list((status.get("Peer") or {}).values()):
        if isinstance(m, dict):
            names.add(str(m.get("DNSName", "")).lower().rstrip("."))
    return bool(host) and host in names


def sender_peer(data: dict, status: dict) -> dict:
    """The user's own machine that claims to have sent this file (by hub_device_name), else PairError."""
    claimed = str(data.get("hub_device_name") or "").strip().lower()
    me = status.get("Self") or {}
    cands = own_peers(status) + ([me] if me else [])
    for p in cands:
        if claimed and peer_name(p).lower() == claimed:
            return p
    raise PairError(f"the pairing file claims to come from {data.get('hub_device_name') or 'an unnamed machine'}, "
                    "which is not one of your own Tailscale machines. Ignoring it.")


def verify_pairing(data: dict, status: dict, code: str) -> bool:
    """Full trust check. Raises PairError on any problem; returns True when hub_url points at the sender itself."""
    if not hmac.compare_digest(make_mac(data, code), str(data.get("mac", ""))) or \
            data.get("token_fp") != token_fingerprint(str(data.get("token", "")).strip()):
        raise PairError("the pairing code does not match this file (or the file was altered). "
                        "Check the 6-digit code printed by `python scripts/pair.py` on the hub.")
    host = _host_of(str(data.get("hub_url", "")))
    if not host_is_tailscale(host, status):
        raise PairError(f"the hub address {data.get('hub_url')} is not a Tailscale address (100.64.0.0/10) or a "
                        "machine in `tailscale status`. Refusing to send your token there.")
    sender = sender_peer(data, status)
    owned = {ip.lower() for ip in sender.get("TailscaleIPs", [])} | {str(sender.get("DNSName", "")).lower().rstrip(".")}
    return host in owned


def secure_delete(path: Path) -> None:
    """Best effort: overwrite then unlink."""
    try:
        size = path.stat().st_size
        with open(path, "r+b") as f:
            f.write(b"\0" * size)
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        pass
    try:
        path.unlink()
    except OSError:
        pass


def downloads_dir() -> Path:
    return Path(os.environ.get("IRIS_DOWNLOADS") or (Path.home() / "Downloads"))


def find_pair_files(now: dt.datetime | None = None) -> tuple[list[tuple[Path, dict]], list[str]]:
    """Valid, unexpired pairing files from the Tailscale inbox ONLY (newest first) plus notes about bad ones.

    The current folder and Downloads are deliberately not searched: any local process or web page can drop a
    file there. Files that arrive through Tailscale come from the user's own devices. Use --token-file PATH to
    point at a file explicitly.
    """
    exe = tailscale_exe()
    if not exe:
        return [], ["Tailscale is not available here, so the inbox cannot be read. Use --token-file PATH instead."]
    tmp_dir = Path(tempfile.mkdtemp(prefix="iris-inbox-"))
    # `file get` takes the files out of the inbox, so no later run reads this folder again, and they hold the hub token:
    # they must not outlive this process, however it ends (refused code, declined, failed setup step, Ctrl+C).
    atexit.register(_discard_inbox, tmp_dir)
    try:
        _run([exe, "file", "get", "--conflict=overwrite", str(tmp_dir)], 20)
    except (OSError, subprocess.SubprocessError):
        pass
    found: list[tuple[Path, dict]] = []
    notes: list[str] = []
    for f in sorted(tmp_dir.iterdir()):
        if not re.fullmatch(r"iris-pair(?:[ (_-]*\d+\)?)?\.json", f.name):  # `file get` empties the inbox: give others back
            try:
                shutil.move(str(f), str(downloads_dir() / f.name))
            except OSError:
                pass
            continue
        try:
            found.append((f, load_pair_file(f, now)))
        except PairError as e:
            notes.append(str(e))
    if not found:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    found.sort(key=lambda it: it[1]["_created"], reverse=True)
    return found, notes


def _discard_inbox(tmp_dir: Path) -> None:
    """Remove one inbox folder made by find_pair_files (pairing files are overwritten first). Safe to repeat."""
    for f in tmp_dir.glob("*"):
        if f.is_file():
            secure_delete(f)
    shutil.rmtree(tmp_dir, ignore_errors=True)


def cleanup_inbox_copies(found: list[tuple[Path, dict]]) -> None:
    for f, _ in found:
        secure_delete(f)
    for f, _ in found:
        if f.parent.name.startswith("iris-inbox-"):
            shutil.rmtree(f.parent, ignore_errors=True)


# --- send ---------------------------------------------------------------------------

def send(path: Path, machine: str) -> None:
    exe = tailscale_exe()
    if not exe:
        raise PairError("Tailscale is not installed.")
    try:
        p = _run([exe, "file", "cp", str(path), f"{machine}:"], 60)
    except (OSError, subprocess.SubprocessError) as e:
        raise PairError(f"could not run tailscale file cp: {e}") from e
    if p.returncode != 0:
        detail = ((p.stderr or p.stdout) or "").strip().splitlines()[-1:] or ["unknown error"]
        raise PairError(f"tailscale file cp failed: {detail[0]}")


def oauth_hint(payload: dict, machine: str = "the other machine") -> str:
    """Instructions for the OAuth device-code pairing. Contains no secret: only the hub address."""
    http = payload["hub_url"].replace("wss://", "https://").replace("ws://", "http://").removesuffix("/ws")
    lines = [
        f"On {machine}, in the IRIS folder, run:",
        f"       py scripts/setup.py --client-only --oauth --hub-url {payload['hub_url']}   (python on macOS/Linux)",
        "  It prints:  Go to <url> and enter code XXXX-XXXX",
        "  Approve it here: Command Center -> Settings -> Devices & access (a card appears), or open",
        f"  {http}/oauth/device and sign in as the owner.",
        "  No token is copied; revoke the device any time from the same screen.",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Pair another machine with this hub: send a one-time pairing file over "
                                             "Tailscale, or (--oauth) print the OAuth device-code instructions.")
    ap.add_argument("machine", nargs="?", help="Tailscale machine name (default: the other online machine)")
    ap.add_argument("--oauth", action="store_true",
                    help="use the OAuth device-code flow: print the hub address and approval steps; send no token")
    args = ap.parse_args(argv)
    if args.oauth:
        try:
            payload, warning = build_payload(ROOT, tailscale_status())
        except PairError as e:
            print(f"[xx] {e}", file=sys.stderr)
            return 1
        if warning:
            print(f"[!!] {warning}")
        print(oauth_hint(payload, args.machine or "the other machine"))
        return 0
    try:
        status = tailscale_status()
        peer = pick_peer(status, args.machine)
        code = new_code()
        payload, warning = build_payload(ROOT, status, code=code)
        name = peer_name(peer)
        tmp = Path(tempfile.mkdtemp(prefix="iris-pair-"))
        path = tmp / PAIR_NAME
        try:
            import set_env  # noqa: PLC0415 - sibling script, reuses its owner-only permission helper
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            set_env.restrict(path)
            send(path, name)
        finally:
            secure_delete(path)
            shutil.rmtree(tmp, ignore_errors=True)
    except PairError as e:
        print(f"[xx] {e}", file=sys.stderr)
        return 1
    print(f"[ok] Sent a pairing file to {name} (valid {TTL_MINUTES} minutes; the local copy was deleted).")
    if warning:
        print(f"[!!] {warning}")
    print(f"Pairing code: {code}   (type it on {name} when asked; it is not the token)")
    print(f"Now on {name}, in the IRIS folder, run:")
    print("       py scripts/setup.py --client-only        (use python instead of py on macOS/Linux)")
    print("     then:  npm run laptop")
    return 0


if __name__ == "__main__":
    sys.exit(main())
