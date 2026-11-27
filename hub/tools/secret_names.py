"""ONE source of truth for "this file NAME looks like it holds secrets" (SA-W3 L1).

Used by ``file_system.is_protected`` (so every file tool inherits it) and by ``dev_read`` (``code_search`` walker and
ripgrep hits, plus the fixed ``rg`` exclude globs). Name based only, case-insensitive; add patterns HERE, nowhere else.
"""
from __future__ import annotations

import fnmatch
import re

# fnmatch-style globs, matched against the base name, lower-cased
SECRET_GLOBS: tuple[str, ...] = (
    ".env", ".env*", "*.env", "*.tfvars", "*.tfvars.json", ".npmrc", ".pypirc", ".netrc", ".htpasswd",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*",
    "*.pem", "*.pfx", "*.p12", "*.key", "*.ppk", "*.kdbx", "*.keystore", "*.jks", "*.ovpn", "*.tfstate", "*.gpg",
    "*.asc", "*.secret",
    "service-account*.json", "serviceaccount*.json", "kubeconfig*", ".dockerconfigjson", ".dockercfg",
    "credentials", "credentials.*", "credential", "credential.*",
    "secrets*.json", "secrets*.yaml", "secrets*.yml", "secrets*.toml", "secret.*", "secrets.*",
)

_RX = re.compile("|".join(f"(?:{fnmatch.translate(g)})" for g in SECRET_GLOBS), re.IGNORECASE)

# ONE brace-alternation glob for ripgrep (-g '!{a,b,...}'): the argv runner caps the number of arguments, so a glob per
# pattern does not fit. rg globs are case sensitive and are only an optimisation: the name check above is applied to
# every hit as well.
RG_EXCLUDES: tuple[str, ...] = ("!{" + ",".join(g for g in SECRET_GLOBS if g not in {"credential", "credential.*"}) + "}",)


def is_secret_name(name: str) -> bool:
    """True when the base ``name`` matches a secret-file pattern."""
    return bool(name) and _RX.fullmatch(name) is not None
