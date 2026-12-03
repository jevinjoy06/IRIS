"""The setup window against a REAL hub with authentication on: started by the real hubctl through a throwaway runtime,
then asked what the wizard asks (health checklist, remote access, the owner's name and facts, a pair code). Only a real
hub shows whether the wizard is allowed to ask.

Isolated: temp data, config and profile folders, an OS-chosen port, secrets in memory, no Ollama, no real hub port."""
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "packaging"))

import hubctl  # noqa: E402

DRIVER = ROOT / "clients" / "laptop" / "e2e" / "wizard" / "realhub-driver.mjs"
NODE = shutil.which("node")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert port not in (7865, 7866)
    return port


def isolated_env(base: Path, home: Path, cfg: Path, port: int) -> dict[str, str]:
    # PYTEST_: the hub skips its first-run token (and so authentication) when it thinks a test imported it
    drop = ("IRIS_", "OLLAMA", "HUB_", "TAVILY", "GH_", "GITHUB_", "PYTEST_")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(drop)}
    path = [p for p in env.get("PATH", "").split(os.pathsep) if "ollama" not in p.lower() and "github cli" not in p.lower()]
    user_site = Path(os.environ.get("APPDATA", str(Path.home()))) / "Python"
    for name in ("profile", "roaming", "local", "tmp"):
        (base / name).mkdir(exist_ok=True)
    env.update(
        # an installed app's PC has no Node.js on PATH (the app carries its own): the driver is run by its full path
        PATH=os.pathsep.join(p for p in path if not ("node" in p.lower() and shutil.which("node", path=p))),
        USERPROFILE=str(base / "profile"), HOME=str(base / "profile"), APPDATA=str(base / "roaming"),
        LOCALAPPDATA=str(base / "local"), TEMP=str(base / "tmp"), TMP=str(base / "tmp"), PYTHONUSERBASE=str(user_site),
        IRIS_HOME=str(home), IRIS_CONFIG_DIR=str(cfg), IRIS_ISOLATED="1", HUB_PORT=str(port), DB_PATH="",
        IRIS_SECRETS_BACKEND="memory", PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring",
        # a name that never resolves and is not local: no model call can leave, and nothing may restart a real Ollama
        OLLAMA_BASE_URL="http://ollama.invalid:9/v1", OLLAMA_HOST="ollama.invalid:9",
        IRIS_OLLAMA_HEALTH="0", IRIS_FORBID_OLLAMA="1", IRIS_PROACTIVE="0", IRIS_RESIDENCY_ROUTING="0",
        IRIS_GPU_COURTESY="0", IRIS_GPU_YIELD="0", IRIS_NO_UPDATE="1",
    )
    return env


def run_wizard_against_real_hub(code_root: Path, base: Path) -> dict:
    """Drive the wizard of the code tree `code_root` against a hub from the same tree; stop the hub afterwards."""
    home, cfg = base / "home", base / "cfg"
    home.mkdir(parents=True)
    port = free_port()
    # no token here: the hub generates one at startup, so authentication is on, and nothing in this test reads it
    (home / ".env").write_text(f"HUB_PORT={port}\n", encoding="utf-8")
    subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", "--without-pip", str(home / "runtime" / "venv")],
                   check=True, timeout=120)
    env = isolated_env(base, home, cfg, port)
    try:
        run = subprocess.run([NODE, str(DRIVER), str(code_root / "clients" / "laptop")], env=env, cwd=str(base),
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=240)
    finally:
        stopped = hubctl.stop(home)  # only the verified process this test's own hubctl start recorded
    lines = [ln for ln in run.stdout.splitlines() if ln.startswith("REALHUB ")]
    assert lines, f"the driver gave no answer (exit {run.returncode}): {run.stderr[-3000:]}"
    assert stopped["running"] is False, stopped
    return {**json.loads(lines[-1][8:]), "port": port}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_setup_wizard_can_finish_against_a_real_hub_with_auth_on(tmp_path):
    out = run_wizard_against_real_hub(ROOT, tmp_path)
    assert out["finish"]["ok"], out["finish"]
    assert out["anonymous"] == 401, "the hub must have authentication on for this test to mean anything"
    for call in ("checklist", "reach", "reachOff", "name", "facts", "pair", "pairCheck"):
        assert out[call]["ok"], (call, out[call])
    assert out["pair"] == {"ok": True, "words": 6, "codeShape": True}
    assert out["facts"]["body"]["saved"] == 1, out["facts"]
    assert out["mainApp"] == {"status": 200}, "the app opened after setup signs in the same way"
    assert out["pairCheck"]["status"] == "waiting"
    steps = out["checklist"]["body"]["steps"]
    assert {"system", "models"} <= set(steps)
    # Continue is blocked by a FAIL row. Here only the missing Ollama and models may be one: anything else would stop a
    # fresh install from ever passing.
    blocking = [(step, r["name"]) for step, rows in steps.items() if step != "other" for r in rows if r["status"] == "FAIL"]
    assert all(name.startswith(("Ollama", "Model")) for _, name in blocking), blocking
    # the owner's token stays in the hub's data folder: nothing in the roaming config
    assert (out["config"]["role"], out["config"]["hub_token"], out["config"]["onboarded"]) == ("hub", "", True)
    assert not any(k in json.dumps(out["config"]) for k in ("refresh_token", "access_token", "iat1."))


@pytest.mark.parametrize("env,asked", [({"IRIS_ENV": "production"}, False), ({"IRIS_ENV": "staging"}, False), ({}, True)])
def test_an_installed_hub_is_not_failed_for_lacking_node(tmp_path, monkeypatch, env, asked):
    from hub import doctor

    real = shutil.which
    monkeypatch.setattr(doctor.shutil, "which", lambda name, *a, **k: None if name == "node" else real(name, *a, **k))
    monkeypatch.setattr(doctor, "check_ollama", lambda root, e: ([], None))
    names = [r.name for r in doctor.run_checks(tmp_path, env={**env, "HUB_PORT": str(free_port())}, role="hub")]
    assert ("Node.js" in names) is asked
