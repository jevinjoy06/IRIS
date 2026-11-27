"""Pure UI logic (clients/laptop/src/lib/models.js) checked under node. Skipped without node."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

LAPTOP = Path(__file__).resolve().parent.parent / "clients" / "laptop"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

REAL_PAYLOAD = {
    "roles": {"fast": ["qwen3:4b-instruct", "qwen2.5:7b"], "agent": ["gpt-oss:20b"], "vision": [], "zeta": ["x"]},
    "installed": ["qwen3:4b-instruct", "gpt-oss:20b"],
    "loaded": [{"name": "qwen3:4b-instruct", "vram": 3900000000, "expires_at": "2030-01-01T00:00:00Z"}],
    "ok": True,
}


def _node(expr_json_payload, fn):
    script = (
        "import('./src/lib/models.js').then(m=>{const p=JSON.parse(process.argv[1]);"
        f"console.log(JSON.stringify({fn}))}})"
    )
    out = subprocess.run(["node", "-e", script, json.dumps(expr_json_payload)], cwd=LAPTOP,
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_real_models_shape_maps_roles_primary_fallbacks_status():
    r = _node(REAL_PAYLOAD, "m.normalize(p)")
    assert [x["role"] for x in r["roles"]] == ["fast", "agent", "vision", "zeta"]
    fast = r["roles"][0]
    assert fast["primary"] == "qwen3:4b-instruct" and fast["fallbacks"] == ["qwen2.5:7b"]
    assert fast["chain"][0]["loaded"]["vram"] == 3900000000 and fast["chain"][0]["installed"] is True
    assert fast["chain"][1]["loaded"] is None and fast["chain"][1]["installed"] is False
    assert r["roles"][2]["primary"] is None and r["roles"][2]["chain"] == []
    assert r["reachable"] is True


@pytest.mark.parametrize("payload", [None, [], "x", {}, {"roles": []}, {"roles": {"fast": 5}}])
def test_normalize_tolerates_garbage(payload):
    r = _node(payload, "m.normalize(p)")
    assert r is None or r["roles"] == [] or r["roles"][0]["chain"] == []


def test_ollama_down_is_flagged():
    r = _node({"roles": {"fast": ["a"]}, "installed": [], "loaded": [], "ok": False, "error": "refused"}, "m.normalize(p)")
    assert r["reachable"] is False and r["error"] == "refused"


def test_empty_code_role_inherits_agent_chain():
    r = _node({"roles": {"agent": ["gpt-oss:20b"], "code": []}, "installed": ["gpt-oss:20b"], "loaded": [], "ok": True}, "m.normalize(p)")
    code = [x for x in r["roles"] if x["role"] == "code"][0]
    assert code["inherited"] is True and code["primary"] == "gpt-oss:20b"


def test_fmt_vram():
    assert _node(None, "[m.fmtVram(3900000000), m.fmtVram(0), m.fmtVram(null), m.fmtVram(5e8)]") == ["3.6 GB", None, None, "477 MB"]
