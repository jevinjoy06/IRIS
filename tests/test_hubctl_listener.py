"""`iris-hub stop` ends the hub and its helpers only, and an answer on the hub port counts only when the verified hub
is the listener. Only throwaway processes, folders and OS-chosen ports."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psutil
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "packaging"))

import hubctl  # noqa: E402

STUB = """import json, os, subprocess, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer

if os.environ.get("STUB_SPAWN"):  # what a hub leaves running: a helper of its own and a program it opened for the owner
    helper = subprocess.Popen([sys.executable, "-m", "hub.helper"])
    app = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    open(os.environ["STUB_SPAWN"], "w").write(json.dumps({"helper": helper.pid, "app": app.pid}))


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"version": os.environ.get("STUB_VERSION", "1.0.0"), "protocol": 1}).encode())

    def log_message(self, *a):
        pass


if os.environ.get("STUB_PORT"):
    HTTPServer(("127.0.0.1", int(os.environ["STUB_PORT"])), H).serve_forever()
time.sleep(120)
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def home(tmp_path):
    d = tmp_path / "home"
    d.mkdir()
    (d / ".env").write_text("HUB_PORT=17993\n", encoding="utf-8")
    return d


@pytest.fixture
def hub_stub(tmp_path):
    """Start `-m hub` from a stub package and record it as this folder's hub. Only these are ever killed."""
    procs, pids = [], []

    def start(home, *, port=None, spawn=False):
        pkg = tmp_path / "stub" / "hub"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "__main__.py").write_text(STUB, encoding="utf-8")
        (pkg / "helper.py").write_text("import time\ntime.sleep(120)\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "STUB_PORT", "STUB_SPAWN")}
        note = tmp_path / "spawned.json"
        if port:
            env["STUB_PORT"] = str(port)
        if spawn:
            env["STUB_SPAWN"] = str(note)
        proc = subprocess.Popen([sys.executable, "-m", "hub"], cwd=str(tmp_path / "stub"), env=env)
        procs.append(proc)
        (home / "hub.pid").write_text(json.dumps({"pid": proc.pid, "started": time.time()}), encoding="utf-8")
        deadline = time.time() + 15
        while (port and hubctl.probe("127.0.0.1", port, timeout=0.5) is None) or (spawn and not note.exists()):
            assert proc.poll() is None and time.time() < deadline, "the stub hub did not come up"
            time.sleep(0.1)
        if spawn:
            time.sleep(0.2)
            extra = {k: psutil.Process(v) for k, v in json.loads(note.read_text(encoding="utf-8")).items()}
            pids.extend(extra.values())
            return proc, extra
        return proc

    yield start
    for p in pids:
        try:
            p.kill()
        except psutil.NoSuchProcess:
            pass
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


@pytest.fixture
def impostor():
    """Another program that answers /status like a hub."""
    servers = []

    def start():
        class H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"version": "9.9.9", "protocol": 1}).encode())

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return srv.server_address[1]

    yield start
    for srv in servers:
        srv.shutdown()
        srv.server_close()


def test_stop_ends_the_hub_and_its_helpers_but_not_programs_it_opened(home, hub_stub):
    proc, extra = hub_stub(home, spawn=True)
    assert hubctl.stop(home) == {"running": False, "message": "stopped"}
    assert proc.wait(timeout=10) is not None
    _gone, alive = psutil.wait_procs([extra["helper"]], timeout=5)
    assert not alive, "the hub's own helper was left running"
    assert extra["app"].is_running(), "a program the hub opened was killed"


def test_stop_does_not_report_stopped_while_part_of_the_hub_survives(home, hub_stub, monkeypatch):
    _proc, extra = hub_stub(home, spawn=True)
    stubborn = extra["helper"].pid
    for name in ("kill", "terminate"):
        real = getattr(psutil.Process, name)
        monkeypatch.setattr(psutil.Process, name, lambda self, real=real: None if self.pid == stubborn else real(self))
    got = hubctl.stop(home, wait=1)
    assert got["running"] is True and "did not stop" in got["message"], got
    assert (home / "hub.pid").exists()


def test_another_program_answering_for_a_silent_hub_is_not_believed(home, hub_stub, impostor):
    port = impostor()
    (home / ".env").write_text(f"HUB_PORT={port}\n", encoding="utf-8")
    hub_stub(home)  # the recorded hub is alive but does not listen; something else answers on its port
    st = hubctl.status(home)
    assert (st["running"], st["healthy"], st["version"]) == (True, False, None)


@pytest.mark.parametrize("host", ["127.0.0.1", "LocalHost"])
def test_the_real_listener_is_recognised(home, hub_stub, host):
    port = free_port()
    (home / ".env").write_text(f"HUB_HOST={host}\nHUB_PORT={port}\n", encoding="utf-8")
    hub_stub(home, port=port)
    st = hubctl.status(home)
    assert (st["running"], st["healthy"], st["version"]) == (True, True, "1.0.0")


def test_start_does_not_call_an_impostor_its_own_started_hub(home, monkeypatch):
    answers = iter([None])
    monkeypatch.setattr(hubctl, "probe", lambda *a, **k: next(answers, {"version": "9.9.9"}))
    monkeypatch.setattr(hubctl, "_identify", lambda rec: "hub" if rec else "gone")
    monkeypatch.setattr(hubctl, "_serves", lambda *a, **k: False)

    class Proc:
        pid = 999_999_997

        def poll(self):
            return None

    got = hubctl.start(home, wait=1, popen=lambda *a, **k: Proc())
    assert got["message"].startswith("started but not healthy")
