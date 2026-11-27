"""Per-family tool policy declarations (W0-a).

A new tool family adds ONE declaration (usually in its own module, at import) instead of editing the four shared
classification files (``hub/agent/risk.py``, ``hub/connectors/egress.py``, ``hub/autonomy/domains.py``,
``scripts/tools_doc.py``)::

    from hub.tools import policy_decl
    policy_decl.declare("file_find", policy_decl.ToolPolicy(
        policy="read_only", egress="local", domain="observe", runs_on="hub machine (inside the file sandbox)",
        result_taint="file"))

How the four readers use it (see each file):

* They consult the declarations only AFTER their own built-in tables (built-ins always win).
* TIGHTEN-ONLY: declaring a name the built-in tables (or a connector manifest) already classify raises
  ``PolicyConflict`` at import, so a declaration can never re-classify an existing tool, and a second, different
  declaration of the same name raises too. ``read_only`` must be domain ``observe`` and carry no ``static_assess``;
  ``observe`` is reserved for ``read_only`` (and a ``read_only`` tool may not open networks; with cloud egress it must
  declare a ``result_taint``); ``arg`` must carry a ``low_arg_check``; ``static_assess`` / ``low_arg_check`` are only ever used to ASK more.
* ``"action"`` (a model-declared ``risk`` parameter, F-INV-2) is NOT a valid policy for a declared tool.
* A tool nobody declares stays gated everywhere (fail closed): not read-only, gated under taint/autonomy, egress
  ``cloud`` (hidden in local-only mode), domain ``exec``. ``tests/test_policy_decl.py`` fails CI when a registered
  tool has neither a built-in classification nor a declaration.

This module imports nothing from ``hub`` at module level (the readers import it), only inside functions.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

POLICIES = ("read_only", "low_ok", "arg", "gated")
EGRESS_CLASSES = ("local", "cloud", "network-opens")
RESULT_TAINTS = ("-", "file", "web", "private")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_RESERVED_PREFIXES = ("skill__", "mcp__", "home_", "forge__")   # classified by rule elsewhere; a declaration must not touch them


class PolicyConflict(RuntimeError):
    """A declaration is invalid, duplicates another, or would re-classify an existing tool."""


@dataclass(frozen=True)
class ToolPolicy:
    policy: str                                   # read_only | low_ok | arg | gated
    egress: str                                   # local | cloud | network-opens
    domain: str                                   # one of hub.autonomy.domains.BASE_DOMAINS
    runs_on: str                                  # plain text for docs/TOOLS.md
    result_taint: str = "-"                       # what the RESULT marks the session with (docs column)
    static_assess: Callable[[dict], "tuple[str, str] | None"] | None = None   # risk derived from the args only
    low_arg_check: Callable[..., bool] | None = None    # (args, context_hosts) -> bool; only with policy="arg"
    transient: bool = False                       # skip fact extraction for turns using it


_DECLARED: dict[str, ToolPolicy] = {}


def _builtin_classified(tool: str) -> str | None:
    """Which built-in table already classifies ``tool`` (None when none does). Fails closed on import trouble."""
    try:
        from hub.agent import risk
        from hub.autonomy import domains
        from hub.connectors import egress
    except Exception as e:  # noqa: BLE001 - cannot check: refuse the declaration
        raise PolicyConflict(f"cannot verify {tool!r} against the built-in tables: {type(e).__name__}") from e
    if risk._is_builtin_classified(tool) or tool in risk.TRUSTED_INTERNAL_TOOLS or tool in risk.UNATTENDED_SAFE:
        return "hub/agent/risk.py"
    if tool in egress.BUILTIN_EGRESS or tool in egress.CONNECTOR_CLOUD_TOOLS:
        return "hub/connectors/egress.py"
    if tool in domains.TOOL_DOMAINS or tool in domains._PATH_SPLIT_TOOLS or tool in domains.HOME_SECURITY_TOOLS:
        return "hub/autonomy/domains.py"
    if tool.startswith(domains._CONNECTOR_WRITE_PREFIXES):
        return "a connector prefix in hub/autonomy/domains.py"
    reg = risk._connector_registry()
    if reg is not None:
        try:
            if reg.is_connector_tool(tool):
                return "a connector manifest"
        except Exception as e:  # noqa: BLE001
            raise PolicyConflict(f"cannot verify {tool!r} against the connector registry: {type(e).__name__}") from e
    return None


def validate(tool: str, p: ToolPolicy) -> None:
    """Raise PolicyConflict unless ``p`` is a well-formed declaration for ``tool``."""
    if not isinstance(tool, str) or not _NAME_RE.fullmatch(tool) or tool.startswith(_RESERVED_PREFIXES):
        raise PolicyConflict(f"bad or reserved tool name {tool!r}")
    if not isinstance(p, ToolPolicy):
        raise PolicyConflict(f"{tool}: declaration must be a ToolPolicy")
    if p.policy not in POLICIES:
        raise PolicyConflict(f"{tool}: policy {p.policy!r} is not one of {POLICIES} ('action' is not allowed)")
    if p.egress not in EGRESS_CLASSES:
        raise PolicyConflict(f"{tool}: egress {p.egress!r} is not one of {EGRESS_CLASSES}")
    if p.result_taint not in RESULT_TAINTS:
        raise PolicyConflict(f"{tool}: result_taint {p.result_taint!r} is not one of {RESULT_TAINTS}")
    if not isinstance(p.runs_on, str) or not p.runs_on.strip():
        raise PolicyConflict(f"{tool}: runs_on must say where the tool runs")
    from hub.autonomy import domains
    if p.domain not in domains.BASE_DOMAINS or p.domain == domains.HOME_SECURITY:
        raise PolicyConflict(f"{tool}: domain {p.domain!r} is not an allowed autonomy domain")
    if p.policy == "read_only" and (p.domain != "observe" or p.static_assess is not None):
        raise PolicyConflict(f"{tool}: a read_only tool must be domain 'observe' and have no static_assess")
    # Both directions (SA-W0 L1): 'observe' carries the most permissive default dial, so only read_only tools may use it.
    if p.policy != "read_only" and p.domain == "observe":
        raise PolicyConflict(f"{tool}: domain 'observe' is reserved for read_only tools (policy {p.policy!r})")
    if p.policy == "read_only" and p.egress == "network-opens":
        raise PolicyConflict(f"{tool}: a read_only tool may not open network connections (egress 'network-opens')")
    if p.policy == "read_only" and p.egress == "cloud" and p.result_taint == "-":
        raise PolicyConflict(f"{tool}: a read_only tool with cloud egress must declare its result_taint "
                             f"(file | web | private)")
    if p.policy == "arg" and p.low_arg_check is None:
        raise PolicyConflict(f"{tool}: policy 'arg' needs a low_arg_check")
    if p.policy != "arg" and p.low_arg_check is not None:
        raise PolicyConflict(f"{tool}: low_arg_check is only valid with policy='arg'")
    if p.static_assess is not None and not callable(p.static_assess):
        raise PolicyConflict(f"{tool}: static_assess must be callable")
    if p.low_arg_check is not None and not callable(p.low_arg_check):
        raise PolicyConflict(f"{tool}: low_arg_check must be callable")


def declare(tool: str, p: ToolPolicy) -> None:
    """Register the policy of a NEW tool. Raises PolicyConflict on a built-in/connector name, a conflicting duplicate
    or an invalid declaration. Re-declaring an identical policy is a no-op."""
    validate(tool, p)
    prior = _DECLARED.get(tool)
    if prior is not None:
        if prior == p:
            return
        raise PolicyConflict(f"{tool}: already declared with a different policy")
    where = _builtin_classified(tool)
    if where is not None:
        raise PolicyConflict(f"{tool}: already classified by {where}; a declaration may only add new tools")
    _DECLARED[tool] = p


def get(tool: object) -> ToolPolicy | None:
    return _DECLARED.get(tool) if isinstance(tool, str) else None


def transient_names() -> frozenset[str]:
    """Single source of truth for fact-extraction skipping: every declaration with ``transient=True`` (SA-W6-A L1)."""
    return frozenset(n for n, p in _DECLARED.items() if p.transient)


def all_declared() -> dict[str, ToolPolicy]:
    return dict(_DECLARED)


def check_all() -> list[str]:
    """Re-verify every declaration against the (fully loaded) built-in tables; returns the problems (CI / inventory)."""
    problems = []
    try:      # connector manifests are discovered lazily: make sure their names are known before comparing
        from hub.agent import risk
        reg = risk._connector_registry()
        if reg is not None:
            reg.discover()
    except Exception as e:  # noqa: BLE001
        problems.append(f"connector discovery failed: {type(e).__name__}")
    for name, p in sorted(_DECLARED.items()):
        try:
            validate(name, p)
            where = _builtin_classified(name)
            if where is not None:
                problems.append(f"{name}: also classified by {where}")
        except PolicyConflict as e:
            problems.append(str(e))
    return problems


def _reset_for_tests() -> None:
    _DECLARED.clear()
