from pathlib import Path

HUB_MAIN = Path(__file__).resolve().parents[1] / "hub" / "__main__.py"


def test_hub_host_default_is_loopback_not_wildcard():
    # The bind decision lives in hub.net_bind (importing hub.__main__ would start uvicorn): with no HUB_HOST the
    # hub listens on loopback only, never a wildcard; __main__ must route through it and never name a wildcard.
    from hub import net_bind

    bind = net_bind.compute_bind_set({"IRIS_REMOTE_ACCESS": "off"}, ipv6_ok=lambda: False)
    assert bind["addrs"] == ["127.0.0.1"] and not bind["host_override"]
    assert not set(bind["addrs"]) & net_bind.FORBIDDEN
    source = HUB_MAIN.read_text(encoding="utf-8")
    assert "net_bind.compute_bind_set()" in source
    assert '"0.0.0.0"' not in source


def test_dev_reload_is_off_on_windows_unless_asked():
    # a reloading uvicorn on Windows runs on a SelectorEventLoop, where create_subprocess_exec raises
    # NotImplementedError: battery_info, process_audit, git tools ... all failed under a plain `npm run hub`
    from hub import paths

    assert paths.dev_reload({}, "win32") is False
    assert paths.dev_reload({"IRIS_RELOAD": "1"}, "win32") is True
    assert paths.dev_reload({}, "linux") is True
    for env in ({"IRIS_ENV": "production", "IRIS_RELOAD": "1"}, {"IRIS_ENV": "staging"}):
        assert paths.dev_reload(env, "win32") is False and paths.dev_reload(env, "linux") is False
    source = HUB_MAIN.read_text(encoding="utf-8")
    assert source.count("reload=_reload") == 2 and "reload=not production" not in source


def test_launcher_says_the_port_is_busy_before_loading_anything():
    import os
    import shutil
    import socket
    import subprocess

    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        env = dict(os.environ, HUB_PORT=str(port), HUB_HOST="127.0.0.1")
        r = subprocess.run([node, str(HUB_MAIN.parents[1] / "scripts" / "dev-hub.mjs")], env=env, capture_output=True,
                           text=True, timeout=30)
    assert r.returncode == 1
    assert f"port {port} is busy: another program is using it" in r.stderr and "HUB_PORT" in r.stderr
    assert "Ollama" not in r.stdout
