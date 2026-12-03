"""package_hub.py outputs (manifest/checksums/zip) and packaging/hubctl.py (mocked processes/schtasks)."""
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


package_hub = _load("package_hub", "scripts/package_hub.py")
hubctl = _load("hubctl", "packaging/hubctl.py")


# ---------------------------------------------------------------- package_hub

@pytest.fixture(scope="module")
def staged(tmp_path_factory):
    out = tmp_path_factory.mktemp("dist")
    res = package_hub.stage(out)
    package_hub.write_checksums(out)
    package_hub.size_report(out)
    return out, res


def test_manifest_lists_every_file_with_correct_hash(staged):
    out, res = staged
    m = json.loads((res["bundle"] / "MANIFEST.json").read_text(encoding="utf-8"))
    assert m["version"] == package_hub.read_version()
    assert m["files"], "manifest is empty"
    for f in m["files"]:
        p = res["bundle"] / f["path"]
        assert p.is_file()
        assert hashlib.sha256(p.read_bytes()).hexdigest() == f["sha256"]
    assert [f["path"] for f in m["files"]] == sorted(f["path"] for f in m["files"])


def test_bundle_has_required_parts_and_no_secrets(staged):
    _, res = staged
    names = {p.relative_to(res["bundle"]).as_posix() for p in res["bundle"].rglob("*") if p.is_file()}
    for need in ("hub/__main__.py", "hub/models.json", "hub/requirements.lock.txt", "hub/VERSION",
                 "packaging/hubctl.py", "MANIFEST.json"):
        assert need in names
    bad = [n for n in names if n.endswith((".db", ".pyc", ".log")) or (n.split("/")[-1].startswith(".env") and not n.endswith(".template"))
           or n.startswith("hub/google/") or ("token" in n.lower() and not n.endswith(".py"))]
    assert not bad, bad
    assert (res["bundle"] / "hub" / "VERSION").read_text().strip() == package_hub.read_version()


def _snapshot(into: Path) -> Path:
    """A frozen copy of exactly what ships. In a fresh checkout the live tree is not still: other tests (parallel
    workers) create a dev hub's runtime files under hub/ between two stagings, which is not a packaging difference."""
    sources = package_hub.collect(ROOT) + [(ROOT / "clients" / "laptop" / "package.json", "clients/laptop/package.json")]
    for src, rel in sources:
        dst = into / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(src, dst)
        except FileNotFoundError:     # a short-lived runtime file that vanished: it is in neither staging
            continue
    return into


