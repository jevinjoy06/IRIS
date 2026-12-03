"""R4-03c: the voice pipeline signs in with its OWN grant (client id ``iris-voice``), not the shared hub token.

The app's pairing redeems one code into three grants (app, device agent, voice). Voice's grant lives in its own
per-user credential file (``~/.iris/oauth-voice-<hub>.json``, owner-only: 0600 on POSIX, an owner-only ACL on
Windows; the OS keyring when one works). It is written by the app's pairing (via ``--token-stdin`` or the CLI pairing
flow) and read here. The token is never taken from argv or the environment and never printed.

Order of preference, with a plain message for each outcome (``describe`` never contains a secret). Once voice has had
its own credential on a PC, losing it does not fall back to 2 (or to the app sign-in) unless
``voice_no_legacy_token`` is set to false:
  1. the voice credential           -> short-lived access tokens, refreshed by the grant; the legacy ``hub_token`` in
                                       voice/config.json is IGNORED (revoking the device then really cuts voice off)
  2. the legacy shared ``hub_token`` -> still works (hybrid hubs), with a message telling you how to move off it
  3. nothing                         -> only works on a hub in dev mode (loopback); otherwise the hub says 401
"""
from __future__ import annotations

import importlib.util
import os
import stat
import sys
from pathlib import Path

_OAUTH_CLIENT = Path(__file__).resolve().parent.parent / "clients" / "laptop" / "oauth_client.py"
_mod = None


def _oauth_client():
    """The laptop client's oauth_client module (loaded by path: ``voice`` is also used on machines with no client)."""
    global _mod
    if _mod is None:
        if "oauth_client" in sys.modules:
            _mod = sys.modules["oauth_client"]
        else:
            spec = importlib.util.spec_from_file_location("iris_voice_oauth_client", _OAUTH_CLIENT)
            _mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(_mod)
    return _mod


def file_too_open(path: Path, check: bool | None = None) -> bool:
    """True when a credential file on a POSIX machine is readable or writable by group/other. Windows keeps its
    protection in an ACL (set when the file is written), which this cannot read, so it never reports there."""
    try:
        if path.is_symlink():   # a link planted where the credential should be: never follow it
            return True
    except OSError:
        return True
    if check is None:
        if os.name == "nt":     # no POSIX bits there: read the ACL instead
            return _oauth_client().acl_too_open(path)
        check = True
    if not check:
        return False
    try:
        return bool(path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO))
    except OSError:
        return False


class VoiceAuth:
    """What the pipeline needs: ``provider`` (async, fresh token), ``sync`` (blocking), a ``static`` fallback token
    and a one-line ``describe`` for the log."""

    def __init__(self, provider=None, sync=None, static: str = "", describe: str = "", mode: str = "none"):
        self.provider, self.sync, self.static, self.describe, self.mode = provider, sync, static, describe, mode

    def announce(self) -> None:
        """Print the one auth line. Anything but voice's own credential is a WARNING on stderr (never silent): voice is
        then using a wider credential than it should (the app's sign-in or the shared hub token)."""
        if self.mode == "oauth":
            print(f"[auth] {self.describe}")
        else:
            print(f"[auth] WARNING: {self.describe}", file=sys.stderr, flush=True)

    def apply(self, cfg: dict) -> dict:
        cfg["hub_token_provider"] = self.provider
        cfg["hub_token_sync"] = self.sync
        cfg["hub_token"] = self.static
        return cfg


