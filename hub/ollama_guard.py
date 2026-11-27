"""Guard: with IRIS_FORBID_OLLAMA=1, any attempt to open a socket to the real Ollama port (11434) raises.

CI runners, staging and agent worktrees must never reach a real Ollama: a test that silently did so would pass on a dev
PC and hang on CI, and a staging hub would load models on the owner's GPU. Off by default (production is the sole
Ollama owner). Standard library only; install() is idempotent and uninstall() restores the original socket methods.
"""
from __future__ import annotations

import os
import socket

REAL_OLLAMA_PORT = 11434
_orig_connect = socket.socket.connect
_orig_connect_ex = socket.socket.connect_ex
_installed = False


class RealOllamaForbidden(RuntimeError):
    """Raised instead of connecting to the real Ollama (port 11434) while IRIS_FORBID_OLLAMA=1."""


def enabled(env: dict | None = None) -> bool:
    return (env if env is not None else os.environ).get("IRIS_FORBID_OLLAMA", "").strip() in ("1", "true", "yes")


def _check(address) -> None:
    if isinstance(address, tuple) and len(address) >= 2 and address[1] == REAL_OLLAMA_PORT:
        raise RealOllamaForbidden(f"connect to {address[0]}:{REAL_OLLAMA_PORT} blocked: IRIS_FORBID_OLLAMA=1 "
                                  "(use the fake brain, scripts/fake_ollama_server.py, or take the GPU lease)")


def _connect(self, address):
    _check(address)
    return _orig_connect(self, address)


def _connect_ex(self, address):
    _check(address)
    return _orig_connect_ex(self, address)


def install() -> None:
    global _installed
    if not _installed:
        socket.socket.connect = _connect  # type: ignore[method-assign]
        socket.socket.connect_ex = _connect_ex  # type: ignore[method-assign]
        _installed = True


def uninstall() -> None:
    global _installed
    socket.socket.connect = _orig_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = _orig_connect_ex  # type: ignore[method-assign]
    _installed = False


def install_if_enabled() -> bool:
    if enabled():
        install()
        return True
    return False
