"""scripts/ensure-deps.mjs --check: detects missing/stale dependencies (needs node)."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ensure-deps.mjs"
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")


def _mod(app, name, version):
    d = app / "node_modules" / Path(*name.split("/"))
    d.mkdir(parents=True, exist_ok=True)
    (d / "package.json").write_text(json.dumps({"name": name, "version": version}), encoding="utf-8")


def _check(app):
    return subprocess.run(["node", str(SCRIPT), "--check", str(app)], capture_output=True, text=True, timeout=30)


@pytest.fixture
def app(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({
        "dependencies": {"a": "^1.2.0", "@scope/b": "~2.0.1"}, "devDependencies": {"c": "^0.3.0"}}), encoding="utf-8")
    return tmp_path


def test_node_modules_present_but_new_dep_missing(app):
    _mod(app, "a", "1.3.0")
    _mod(app, "c", "0.3.4")  # node_modules exists, @scope/b was added to package.json later
    r = _check(app)
    assert r.returncode == 1 and "@scope/b is missing" in r.stdout


def test_all_satisfied(app):
    _mod(app, "a", "1.9.9")
    _mod(app, "@scope/b", "2.0.5")
    _mod(app, "c", "0.3.0")
    assert _check(app).returncode == 0


@pytest.mark.parametrize("name,ver", [("a", "2.0.0"), ("@scope/b", "2.1.0"), ("c", "0.4.0")])
def test_version_out_of_range(app, name, ver):
    for n, v in (("a", "1.3.0"), ("@scope/b", "2.0.5"), ("c", "0.3.1")):
        _mod(app, n, ver if n == name else v)
    r = _check(app)
    assert r.returncode == 1 and "does not satisfy" in r.stdout
