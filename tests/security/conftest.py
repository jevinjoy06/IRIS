"""Fixtures for the connector security contract.

Every test here runs with outbound network blocked (loopback only), env switches cleared, and the throwaway
database/secret store the main conftest already provides. No test may touch :7865, hub/iris.db, hub/.env or a
real account.
"""
from __future__ import annotations

import socket

import pytest

_LOOPBACK = {"127.0.0.1", "::1", "localhost", "0.0.0.0", ""}


class NetworkBlocked(OSError):
    """Raised when a contract test tries to reach a non-loopback host."""


def _host_of(address) -> str:
    if isinstance(address, tuple) and address:
        return str(address[0])
    return str(address)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    real_connect = socket.socket.connect
    real_getaddrinfo = socket.getaddrinfo

    def connect(self, address):
        if _host_of(address) not in _LOOPBACK and not _host_of(address).startswith("127."):
            raise NetworkBlocked(f"contract tests may not reach {_host_of(address)!r}")
        return real_connect(self, address)

    def getaddrinfo(host, *a, **kw):
        if host not in _LOOPBACK and not str(host).startswith("127."):
            # IP literals resolve without DNS and are harmless; names are blocked.
            try:
                import ipaddress
                ipaddress.ip_address(str(host).split("%")[0])
            except ValueError:
                raise socket.gaierror(f"contract tests may not resolve {host!r}")
        return real_getaddrinfo(host, *a, **kw)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


@pytest.fixture(autouse=True)
def _clean_switches(monkeypatch):
    for k in ("IRIS_CONNECTORS", "IRIS_LOCAL_ONLY", "IRIS_MCP"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def secret_store(monkeypatch):
    """An in-memory SecretStore (never the real credential manager), or skip when the store is not merged."""
    try:
        from hub.connectors import secrets
    except Exception:  # noqa: BLE001
        pytest.skip("hub.connectors.secrets not present yet")
    prev = getattr(secrets, "_backend", None)
    mem = secrets.MemoryBackend()
    secrets.set_backend(mem)
    yield secrets
    secrets.set_backend(prev)


@pytest.fixture
def conn_registry():
    """The global connector registry with any contract fakes removed afterwards."""
    try:
        from hub.connectors import registry as reg_mod
        reg = reg_mod.registry
    except Exception:  # noqa: BLE001
        pytest.skip("hub.connectors.registry not present yet (no connector framework to test)")
    added: list[str] = []

    class Handle:
        registry = reg

        def add(self, connector, *, connected: bool = True):
            reg.register(connector)
            added.append(connector.manifest.id)
            reg.tracker(connector.manifest.id).connected = connected
            return connector

    yield Handle()
    for cid in added:
        reg.unregister(cid)
