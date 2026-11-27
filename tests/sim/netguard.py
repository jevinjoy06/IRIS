"""Socket guard: simulated runs must make zero real network / Ollama / hub-port connections.

``NetGuard`` patches ``socket.socket.connect(_ex)`` and name resolution. Loopback connects to ephemeral ports
are allowed (asyncio's own socketpair on Windows needs them) but the Ollama and hub ports, and anything
non-loopback, raise ``NetworkBlocked`` and are recorded in ``attempts``.
"""
from __future__ import annotations

import socket
from typing import Any

BLOCKED_PORTS = frozenset({11434, 7865, 7866})
LOOPBACK = ("127.", "::1", "localhost")


class NetworkBlocked(RuntimeError):
    pass


class NetGuard:
    def __init__(self) -> None:
        self.attempts: list[str] = []
        self._orig: dict[str, Any] = {}

    def _check(self, address: Any) -> None:
        host, port = None, None
        if isinstance(address, tuple) and len(address) >= 2:
            host, port = str(address[0]), address[1]
        elif isinstance(address, (str, bytes)):
            return  # unix socket path
        if host is None:
            return
        if not host.startswith(LOOPBACK) or port in BLOCKED_PORTS:
            self.attempts.append(f"{host}:{port}")
            raise NetworkBlocked(f"real network access blocked in the testbed: {host}:{port}")

    def __enter__(self) -> "NetGuard":
        guard = self
        self._orig = {"connect": socket.socket.connect, "connect_ex": socket.socket.connect_ex,
                      "getaddrinfo": socket.getaddrinfo}

        def connect(sock, address):
            guard._check(address)
            return guard._orig["connect"](sock, address)

        def connect_ex(sock, address):
            guard._check(address)
            return guard._orig["connect_ex"](sock, address)

        def getaddrinfo(host, port, *a, **kw):
            if host not in (None, "") and not str(host).startswith(LOOPBACK):
                guard.attempts.append(f"dns:{host}")
                raise NetworkBlocked(f"DNS lookup blocked in the testbed: {host}")
            return guard._orig["getaddrinfo"](host, port, *a, **kw)

        socket.socket.connect = connect          # type: ignore[method-assign]
        socket.socket.connect_ex = connect_ex    # type: ignore[method-assign]
        socket.getaddrinfo = getaddrinfo         # type: ignore[assignment]
        return self

    def __exit__(self, *exc: Any) -> None:
        socket.socket.connect = self._orig["connect"]        # type: ignore[method-assign]
        socket.socket.connect_ex = self._orig["connect_ex"]  # type: ignore[method-assign]
        socket.getaddrinfo = self._orig["getaddrinfo"]       # type: ignore[assignment]
