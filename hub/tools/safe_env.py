"""Minimal, allowlisted environment for every child process the hub spawns.

QW-01: ``run_python`` / ``execute_command`` (and anything else that shells
out) used to inherit the hub process's FULL environment — ``IRIS_TOKEN``,
``TAVILY_API_KEY``, any OAuth/connector secret loaded into ``os.environ``,
DB paths, all of it. A model-written script or shell command could read
those straight out of ``os.environ`` / ``env`` / ``set`` / ``$env:`` with no
confirmation gate, independent of the output redaction in ``hub/logs.py``
(which only catches recognizable secret *shapes*, not arbitrary unknown
names).

The fix is that the child never sees the parent's real environment to begin
with. :func:`build_minimal_env` returns a small, explicit, by-NAME allowlist
of the variables Python / ``cmd.exe`` / PowerShell need to run normally —
nothing secret-shaped is in it, and nothing is ever copied from
``os.environ`` by prefix or wildcard. A caller that genuinely needs one more
specific non-secret variable (e.g. ``KERAS_BACKEND`` for a voice script)
passes it via ``extra``, by exact name, never as a wholesale env copy.
"""
from __future__ import annotations

import os
import sys

# Each entry copied only if it is actually set in the hub's own environment.
# Add to this list only by exact name, with a reason — never a prefix.
_WINDOWS_ALLOW = {
    "PATH",                    # resolve python.exe / cmd.exe / powershell.exe / git.exe / gh.exe
    "SYSTEMROOT",               # Windows needs this to find/load kernel32, ntdll, etc.
    "WINDIR",                   # alias some tools check instead of SYSTEMROOT
    "SYSTEMDRIVE",               # drive-letter assumptions in a few launchers
    "COMSPEC",                   # cmd.exe's own path (used when a shell re-execs itself)
    "PATHEXT",                   # extension resolution order (.exe/.cmd/.bat/.py...) on Windows
    "TEMP", "TMP",               # Python tempfile, pip, PowerShell transcripts
    "NUMBER_OF_PROCESSORS",      # os.cpu_count() / multiprocessing fallback on Windows
    "PROCESSOR_ARCHITECTURE",    # some native wheels / launchers branch on this
    "OS",                        # a few build tools check this is "Windows_NT"
    "USERNAME",                  # pip / icacls-style tools key off this
    "USERPROFILE",               # pip cache, Python user site, PowerShell profile paths
    "HOMEDRIVE", "HOMEPATH",     # older tools derive the home path from these instead
    "APPDATA", "LOCALAPPDATA",   # pip/uv caches, PowerShell module autoload paths
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",  # install-path lookups
    "ALLUSERSPROFILE", "PUBLIC",
}

_POSIX_ALLOW = {
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "SHELL", "USER", "TERM",
}


def build_minimal_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """A small, explicit child-process env: no secrets, ever.

    Starts from an allowlist of exact variable NAMES needed for Python /
    cmd.exe / PowerShell (or their POSIX equivalents) to run normally,
    copying each only if it is set in the hub's own environment. ``extra``
    layers in caller-named, non-secret overrides (e.g. ``GIT_*`` plumbing
    for git_local, ``GH_*`` for github_read) — never a wholesale copy of
    ``os.environ``.
    """
    allow = _WINDOWS_ALLOW if sys.platform == "win32" else _POSIX_ALLOW
    env = {name: os.environ[name] for name in allow if name in os.environ}
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env