def test_checksums_file_matches_zip_and_zip_is_deterministic(staged, tmp_path):
    out, res = staged
    line = (out / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines()[0]
    digest, name = line.split(" *")
    assert name == res["zip"].name
    assert digest == hashlib.sha256(res["zip"].read_bytes()).hexdigest()
    src = _snapshot(tmp_path / "src")
    first = package_hub.stage(tmp_path / "a", root=src)
    again = package_hub.stage(tmp_path / "b", root=src)
    assert first["zip"].read_bytes() == again["zip"].read_bytes()  # reproducible
    assert len(first["manifest"]["files"]) > 100
    with zipfile.ZipFile(res["zip"]) as z:
        assert {i.date_time for i in z.infolist()} == {package_hub.FIXED_ZIP_DATE}


def test_size_report_written(staged):
    out, _ = staged
    assert "iris-hub-" in (out / "size-report.txt").read_text(encoding="utf-8")


def test_lock_is_current_with_requirements():
    assert package_hub.check_lock() == [], "hub/requirements.txt changed: regenerate hub/requirements.lock.txt"


def test_lock_is_hash_pinned():
    text = (ROOT / "hub" / "requirements.lock.txt").read_text(encoding="utf-8")
    reqs = [ln for ln in text.splitlines() if "==" in ln and not ln.startswith(("#", " "))]
    assert reqs and text.count("--hash=sha256:") >= len(reqs)


def test_package_version_single_source():
    from hub import version

    assert version.HUB_VERSION == package_hub.read_version()


# ---------------------------------------------------------------- hubctl

def test_runtime_python_prefers_venv_then_embeddable(tmp_path):
    assert hubctl.runtime_python(tmp_path) == Path(sys.executable)
    emb = tmp_path / "runtime" / "python" / ("python.exe" if sys.platform == "win32" else "bin/python")
    emb.parent.mkdir(parents=True)
    emb.write_text("")
    assert hubctl.runtime_python(tmp_path) == emb
    venv = tmp_path / "runtime" / "venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    venv.parent.mkdir(parents=True)
    venv.write_text("")
    assert hubctl.runtime_python(tmp_path) == venv


def test_status_when_nothing_recorded(tmp_path):
    st = hubctl.status(tmp_path)
    assert st["running"] is False and st["pid"] is None


def test_start_refuses_when_port_answers_from_foreign_process(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("HUB_PORT=17998\n", encoding="utf-8")
    monkeypatch.setattr(hubctl, "probe", lambda *a, **k: {"version": "x"})
    with pytest.raises(RuntimeError, match="not started by IRIS"):
        hubctl.start(tmp_path, popen=lambda *a, **k: pytest.fail("must not spawn"))


def test_start_spawns_with_production_env_and_records_pid(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("HUB_PORT=17998\nIRIS_TOKEN=" + "t" * 40 + "\n", encoding="utf-8")
    seen = {}

    class Proc:
        pid = 4242

        def poll(self):
            return None

    def fake_popen(cmd, **kw):
        seen["cmd"], seen["env"] = cmd, kw["env"]
        return Proc()

    calls = iter([None, {"version": "1.0.0"}, {"version": "1.0.0"}])  # not running -> healthy
    monkeypatch.setattr(hubctl, "probe", lambda *a, **k: next(calls, {"version": "1.0.0"}))
    monkeypatch.setattr(hubctl, "_identify", lambda rec: "hub" if rec and rec.get("pid") == 4242 else "gone")
    monkeypatch.setattr(hubctl, "_serves", lambda rec, host, port: True)  # the fake child "listens"
    res = hubctl.start(tmp_path, wait=5, popen=fake_popen)
    assert seen["cmd"][1:] == ["-m", "hub"]
    assert seen["env"]["IRIS_ENV"] == "production" and seen["env"]["IRIS_HOME"] == str(tmp_path)
    assert json.loads((tmp_path / "hub.pid").read_text())["pid"] == 4242
    assert res["message"] == "started"


def test_stop_only_touches_recorded_pid_and_is_noop_when_absent(tmp_path, monkeypatch):
    assert hubctl.stop(tmp_path)["message"] == "not running"
    (tmp_path / "hub.pid").write_text(json.dumps({"pid": 99999}), encoding="utf-8")
    monkeypatch.setattr(hubctl, "_identify", lambda rec: "gone")
    ran = []
    monkeypatch.setattr(hubctl.subprocess, "run", lambda *a, **k: ran.append(a))
    hubctl.stop(tmp_path)
    assert not ran and not (tmp_path / "hub.pid").exists()


def test_autostart_dry_run_and_prompt(tmp_path):
    r = hubctl.autostart("install", dry_run=True, data=tmp_path)
    assert r["dry_run"] and r["command"][:2] == ["schtasks", "/Create"] and "ONLOGON" in r["command"]
    ran = []
    fake_run = lambda cmd, **k: ran.append(cmd) or type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()  # noqa: E731
    declined = hubctl.autostart("install", run=fake_run, ask=lambda _: "n", data=tmp_path)
    assert declined["changed"] is False and not ran  # real registration needs an explicit yes
    ok = hubctl.autostart("remove", yes=True, run=fake_run, data=tmp_path)
    assert ok["changed"] and ran[0][:2] == ["schtasks", "/Delete"]


def test_autostart_failure_is_reported(tmp_path):
    bad = lambda cmd, **k: type("R", (), {"returncode": 1, "stdout": "", "stderr": "Access is denied"})()  # noqa: E731
    with pytest.raises(RuntimeError, match="Access is denied"):
        hubctl.autostart("install", yes=True, run=bad, data=tmp_path)


def test_models_report_sizes_and_never_downloads(tmp_path):
    (tmp_path / "models.json").write_text(json.dumps({"roles": {"agent": ["qwen2.5:7b", "mystery:1b"]}}), encoding="utf-8")
    ran = []

    def fake_run(cmd, **k):
        ran.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "NAME ID SIZE\nqwen2.5:7b abc 4GB\n", "stderr": ""})()

    rep = hubctl.models_report(tmp_path, run=fake_run)
    by = {m["name"]: m for m in rep["models"]}
    assert by["qwen2.5:7b"]["installed"] and not by["mystery:1b"]["installed"]
    assert rep["unknown_size"] == ["mystery:1b"]
    assert all(c[:2] == ["ollama", "list"] for c in ran)


def test_pull_requires_confirmation_and_known_model(tmp_path, monkeypatch):
    monkeypatch.setenv("IRIS_HOME", str(tmp_path))
    (tmp_path / "models.json").write_text(json.dumps({"roles": {"agent": ["qwen2.5:7b"]}}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="--yes"):
        hubctl.pull_model("qwen2.5:7b", yes=False, run=lambda c: pytest.fail("no download without confirm"))
    with pytest.raises(RuntimeError, match="not one of"):
        hubctl.pull_model("evil:100b", yes=True, run=lambda c: 0)
    assert hubctl.pull_model("qwen2.5:7b", yes=True, run=lambda c: 0) == 0


def test_firewall_guidance_never_suggests_any_address():
    text = hubctl.firewall_guidance(data=Path("."))
    assert "100.64.0.0/10" in text and "0.0.0.0" in text.split("(never")[1].split(")")[0]


def _in_bundle(bundle: Path, home: Path, code: str) -> str:
    """Run ``code`` with the staged bundle as the only IRIS source, on a throwaway data folder."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update(IRIS_HOME=str(home), IRIS_CONFIG_DIR=str(home / "cfg"), IRIS_ISOLATED="1", PYTHONDONTWRITEBYTECODE="1",
               PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring")
    run = subprocess.run([sys.executable, "-c", code], cwd=bundle, capture_output=True, text=True, timeout=120, env=env)
    assert run.returncode == 0, run.stderr[-1500:]
    return run.stdout.strip()


def test_the_staged_hub_can_still_tell_which_facts_are_sensitive(staged, tmp_path):
    """The word list used to live under tests/, which neither the bundle nor the public source carries."""
    _out, res = staged
    code = "from hub import memory_sensitive as m; print(sorted(m.classify('User has diabetes')))"
    run = subprocess.run([sys.executable, "-c", code], cwd=res["bundle"], capture_output=True, text=True, timeout=120,
                         env={**os.environ, "IRIS_HOME": str(tmp_path)})
    assert run.stdout.strip() == "['health']", run.stderr[-1500:]


def test_the_staged_hub_can_run_its_desktop_tools(staged, tmp_path):
    """process_list, battery_info, network_info, volume and the media tools run through helpers kept in clients/laptop.
    Every argv is built, the helper process starts and lists processes (read-only); no key is pressed."""
    _out, res = staged
    code = """
import asyncio
from hub.tools import devtools, machine_health
args = {"media_control": {"action": "play_pause"}, "volume": {"action": "up"}, "open_url": {"url": "https://example.com"},
        "window_action": {"title": "x", "action": "minimize"}, "process_stop": {"name": "notepad"},
        "power_action": {"action": "display_off"}, "set_setting": {"setting": "dark_mode", "value": "on"}}
helper = devtools._helper()
for name in devtools.DEVTOOL_NAMES:
    helper.build_argv(name, args.get(name, {}))
print(asyncio.run(devtools._run_local(["nonsense"]))["error"])
print(asyncio.run(devtools._run_local(helper.build_argv("process_list", {"limit": 3})))["ok"])
print(callable(machine_health._sys_health().collect))
"""
    assert _in_bundle(res["bundle"], tmp_path, code).splitlines() == ["unrecognised helper command", "True", "True"]


def test_the_staged_hub_has_the_full_tool_inventory(staged, tmp_path):
    _out, res = staged
    code = """
from hub import memory
from hub.tools import meta_tools
memory.init_db()
rows = meta_tools._visible()
print(len(rows) > 100, sorted(r["name"] for r in rows if "unknown" in (r["risk"], r["policy"], r["egress"], r["domain"])))
"""
    assert _in_bundle(res["bundle"], tmp_path, code) == "True []"


def test_the_installed_doctor_does_not_ask_for_a_source_checkout(staged, tmp_path):
    """The bundle holds a few files under clients/laptop; that must not read as an unconfigured client."""
    _out, res = staged
    code = """
from pathlib import Path
from hub import doctor
print([c.name for c in doctor.check_configs(Path.cwd(), {})] + [c.name for c in doctor.check_node(Path.cwd())
                                                                if c.name == "App dependencies"])
"""
    assert _in_bundle(res["bundle"], tmp_path, code) == "[]"
