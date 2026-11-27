"""IRIS_FORBID_OLLAMA guard: blocks :11434 only, never opens a real connection to it."""
import socket

import pytest

from hub import ollama_guard


@pytest.fixture
def guard():
    ollama_guard.install()
    yield
    ollama_guard.uninstall()


def test_connect_to_real_ollama_port_raises(guard):
    with socket.socket() as s, pytest.raises(ollama_guard.RealOllamaForbidden, match="11434"):
        s.connect(("127.0.0.1", 11434))
    with socket.socket() as s, pytest.raises(ollama_guard.RealOllamaForbidden):
        s.connect_ex(("localhost", 11434))
    with pytest.raises(ollama_guard.RealOllamaForbidden):
        socket.create_connection(("127.0.0.1", 11434), timeout=1)


def test_other_ports_including_the_fake_brain_are_allowed(guard):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
    finally:
        srv.close()
    assert port != 11434


def test_uninstall_restores_and_default_is_off(monkeypatch):
    monkeypatch.delenv("IRIS_FORBID_OLLAMA", raising=False)
    assert ollama_guard.enabled() is False and ollama_guard.install_if_enabled() is False
    assert socket.socket.connect is ollama_guard._orig_connect
    monkeypatch.setenv("IRIS_FORBID_OLLAMA", "1")
    assert ollama_guard.enabled()
    ollama_guard.install()
    ollama_guard.uninstall()
    assert socket.socket.connect is ollama_guard._orig_connect


def test_install_is_idempotent(guard):
    ollama_guard.install()
    with socket.socket() as s, pytest.raises(ollama_guard.RealOllamaForbidden):
        s.connect(("127.0.0.1", 11434))