def resolve(cfg: dict, store=None, client=None, client_store=None) -> VoiceAuth:
    """Choose the voice credential. ``store`` / ``client`` / ``client_store`` are test seams."""
    legacy = str(cfg.get("hub_token") or "")
    chosen = cfg.get("voice_no_legacy_token")
    strict = chosen is True                             # opt-out of every wider credential (config.json)
    why_strict = "voice_no_legacy_token is set"
    hub_url = cfg.get("hub_url") or "ws://localhost:7865/ws"
    oc = None
    try:
        oc = _oauth_client()
        store = store or oc.CredentialStore(hub_url, "voice")
    except Exception as exc:  # noqa: BLE001 - voice must still start on the legacy path
        return _fallback(legacy, f"voice could not read its own credential ({type(exc).__name__})", strict, why_strict)
    path = getattr(store, "path", None)
    marker = path.with_suffix(".own") if path is not None else None
    if chosen is None and marker is not None and marker.exists():
        # once voice has had its own credential, losing it (revoked, cleared, unreadable) must not widen it again
        strict = True
        why_strict = ("voice has had its own credential on this PC, so voice_no_legacy_token now defaults to true "
                      "(set it to false in voice/config.json to allow the fallback)")
    uses_file = getattr(store, "_keyring", None) is None
    try:
        if uses_file and path is not None and path.exists() and file_too_open(path):
            return _fallback(legacy, f"voice's credential file {path.name} can be read by other users on this PC, so it "
                                     "was not used; fix its permissions (chmod 600) or pair this device again",
                             strict, why_strict)
        saved = store.load()
    except Exception as exc:  # noqa: BLE001
        return _fallback(legacy, f"voice could not read its own credential ({type(exc).__name__})", strict, why_strict)
    if not (saved or {}).get("refresh_token"):
        # a PC paired before voice had its own grant: its app grant (scope client) keeps voice working until re-paired
        try:
            cstore = client_store or oc.CredentialStore(hub_url, "client")
            if strict:
                raise LookupError("fallback to the app sign-in is switched off")
            if (cstore.load() or {}).get("refresh_token"):
                cc = oc.OAuthClient(hub_url, "client", cfg.get("device_name"), store=cstore, interactive=False, insecure=bool(cfg.get("allow_insecure_hub")))
                return VoiceAuth(provider=cc.aaccess_token, sync=cc.access_token, mode="client_grant",
                                 describe="voice has no credential of its own yet: using this PC's app sign-in. "
                                          "Pair this device again from the IRIS app so voice gets its own.")
        except Exception:  # noqa: BLE001 - fall through to the legacy path
            pass
        return _fallback(legacy, "voice has no credential of its own yet", strict, why_strict)
    _remember_own_credential(marker)
    client = client or oc.OAuthClient(hub_url, "voice", cfg.get("device_name"), store=store, interactive=False, insecure=bool(cfg.get("allow_insecure_hub")))
    return VoiceAuth(provider=client.aaccess_token, sync=client.access_token, static="",
                     describe="voice is signed in with its own device credential", mode="oauth")


def _remember_own_credential(marker: Path | None) -> None:
    """An empty file beside the credential: this PC's voice has had its own. It holds no secret."""
    if marker is None:
        return
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(str(marker), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        pass
    except OSError as exc:
        print(f"[auth] could not record that voice has its own credential ({type(exc).__name__}); set "
              "voice_no_legacy_token to true in voice/config.json to keep it from falling back", file=sys.stderr)


def _fallback(legacy: str, why: str, strict: bool = False, why_strict: str = "") -> VoiceAuth:
    if strict:   # never widen to a broader credential
        return VoiceAuth(mode="none", describe=f"{why}; voice will not use a wider credential because {why_strict}. "
                                               "Pair this device again from the IRIS app.")
    if legacy:
        return VoiceAuth(static=legacy, mode="legacy",
                         describe=f"{why}: using the shared hub token for now. Pair this device again from the IRIS app "
                                  "(Connect to my hub) so voice gets its own credential.")
    return VoiceAuth(mode="none",
                     describe=f"{why} and no hub token is set: voice only connects to a hub in local dev mode. "
                              "Pair this device from the IRIS app (Connect to my hub) to give voice its own credential.")


def adopt_from_stdin(hub_url: str, stream=None, store=None):
    """``python -m voice --token-stdin``: store the one credential line the app wrote to stdin (same rules as the
    agent: known fields only, size capped, nothing printed)."""
    return _oauth_client().adopt_credential_from_stdin(hub_url, "voice", stream=stream, store=store)
