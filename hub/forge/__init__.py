"""IRIS Tool Forge (F1-a core: manifest, store, lifecycle, risk). Inert: importing this package registers nothing.

Invariants (docs/plans/2026-11-21-tool-catalog-and-forge.md section 6.13) owned by this chunk:
  FG-I1  only an OwnerApproval (minted by the owner promote/resume route) moves a tool above ``quarantined`` or out
         of ``suspended``; IRIS/agent/edge/voice/phone principals never can.
  FG-I3  effective risk never shrinks without an owner approval and never below the inferred risk.
  FG-I6  a call runs only the exact (name, hash) approved; any code/test/manifest change is a NEW hash that starts
         at ``draft``; a tampered stored row is blocked (suspended) on read.
  FG-I12 import never sets a tier above ``quarantined`` (``store.put_version`` always starts at draft).
  FG-I14 / UD-F7 / UD-F8: no unattended use, no forged-calls-forged in v1 (the manifest refuses forge__ tools).
Also UD-F3 (no commands) and UD-F6 (``trusted`` only for tools that only read) are enforced here.
"""
from __future__ import annotations

import os
import unicodedata
from typing import Callable

FORGE_PREFIX = "forge__"


def fold_tool_name(name: object) -> str:
    """Classification form of a tool NAME (SA-F1 #7/11): NFKC, invisible format/control characters and lookalike
    letters folded (``hub.autonomy.domains.fold_name``), surrounding whitespace stripped, lower-cased. The raw name is
    still what dispatches; this only decides how a name is CLASSIFIED, so ``Forge__x``, ``FORGE__X``, ``ｆｏｒｇｅ__x``
    and `` forge__x`` are all treated as forged tools (gated / refused)."""
    if not isinstance(name, str):
        return ""
    try:
        from hub.autonomy.domains import fold_name   # lazy: no import cycle at load
        t = fold_name(name)
    except Exception:  # noqa: BLE001 - fall back to a local NFKC fold, never to the raw name
        t = unicodedata.normalize("NFKC", name)
        t = unicodedata.normalize("NFKC", "".join(c for c in t if unicodedata.category(c) not in ("Cf", "Cc")))
    return t.strip().lower()


def is_forge_name(name: object) -> bool:
    """True for ANY spelling of a ``forge__`` tool name (case, width, zero-width, lookalike letters). Fails closed
    toward 'is a forge tool'. Use this everywhere a name is classified; keep dispatch exact."""
    return fold_tool_name(name).startswith(FORGE_PREFIX)

_enabled_provider: Callable[[], bool] | None = None


def set_enabled_provider(fn: Callable[[], bool] | None) -> None:
    """Wiring seam (F1-d): supplies 'Labs tool_forge AND setting forge_enabled AND not killed'."""
    global _enabled_provider
    _enabled_provider = fn


def enabled() -> bool:
    """Fail closed: False unless env IRIS_FORGE != '0' and a provider (installed by the wiring chunk) says yes."""
    if os.environ.get("IRIS_FORGE", "").strip() == "0":
        return False
    if _enabled_provider is None:
        return False
    try:
        return bool(_enabled_provider())
    except Exception:  # noqa: BLE001 - a broken provider must disable, never enable
        return False
