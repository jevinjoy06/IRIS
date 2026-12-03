"""OAuth device-flow client for IRIS Python clients (device agent, CLI, voice pipeline).

    mgr = OAuthClient("ws://hub:7865/ws", kind="agent")
    token = mgr.access_token()          # logs in on first use, then refreshes silently

First run prints ``Go to <url> and enter code XXXX-XXXX`` (and opens the browser if asked), polls
until the owner approves, and stores ONLY the refresh token: in the OS credential store via
``keyring`` when available, else a 0600 file under ~/.iris/. Refresh tokens rotate, so every
refresh is serialized behind one lock and the new token is persisted before it is used
(a lost rotation would look like token theft to the hub and revoke the grant).

Standard library only (keyring is optional).
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
CLIENT_IDS = {"client": "iris-client", "agent": "iris-agent", "voice": "iris-voice"}
KEYRING_SERVICE = "iris-hub"
REFRESH_MARGIN_SECONDS = 60


class OAuthFlowError(Exception):
    """Login failed in a way the user must act on (denied, expired, hub unreachable)."""


class HubKeyChanged(OAuthFlowError):
    """The hub answered with a different identity key than the one this device pinned when it paired."""


KEY_CHANGED_BANNER = (
    "!!! HUB KEY CHANGED !!!  The hub is presenting a different identity key (fingerprint {new}) than the one this "
    "device pinned when it paired (fingerprint {old}). This can be a legitimate key rotation on the hub "
    "(`python -m hub keys rotate`) OR someone impersonating your hub. Do not continue unless YOU rotated the key.")
REPIN_PHRASE = "RE-PIN"


class HubHostRefused(OAuthFlowError):
    """SA2-03: the hub answered 421 host_not_allowed: it does not recognise the address this device dials it by. Not a
    credential problem: ``revoked`` is never set, so the stored grant is kept and works again once the name is added."""

    code = "host_not_allowed"


def host_refused_message(url: str, body: dict) -> str:
    said = body.get("error_description") if isinstance(body, dict) else None
    if isinstance(said, str) and said:
        return said[:300]
    host = urllib.parse.urlsplit(url).netloc or url
    return (f"the hub doesn't recognise the address {host}; add it to IRIS_ALLOWED_HOSTS on the hub (comma separated, then "
            "restart it) or connect with the hub's IP address or Tailscale name instead")


class HubLacksOAuth(OAuthFlowError):
    """The hub answered 404/405 for /oauth/*: it is an older build without OAuth pairing."""


OLD_HUB_MESSAGE = ("this hub does not support OAuth pairing yet: update/restart the hub "
                   "(git checkout feat/iris-autonomy && npm run hub), then re-run")


class NeedsLogin(OAuthFlowError):
    """No usable credential and interactive login is not allowed here."""


def hub_http_base(hub_url: str) -> str:
    """ws://host:7865/ws -> http://host:7865 ; wss -> https."""
    u = urllib.parse.urlsplit(hub_url)
    scheme = "https" if u.scheme in ("wss", "https") else "http"
    return f"{scheme}://{u.netloc}"


class CredentialStore:
    """Holds the refresh token for one (hub, kind). keyring if importable and working, else a 0600 file."""

    def __init__(self, hub_url: str, kind: str, directory: Path | None = None, use_keyring: bool = True):
        self.key = f"{kind}@{urllib.parse.urlsplit(hub_url).netloc}"
        self.dir = Path(directory) if directory else Path.home() / ".iris"
        self.path = self.dir / ("oauth-" + self.key.replace(":", "_").replace("@", "-") + ".json")
        self._keyring = None
        if use_keyring:
            try:
                import keyring  # type: ignore
                self._keyring = keyring
            except Exception:  # noqa: BLE001 - not installed / no backend: use the file
                self._keyring = None

    def load(self) -> dict | None:
        # The file first: save() removes it once the keyring holds the value, so a file that is there is the newer
        # copy (the keyring refused or forgot a later write and may still hold the one before).
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        if self._keyring is not None:
            try:
                raw = self._keyring.get_password(KEYRING_SERVICE, self.key)
                if raw:
                    return json.loads(raw)
            except Exception:  # noqa: BLE001 - backend failure: nothing stored that can be read
                pass
        return None

    def save(self, data: dict) -> None:
        raw = json.dumps(data)
        if self._keyring is not None:
            try:
                self._keyring.set_password(KEYRING_SERVICE, self.key, raw)
                if self._keyring.get_password(KEYRING_SERVICE, self.key) == raw:   # a keyring that forgets
                    self.path.unlink(missing_ok=True)                              # must not cost the file
                    return
            except Exception:  # noqa: BLE001
                pass
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)   # never write through a pre-planted file or link
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            _restrict(tmp)   # Windows: owner-only ACL BEFORE the secret is written (0o600 means nothing there)
            f.write(raw)
        os.replace(tmp, self.path)

    def clear(self) -> None:
        if self._keyring is not None:
            try:
                self._keyring.delete_password(KEYRING_SERVICE, self.key)
            except Exception:  # noqa: BLE001
                pass
        self.path.unlink(missing_ok=True)


def acl_too_open(path: Path) -> bool:
    """Windows: True when the file's ACL names a group that is not the owner/SYSTEM/Administrators (Everyone, Users,
    Authenticated Users). Not checkable (icacls missing/failing) -> False, the caller already did its best."""
    if os.name != "nt":
        return False
    try:
        import subprocess
        out = subprocess.run(["icacls", str(path)], capture_output=True, text=True, timeout=10, check=False).stdout
    except Exception:  # noqa: BLE001
        return False
    bs = chr(92)
    return any(w in out.lower() for w in ("everyone:", bs + "users:", "authenticated users:", bs + "domain users:"))


def _restrict(path: Path) -> None:
    if os.name == "nt" and os.environ.get("USERNAME"):
        try:
            import subprocess
            subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{os.environ['USERNAME']}:F"],
                           capture_output=True, timeout=10, check=False)
        except (OSError, Exception):  # noqa: BLE001 - best effort
            pass


def _get(url: str, timeout: float = 10.0) -> tuple[int, dict]:
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - hub URL from the user's own config
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise OAuthFlowError(f"cannot reach the hub at {url}: {e}") from e


def url_host(url: str) -> tuple[str, str]:
    """(scheme, host) of ``url`` parsed by hand, identically in Python and JS (tests/data/hub_host_cases.json):
    userinfo is dropped (the host is what follows the LAST ``@``), brackets are removed from IPv6, the port and one
    trailing dot are removed and the host is lower-cased. Nothing here resolves or normalises numeric tricks."""
    scheme, sep, rest = (url or "").strip().partition("://")
    if not sep:
        return "", ""
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
    authority = authority.rsplit("@", 1)[-1]
    if authority.startswith("["):
        host = authority[1:authority.find("]")] if "]" in authority else authority[1:]
    else:
        host = authority.rsplit(":", 1)[0] if re.search(r":\d*$", authority) else authority
    host = host.lower()
    if host.endswith(".") and not host.endswith(".."):
        host = host[:-1]
    return scheme.lower(), host


_IPV4 = re.compile(r"^(0|[1-9]\d{0,2})\.(0|[1-9]\d{0,2})\.(0|[1-9]\d{0,2})\.(0|[1-9]\d{0,2})$")
_TSNET_LABELS = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")


def hub_host_is_private_path(host: str) -> bool:
    """Loopback (exactly ``localhost``, 127.0.0.0/8 dotted-quad, ::1), Tailscale (100.64.0.0/10 dotted-quad,
    fd7a:115c:a1e0::/48) or a ``<name>.ts.net`` host. A hostname is never loopback except ``localhost``; numeric
    shortcuts (``127.1``, ``2130706433``, ``0x7f.0.0.1``, octal) and non-ASCII names are refused."""
    h = host or ""
    if not h.isascii():
        return False
    if h == "localhost":
        return True
    m = _IPV4.match(h)
    if m:
        octets = [int(x) for x in m.groups()]
        if any(o > 255 for o in octets):
            return False
        return octets[0] == 127 or (octets[0] == 100 and 64 <= octets[1] <= 127)
    if ":" in h:
        return h in ("::1", "0:0:0:0:0:0:0:1") or h.startswith("fd7a:115c:a1e0:")
    labels = h.split(".")
    return len(labels) >= 3 and labels[-2:] == ["ts", "net"] and all(_TSNET_LABELS.match(x) for x in labels[:-2])


def check_hub_url(url: str, insecure: bool = False) -> None:
    """Refuse plaintext ws:// / http:// unless the host is loopback, Tailscale, *.ts.net, or ``insecure`` is set."""
    scheme, host = url_host(url)
    if scheme in ("wss", "https") or insecure:
        return
    if scheme not in ("ws", "http") or not hub_host_is_private_path(host):
        raise OAuthFlowError(
            f"refusing to pair over plaintext {scheme or '?'}:// to {host or '?'}: it is not this machine, a Tailscale "
            "address (100.64.0.0/10) or a *.ts.net name, so anyone on the path could read the credential. Use the hub's "
            "Tailscale address, or pass --insecure if you really are on a network you trust.")


# --- hub identity: Ed25519 signature over (nonce | dialed host | channel), key pinned by QR or confirmed fingerprint ---

_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _b64d(text: str) -> bytes:
    import base64
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _recover_x(y: int, sign: int) -> int | None:
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P:
        x = x * _I % _P
    if (x * x - xx) % _P:
        return None
    if x & 1 != sign:
        x = _P - x
    return x


def _edwards_add(p1, p2):
    (x1, y1), (x2, y2) = p1, p2
    t = _D * x1 * x2 * y1 * y2 % _P
    return ((x1 * y2 + x2 * y1) * pow(1 + t, _P - 2, _P) % _P, (y1 * y2 + x1 * x2) * pow(1 - t, _P - 2, _P) % _P)


def _scalar_mult(pt, e: int):
    out, addend = (0, 1), pt
    while e:
        if e & 1:
            out = _edwards_add(out, addend)
        addend = _edwards_add(addend, addend)
        e >>= 1
    return out


def _decode_point(raw: bytes):
    y = int.from_bytes(raw, "little")
    sign, y = y >> 255, y & ((1 << 255) - 1)
    if y >= _P:
        return None
    x = _recover_x(y, sign)
    return None if x is None else (x, y)


def _ed25519_verify_pure(pub: bytes, sig: bytes, msg: bytes) -> bool:
    """RFC 8032 Ed25519 verification, standard library only (the client keeps zero third-party requirements)."""
    if len(pub) != 32 or len(sig) != 64:
        return False
    a_pt, r_pt = _decode_point(pub), _decode_point(sig[:32])
    s_int = int.from_bytes(sig[32:], "little")
    if a_pt is None or r_pt is None or s_int >= _L:
        return False
    h = int.from_bytes(hashlib.sha512(sig[:32] + pub + msg).digest(), "little") % _L
    base_y = 4 * pow(5, _P - 2, _P) % _P
    base = (_recover_x(base_y, 0), base_y)
    return _scalar_mult(base, s_int) == _edwards_add(r_pt, _scalar_mult(a_pt, h))


def ed25519_verify(pub: bytes, sig: bytes, msg: bytes) -> bool:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey  # type: ignore
    except ImportError:
        return _ed25519_verify_pure(pub, sig, msg)
    try:
        Ed25519PublicKey.from_public_bytes(pub).verify(sig, msg)
        return True
    except Exception:  # noqa: BLE001
        return False


def verify_identity_body(body: object, nonce: str, host: str, chan: str) -> bool:
    """THE decision both clients share (tests/data/identity_decision_cases.json, mirrored by oauth_core.js
    ``verifyIdentityBody``). True ONLY when the answer carries a public key, a ``sig2`` that verifies over
    ``iris-hub-key-v2 | nonce | host | chan | sas=1`` AND an unsigned ``sas`` field equal to 1 that agrees with it.
    Everything else is a refusal, never a fallback: a missing / 0 / non-1 ``sas``, a v1-only ``sig``, a ``sig2`` signed
    over ``sas=0``, a wrong host / nonce / channel, a malformed key or signature. Nothing here looks at the four public
    words: a hub that cannot prove the six per-pairing words is refused outright (SA-AUTH-04)."""
    try:
        if not isinstance(body, dict):
            return False
        pub, sig2, sas = body.get("pubkey"), body.get("sig2"), body.get("sas")
        if not isinstance(pub, str) or not isinstance(sig2, str) or type(sas) is not int or sas != 1:   # "1", true, 0, None, missing: all refused
            return False
        raw = _b64d(pub)
        if len(raw) != 32:
            return False
        return ed25519_verify(raw, _b64d(sig2), b"|".join(
            [b"iris-hub-key-v2", nonce.encode(), host.encode(), chan.encode(), b"sas=1"]))
    except Exception:  # noqa: BLE001 - malformed input is simply "not verified"
        return False


def _takes_words(fn) -> bool:
    """True when a confirm callback accepts (fingerprint, words); older callbacks take only the fingerprint."""
    import inspect
    try:
        params = [p for p in inspect.signature(fn).parameters.values() if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)]
    except (TypeError, ValueError):
        return False
    return len(params) >= 2 or any(p.kind == p.VAR_POSITIONAL for p in params)


def _clean_label(value: object) -> str:
    """A hub-chosen name for display only (never trusted, never signed): printable ASCII-ish, short."""
    text = value if isinstance(value, str) else ""
    return "".join(c for c in text if c.isprintable() and c not in "<>\"'`&")[:40].strip()


def hub_fingerprint(pubkey_b64: str) -> str:
    """12 hex chars of SHA-256(hub public key) in groups of four: what the hub's Pair a device window shows."""
    h = hashlib.sha256(_b64d(pubkey_b64)).hexdigest()[:12].upper()
    return f"{h[:4]}-{h[4:8]}-{h[8:]}"


_WORDS_FILE = Path(__file__).resolve().parent / "electron" / "lib" / "safety_words.txt"


def pairing_words(pubkey_b64: str, code: str, count: int = 6) -> tuple[str, ...] | None:
    """Per-pairing safety words: same derivation as hub/safety_words.pairing_words (shared vectors in the tests)."""
    try:
        words = [w for w in _WORDS_FILE.read_text(encoding="ascii").splitlines() if w]
        raw = _b64d(pubkey_b64)
    except (OSError, ValueError):
        return None
    clean = re.sub(r"[\s-]", "", str(code or "")).upper()
    if len(words) != 2048 or len(raw) != 32 or not re.fullmatch(r"[A-Z]{8}", clean) or not 1 <= count <= 6:
        return None
    h = hashlib.sha256(b"iris-sas-v1\x00" + raw + b"\x00" + clean.encode("ascii")).digest()
    v = int.from_bytes(h[:9], "big") >> 6
    return tuple(words[(v >> (11 * (5 - i))) & 0x7FF] for i in range(count))


def hub_words(pubkey_b64: str) -> tuple[str, str, str, str] | None:
    """The four safety words for a hub key (same derivation as hub/safety_words.py and electron/lib/safety_words.js)."""
    try:
        words = [w for w in _WORDS_FILE.read_text(encoding="ascii").splitlines() if w]
        raw = _b64d(pubkey_b64)
    except (OSError, ValueError):
        return None
    if len(words) != 2048 or len(raw) != 32:
        return None
    h = hashlib.sha256(raw).digest()
    v = int.from_bytes(h[:6], "big") >> 4
    return tuple(words[(v >> (11 * (3 - i))) & 0x7FF] for i in range(4))  # type: ignore[return-value]


def _signed_host(url: str) -> str:
    """The host string the hub signs: the dialed host:port, lower-case, with a default :443/:80 dropped."""
    authority = re.split(r"[/?#]", url.partition("://")[2], maxsplit=1)[0].rsplit("@", 1)[-1].lower()
    for suffix in (":443", ":80"):
        if authority.endswith(suffix):
            return authority[: -len(suffix)]
    return authority


def _post(url: str, data: dict, timeout: float = 15.0) -> tuple[int, dict]:
    if url.endswith("/oauth/pair/redeem"):
        timeout = max(timeout, 45.0)   # the hub answers after a short wait following wrong codes (up to 30 s, never a refusal)
    if any(isinstance(v, (list, tuple)) for v in data.values()):   # a list (``also`` with two helpers) needs JSON
        body, ctype = json.dumps(data).encode(), "application/json"
    else:
        body, ctype = urllib.parse.urlencode(data).encode(), "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": ctype, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - hub URL from the user's own config
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            err_body = json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": "server_error"}
        if e.code == 421 and isinstance(err_body, dict) and err_body.get("code") == "host_not_allowed":
            raise HubHostRefused(host_refused_message(url, err_body)) from e
        return e.code, err_body
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise OAuthFlowError(f"cannot reach the hub at {url}: {e}") from e


class OAuthClient:
    def __init__(self, hub_url: str, kind: str = "client", device_name: str | None = None,
                 store: CredentialStore | None = None, interactive: bool = True, open_browser: bool = False,
                 prompt=print, post=_post, sleep=time.sleep, clock=time.time, scope: str | None = None,
                 insecure: bool = False, get=None):
        self.insecure = insecure   # allow plaintext ws:// to a public address (never the default)
        self._get = get or _get
        self.base = hub_http_base(hub_url)
        self.kind = kind
        self.client_id = CLIENT_IDS[kind]
        self.scope = scope
        self.device_name = (device_name or socket.gethostname())[:64]
        self.store = store or CredentialStore(hub_url, kind)
        self.interactive = interactive
        self.open_browser = open_browser
        self._prompt, self._post, self._sleep, self._clock = prompt, post, sleep, clock
        self._lock = threading.RLock()
        self._access: str | None = None
        self._expires = 0.0

    # --- public ---------------------------------------------------------------
    def has_credential(self) -> bool:
        return bool((self.store.load() or {}).get("refresh_token"))

    def _assert_transport(self) -> None:
        """SA-AUTH-05: the plaintext rule on EVERY credential send (refresh, login, revoke, pairing), not only at pairing time.
        A hub_url edited later (or a pairing done with --insecure) can never make a refresh token cross a public network in
        the clear unless ``insecure`` is set on THIS client (config ``allow_insecure_hub``)."""
        check_hub_url(self.base.replace("http", "ws", 1) + "/ws", self.insecure)

    def access_token(self) -> str:
        """A valid access token, refreshing (or, if allowed, logging in) as needed. Thread-safe."""
        with self._lock:
            self._assert_transport()
            saved = self.store.load() or {}
            self._check_pinned_key(saved.get("hub_key"))   # every connection: the hub must still be the pinned one
            if self._access and self._clock() < self._expires - REFRESH_MARGIN_SECONDS:
                return self._access
            if saved.get("refresh_token"):
                try:
                    return self._refresh(saved["refresh_token"])
                except OAuthFlowError as e:
                    if getattr(e, "revoked", False):
                        self.store.clear()          # revoked / reuse-detected / expired: start over
                        self._prompt("This device's access was revoked or has expired on the hub; it needs to be paired again.")
                    else:
                        raise                       # hub unreachable: keep the credential, retry later
            return self.login()

    def _check_pinned_key(self, pinned: str | None) -> None:
        """Verify, at runtime, that the hub still signs with the public key pinned at pairing (checked at most once a
        minute). Mismatch or a hub that no longer offers a signed identity: refuse, keep the credential, explain how to
        re-pair. Credentials saved before pinning existed (no hub_key) are not checked."""
        if not pinned:
            return
        now = self._clock()
        if now - getattr(self, "_pin_checked", -1e9) < 60:
            return
        try:
            ident = self._verified_identity("conn")
        except HubKeyChanged:
            raise
        except OAuthFlowError as e:
            msg = str(e)
            if "cannot verify which hub this is" in msg:
                detail = msg.split("cannot verify which hub this is, so no code was sent: ", 1)[-1]
                raise OAuthFlowError(f"cannot reach the hub to verify its identity (is it running, and is the address "
                                     f"right?): {detail}") from e  # transient: keep waiting
            raise HubKeyChanged(f"refusing to connect: the hub's identity could not be verified against the pinned key "
                                f"({msg}). If you rotated the hub key, re-pair: python clients/laptop/main.py --pair") from e
        if ident["pubkey"] != pinned:
            raise HubKeyChanged(
                KEY_CHANGED_BANNER.format(new=hub_fingerprint(ident["pubkey"]), old=hub_fingerprint(pinned))
                + " Refusing to connect. If you did rotate it, re-pair this device: python clients/laptop/main.py --pair "
                "(you will be asked to type RE-PIN). Otherwise do NOT pair; check the hub address and your network.")
        self._pin_checked = now

    def proof(self) -> tuple[str | None, str | None]:
        """(proof_key, key_id) for the hub identity challenge, from the saved credential (None, None if absent)."""
        saved = self.store.load() or {}
        return saved.get("proof_key"), saved.get("grant_id")

    def invalidate(self) -> None:
        """Forget the cached access token (e.g. the hub closed the socket with 4401)."""
        with self._lock:
            self._access, self._expires = None, 0.0

    def login(self) -> str:
        self._assert_transport()
        if not self.interactive:
            raise NeedsLogin("not signed in (or this device was revoked): pair it again with python clients/laptop/main.py --pair "
                             "(get a code in the hub's Settings > Devices & access > Pair a device)")
        with self._lock:
            return self._device_flow()

    def _verified_identity(self, chan: str = "pair") -> dict:
        """The hub's public key, proven by a fresh signature over (nonce | the host WE dialed | channel). Raises when the
        hub is unreachable or the signature does not verify: no pairing code is ever sent on an unverified hub."""
        nonce = os.urandom(16).hex()
        try:
            status, body = self._get(f"{self.base}/api/hub-identity?nonce={nonce}&chan={chan}")
        except OAuthFlowError as e:
            raise OAuthFlowError(f"cannot verify which hub this is, so no code was sent: {e}") from e
        if status == 429:
            raise OAuthFlowError("the hub is answering identity checks too quickly from this computer, so no code was sent: "
                                 "wait about 10 seconds and try the same code again")
        pub = body.get("pubkey")
        if status != 200 or not isinstance(pub, str) or not isinstance(body.get("sig2"), str) or type(body.get("sas")) is not int or body.get("sas") != 1:
            raise OAuthFlowError("this hub did not prove the six-word safety check (no sig2 over sas=1: it is out of date, "
                                 "or something is rewriting its answer), so no code was sent: update the hub and try again")
        host = _signed_host(self.base)
        # sig2 (v2) signs the safety-word scheme too, so the six-word scheme cannot be stripped by an on-path rewrite.
        # No fallback to the v1 `sig`, to a missing/0 `sas`, or to the four public words: that fallback IS the downgrade.
        if not verify_identity_body(body, nonce, host, chan):
            raise OAuthFlowError("the hub's identity signature (sig2) did not verify (wrong host, replayed, forged, or the "
                                 "safety-word scheme was tampered with); no code was sent")
        return {"pubkey": pub, "hub_id": body.get("hub_id"), "sas": True, "display_name": _clean_label(body.get("display_name"))}

    def _revoke_all(self, body: dict) -> bool:
        ok = True
        for tok in [body.get("refresh_token")] + [(v or {}).get("refresh_token") for v in (body.get("also") or {}).values()]:
            if tok:
                try:
                    st, _ = self._post(self.base + "/oauth/revoke", {"token": tok})
                    ok = ok and st == 200
                except OAuthFlowError:
                    ok = False
        return ok

    def pair(self, code: str, also_agent: bool = False, also_voice: bool = False, expect_hub_id: str | None = None, confirm=None,
             expect_key: str | None = None, previous_key: str | None = None, confirm_change=None, confirm_link=None) -> str:
        """Redeem a one-time code from the hub UI's "Pair a device" dialog. Same grant as the device flow
        (refresh token + proof key, saved by ``_take``); the owner token never reaches this machine.
        ``also_agent`` / ``also_voice`` ask for this machine's device-agent and voice grants in the same redemption (the
        code is one-time); each is saved under its own kind in its own owner-only credential file.

        Hub identity is checked BEFORE the code is sent: the hub must sign a fresh challenge for the host we dialed.
        ``expect_key`` (the QR's ``k=``) must equal the hub's public key; without it ``confirm(fingerprint) -> bool``
        must approve the visible fingerprint (trust on first use); with neither the call is refused. If the hub cannot
        be verified nothing is sent."""
        check_hub_url(self.base.replace("http", "ws", 1) + "/ws", self.insecure)
        if not expect_key and confirm is None and not previous_key:
            raise OAuthFlowError("refusing to pair without checking which hub this is: scan the QR (it pins the hub's "
                                 "key) or confirm the hub fingerprint")
        with self._lock:
            ident = self._verified_identity()
            if expect_key and ident["pubkey"] != expect_key:
                raise OAuthFlowError("this is not the hub the QR code came from (hub key mismatch); no code was sent")
            if confirm_link is not None:
                # SA-AUTH-10: a pasted link chose this hub; the owner must see WHICH one (name, address, key fingerprint) and agree
                if not confirm_link(_signed_host(self.base), ident.get("display_name") or "", hub_fingerprint(ident["pubkey"])):
                    raise OAuthFlowError("pairing cancelled: the hub named by the link was not confirmed; no code was sent")
            if previous_key and ident["pubkey"] != previous_key:
                # this device already pinned a DIFFERENT key for this hub: a rotation or an impostor. Even a matching QR
                # is not enough (the QR could be the impostor's): the owner must type the phrase to re-pin.
                old_fp, new_fp = hub_fingerprint(previous_key), hub_fingerprint(ident["pubkey"])
                self._prompt(KEY_CHANGED_BANNER.format(new=new_fp, old=old_fp))
                if confirm_change is None or not confirm_change(old_fp, new_fp):
                    raise HubKeyChanged("pairing cancelled: the hub key changed and the re-pin was not confirmed; "
                                        "no code was sent and the old pin was kept")
            if not expect_key and not previous_key:
                # a hub that offers per-pairing words (sas) is compared on those: they depend on THIS code, which a
                # keypair grinder cannot know; an older hub only has the four public words
                fp = hub_fingerprint(ident["pubkey"])
                words = pairing_words(ident["pubkey"], code)
                if not words or len(words) != 6:
                    # a code that cannot make six words cannot be compared; the four public words are never acceptable
                    raise OAuthFlowError("that does not look like a pairing code (8 letters, like BCDF-GHJK), so the six "
                                         "safety words could not be made; no code was sent")
                ok = confirm(fp, words) if _takes_words(confirm) else confirm(fp)
            else:
                ok = True
            if not ok:
                raise OAuthFlowError("pairing cancelled: the hub fingerprint was not confirmed; no code was sent")
            form = {"code": code, "device_name": self.device_name, "platform": sys.platform, "client_id": self.client_id}
            wanted = [k for k, on in (("agent", also_agent), ("voice", also_voice)) if on and k != self.kind]
            if len(wanted) == 1:
                form["also"] = CLIENT_IDS[wanted[0]]
            elif wanted:
                form["also"] = [CLIENT_IDS[k] for k in wanted]
            status, body = self._post(self.base + "/oauth/pair/redeem", form)
            if status in (404, 405):
                raise HubLacksOAuth(OLD_HUB_MESSAGE)
            if status == 200 and body.get("access_token"):
                got = body.get("hub_id") if isinstance(body.get("hub_id"), str) else None
                seen_id = ident.get("hub_id")
                if (expect_hub_id and got != expect_hub_id) or (seen_id and got != seen_id):
                    revoked = self._revoke_all(body)
                    where = self.base
                    raise OAuthFlowError(
                        "the hub that took the code is not the one that was verified (hub id mismatch); nothing was stored. "
                        + (f"The grant it created on {where} was revoked." if revoked else
                           f"WARNING: could not revoke the grant it created on {where}: open that hub's Settings > Devices "
                           "& access and revoke this device yourself."))
                self.hub_id, self.hub_key = got, ident["pubkey"]
                for kind in ("agent", "voice"):
                    extra = (body.get("also") or {}).get(CLIENT_IDS[kind])
                    if kind != self.kind and extra and extra.get("refresh_token"):
                        CredentialStore(self.base.replace("http", "ws", 1) + "/ws", kind, directory=self.store.dir,
                                        use_keyring=self.store._keyring is not None).save(
                            {"refresh_token": extra["refresh_token"], "grant_id": extra.get("grant_id"),
                             "hub": self.base, "proof_key": extra.get("proof_key"), "hub_id": got,
                             "hub_key": ident["pubkey"]})
                return self._take(body)
            err = body.get("error")
            if err == "invalid_grant":
                raise OAuthFlowError("that code was not accepted: it expired (5 minutes), was already used, or the "
                                     "Pair a device window on the hub was closed. Open it again for a new code.")
            if err == "slow_down" or status == 429:
                # the hub never locks out the right code: it only queues attempts from one address, so this means "still
                # checking an earlier try". The code is untouched and still valid.
                try:
                    wait = max(1, min(60, int(body.get("retry_after") or 5)))
                except (TypeError, ValueError):
                    wait = 5
                raise OAuthFlowError(f"the hub is still checking an earlier try from this address; wait {wait} seconds and "
                                     "try the same code again (it has not been used up)")
            raise OAuthFlowError(f"pairing failed: {err or status}")

    def logout(self) -> None:
        with self._lock:
            saved = self.store.load() or {}
            if saved.get("refresh_token"):
                try:
                    self._assert_transport()
                    self._post(self.base + "/oauth/revoke", {"token": saved["refresh_token"]})
                except OAuthFlowError:
                    pass
            self.store.clear()
            self.invalidate()

    async def aaccess_token(self) -> str:
        return await asyncio.to_thread(self.access_token)

    # --- internals ---------------------------------------------------------------
    def _take(self, tok: dict) -> str:
        self.store.save({"refresh_token": tok["refresh_token"], "grant_id": tok.get("grant_id"), "hub": self.base,
                         "proof_key": tok.get("proof_key"),
                         "hub_id": tok.get("hub_id") or getattr(self, "hub_id", None)
                         or (self.store.load() or {}).get("hub_id"),
                         "hub_key": getattr(self, "hub_key", None) or (self.store.load() or {}).get("hub_key")})
        self._access = tok["access_token"]
        self._expires = self._clock() + float(tok.get("expires_in", 900))
        return self._access

    def _refresh(self, refresh_token: str) -> str:
        self._assert_transport()
        status, body = self._post(self.base + "/oauth/token", {"grant_type": "refresh_token", "refresh_token": refresh_token})
        if status == 200 and body.get("access_token"):
            return self._take(body)           # persisted BEFORE returning: rotation must never be lost
        err = OAuthFlowError(f"refresh failed: {body.get('error', status)}")
        err.revoked = body.get("error") == "invalid_grant"  # type: ignore[attr-defined]
        raise err

    def _device_flow(self) -> str:
        self._assert_transport()
        data = {"client_id": self.client_id, "device_name": self.device_name}
        if self.scope:
            data["scope"] = self.scope
        for _attempt in range(3):             # a code that expires unapproved is simply re-issued
            status, auth = self._post(self.base + "/oauth/device_authorization", data)
            if status in (404, 405):
                raise HubLacksOAuth(OLD_HUB_MESSAGE)
            if status != 200:
                raise OAuthFlowError(f"hub refused the device request: {auth.get('error', status)}")
            self._prompt(f"Go to {auth['verification_uri']} and enter code {auth['user_code']}")
            if self.open_browser:
                try:
                    webbrowser.open(auth.get("verification_uri_complete") or auth["verification_uri"])
                except Exception:  # noqa: BLE001 - headless box: the printed instruction is enough
                    pass
            interval = float(auth.get("interval", 5))
            deadline = self._clock() + float(auth.get("expires_in", 600))
            while True:
                self._sleep(interval)
                status, body = self._post(self.base + "/oauth/token",
                                          {"grant_type": DEVICE_GRANT, "device_code": auth["device_code"],
                                           "client_id": self.client_id})
                if status == 200 and body.get("access_token"):
                    self._prompt("Approved.")
                    return self._take(body)
                error = body.get("error")
                if error == "authorization_pending":
                    if self._clock() > deadline + interval:
                        break
                    continue
                if error == "slow_down":
                    interval = float(body.get("interval", interval + 5))
                    continue
                if error == "expired_token":
                    break
                if error == "access_denied":
                    raise OAuthFlowError("the owner denied this device")
                raise OAuthFlowError(f"device login failed: {error or status}")
            self._prompt("That code expired; requesting a new one...")
        raise OAuthFlowError("the device code expired three times without approval")


# --- pairing by code (hub UI -> Settings -> Devices & access -> Pair a device) -----------------------------

_CODE_RE = re.compile(r"(?<![A-Za-z0-9.])[BCDFGHJKLMNPQRSTVWXZ]{4}[\s-]?[BCDFGHJKLMNPQRSTVWXZ]{4}(?![A-Za-z0-9.])", re.I)


def normalize_hub_url(text: str, insecure: bool = False) -> str:
    """'100.1.2.3', '100.1.2.3:7865', 'http://host:7865' or 'ws://host:7865/ws' -> 'ws://host:7865/ws'."""
    raw = (text or "").strip().strip("\"'")
    if not raw:
        raise OAuthFlowError("enter the hub address, e.g. 100.64.0.2 or ws://100.64.0.2:7865/ws")
    if "://" not in raw:
        raw = "ws://" + raw
    u = urllib.parse.urlsplit(raw)
    if not u.hostname:
        raise OAuthFlowError(f"cannot read a hub address from {text!r}")
    scheme = "wss" if u.scheme in ("wss", "https") else "ws"
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    port = u.port or (443 if scheme == "wss" else 7865)
    netloc = host if (scheme == "wss" and port == 443) else f"{host}:{port}"
    out = f"{scheme}://{netloc}/ws"
    check_hub_url(out, insecure)
    return out


def parse_pair_payload(text: str, insecure: bool = False) -> tuple[str | None, str | None, str | None, str | None]:
    """Like parse_pair_input but also returns what the QR pins: (hub_url, code, hub_id ``h=``, hub public key ``k=``)."""
    raw = (text or "").strip()
    hub_id = key = None
    if raw.lower().startswith("iris://"):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(raw).query)
        hub_id = (q.get("h") or [None])[0]
        if hub_id is not None and not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", hub_id):
            hub_id = None
        key = (q.get("k") or [None])[0]
        if key is not None and not re.fullmatch(r"[A-Za-z0-9_-]{43}", key):
            key = None
    url, code = parse_pair_input(raw, insecure)
    return url, code, hub_id, key


def parse_pair_input(text: str, insecure: bool = False) -> tuple[str | None, str | None]:
    """Understand what the owner typed or pasted: the QR payload ``iris://pair?hub=...&code=...``, a hub address
    and a code together, or just a code. Returns (hub_url or None, code or None)."""
    raw = (text or "").strip()
    if raw.lower().startswith("iris://"):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(raw).query)
        hub = (q.get("hub") or [None])[0]
        code = (q.get("code") or [None])[0]
        return (normalize_hub_url(hub, insecure) if hub else None), (code.upper() if code else None)
    m = _CODE_RE.search(raw)
    code = None
    rest = raw
    if m:
        code = re.sub(r"[\s-]", "", m.group(0)).upper()
        rest = (raw[:m.start()] + " " + raw[m.end():]).strip()
    return (normalize_hub_url(rest.split()[0], insecure) if rest else None), code


_ADOPT_FIELDS = ("refresh_token", "grant_id", "proof_key", "hub_id", "hub_key")
_ADOPT_MAX = 16384


def adopt_credential_from_stdin(hub_url: str, kind: str, stream=None, store: "CredentialStore | None" = None) -> "CredentialStore":
    """R4-03b: take the ONE credential line the app wrote to this helper's stdin (``--token-stdin``), store it the way
    the helper stores its own (keyring, else a 0600 file) and return the store. The token never appears in argv or the
    environment; it is not printed. Refuses empty, oversized or malformed input without storing anything."""
    stream = stream if stream is not None else sys.stdin
    raw = stream.readline(_ADOPT_MAX + 1)
    if not raw or len(raw) > _ADOPT_MAX:
        raise OAuthFlowError("no credential arrived on stdin")
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise OAuthFlowError("the credential on stdin was not valid") from e
    if not isinstance(data, dict) or not isinstance(data.get("refresh_token"), str) or not data["refresh_token"]:
        raise OAuthFlowError("the credential on stdin has no refresh token")
    keep = {k: data[k] for k in _ADOPT_FIELDS if isinstance(data.get(k), str) and len(data[k]) <= 4096}
    keep["hub"] = hub_url
    store = store or CredentialStore(hub_url, kind)
    store.save(keep)
    return store


def save_pair_config(path: Path, hub_url: str, hub_id: str | None = None, hub_key: str | None = None,
                     allow_insecure: bool = False) -> None:
    """Persist the hub address and OAuth mode in config.json (atomic); drops any static hub_token.
    ``allow_insecure`` records an explicit ``--insecure`` pairing as ``allow_insecure_hub`` so the later refreshes are
    visibly allowed to use plaintext; without it the transport rule is enforced on every credential send (SA-AUTH-05)."""
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data["hub_url"] = hub_url
    data["auth"] = "oauth"
    data["hub_token"] = ""
    if allow_insecure:
        data["allow_insecure_hub"] = True
    if hub_id:
        data["hub_id"] = hub_id   # the pin: later connections refuse a hub that answers with a different id
    if hub_key:
        data["hub_key"] = hub_key  # the hub's Ed25519 public key (its fingerprint is what you confirmed)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _same_hub(a: str, b: str) -> bool:
    try:
        return url_host(normalize_hub_url(a, True)) == url_host(normalize_hub_url(b, True)) and \
            urllib.parse.urlsplit(a if "://" in a else "ws://" + a).port == urllib.parse.urlsplit(b if "://" in b else "ws://" + b).port
    except OAuthFlowError:
        return False


def pair_interactive(config: dict, kind: str = "client", config_path: Path | None = None, ask=input,
                     prompt=print, store: CredentialStore | None = None, hub_url: str | None = None,
                     code: str | None = None, also_agent: bool = False, also_voice: bool = False, insecure: bool = False, **kw) -> OAuthClient:
    """The ``--pair`` flow: ask for the hub address + code (or take them from flags / a pasted QR payload),
    check the hub's identity (QR pin, or a fingerprint you confirm), redeem, save the credential, the hub address and
    the hub id pin. Plaintext ws:// to a public address is refused unless ``insecure``."""
    _ask = ask

    def ask(question: str) -> str:  # closed stdin / Ctrl-D is a normal way to cancel, not a traceback
        try:
            return _ask(question)
        except EOFError:
            raise OAuthFlowError("pairing cancelled: no input available (pass --hub and --code to run it non-interactively)") from None

    url, c, pin, kpin = hub_url, code, None, None
    from_link = False   # the hub address / key came out of a pasted link or QR text, not from the owner typing the host
    if c and not url:
        url, c, pin, kpin = parse_pair_payload(c, insecure)
        c = c or code
        from_link = bool(url)
    if not url:
        current = config.get("hub_url")
        suffix = f" [{current}]" if current else ""
        typed = ask(f"Hub address (shown in the hub's Pair a device window){suffix}: ").strip()
        got_url, got_code, got_pin, got_k = parse_pair_payload(typed, insecure) if typed else (None, None, None, None)
        from_link = bool(got_url and typed.lower().startswith("iris://"))
        url = got_url or (normalize_hub_url(current, insecure) if (not typed and current) else None)
        c = c or got_code
        pin = pin or got_pin
        kpin = kpin or got_k
        if not url:
            raise OAuthFlowError("no hub address given")
    else:
        url = normalize_hub_url(url, insecure)
    if not c:
        typed = ask("Pairing code (like ABCD-EFGH, or paste the whole QR text): ")
        _u, c, got_pin, got_k = parse_pair_payload(typed, insecure)
        pin = pin or got_pin
        kpin = kpin or got_k
    if not c:
        raise OAuthFlowError("that does not look like a pairing code (8 letters, like BCDF-GHJK)")
    if kpin and from_link and not hub_host_is_private_path(url_host(url)[1]):
        # SA-AUTH-10: a pasted link that names a hub on the open internet AND pins its key skips every human comparison;
        # whoever made the link chose the hub. Only a host the owner typed themselves (--hub / the prompt) may do that.
        raise OAuthFlowError("refusing a pairing link that points at a hub outside this machine, your Tailscale network or a "
                             "*.ts.net name: type the hub address yourself (--hub ADDRESS) and compare the six words instead")

    def confirm(fp: str, words=None) -> bool:
        shown = f"{len(words)} words {' · '.join(words)} (fingerprint {fp})" if words else f"fingerprint {fp}"
        answer = ask(f"This hub shows {shown}. Does the hub's Pair a device window show the same? [y/N] ")
        return answer.strip().lower() in ("y", "yes")

    def confirm_link(host: str, name: str, fp: str) -> bool:
        who = f'"{name}" ' if name else ""
        answer = ask(f"This link wants to pair this device with the hub {who}at {host} (key fingerprint {fp}). "
                     f"Only continue if that is YOUR hub. Pair with {host}? [y/N] ")
        return answer.strip().lower() in ("y", "yes")

    mgr = OAuthClient(url, kind, config.get("device_name"), store=store, prompt=prompt, interactive=False,
                      insecure=insecure or bool(config.get("allow_insecure_hub")), **kw)
    def confirm_change(old_fp: str, new_fp: str) -> bool:
        typed = ask(f"The pinned fingerprint was {old_fp}; the hub now shows {new_fp}. To accept the NEW key type "
                    f"{REPIN_PHRASE} exactly (anything else cancels): ")
        return typed.strip() == REPIN_PHRASE

    previous = config.get("hub_key") if (config.get("hub_url") and _same_hub(config.get("hub_url"), url)) else None
    mgr.pair(c, also_agent=also_agent, also_voice=also_voice, expect_hub_id=pin, expect_key=kpin, confirm=None if (kpin or previous) else confirm,
             previous_key=previous, confirm_change=confirm_change, confirm_link=confirm_link if (kpin and from_link) else None)
    hid, hkey = getattr(mgr, "hub_id", None), getattr(mgr, "hub_key", None)
    plaintext_public = insecure and not hub_host_is_private_path(url_host(url)[1]) and url_host(url)[0] == "ws"
    if config_path is not None:
        save_pair_config(config_path, url, hid, hkey, allow_insecure=plaintext_public)
    if plaintext_public:
        config["allow_insecure_hub"] = True
    config["hub_url"], config["auth"], config["hub_token"] = url, "oauth", ""
    if hid:
        config["hub_id"] = hid
    if hkey:
        config["hub_key"] = hkey
    prompt(f"Paired with {url}. This device will not ask again.")
    return mgr


def from_config(config: dict, kind: str, interactive: bool = True, **kw) -> OAuthClient | None:
    """An OAuthClient if this install is set up for OAuth (config ``auth: oauth`` or a saved credential), else None.
    A static ``hub_token`` always wins: the legacy path keeps working unchanged."""
    if config.get("hub_token"):
        return None
    kw.setdefault("insecure", bool(config.get("allow_insecure_hub")))   # explicit opt-in only; checked on every credential send
    mgr = OAuthClient(config.get("hub_url", "ws://localhost:7865/ws"), kind, config.get("device_name"),
                      interactive=interactive, open_browser=bool(config.get("oauth_open_browser", False)), **kw)
    return mgr if (config.get("auth") == "oauth" or mgr.has_credential()) else None
