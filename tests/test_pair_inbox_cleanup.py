"""The pairing file fetched from the Tailscale inbox holds the hub token: it must not stay in the temp folder when setup
refuses it or stops part way."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("ending", ["pass", "raise SystemExit(2)", "raise RuntimeError('setup failed')"])
def test_pairing_file_does_not_outlive_the_process(tmp_path, ending):
    """The inbox copy holds the hub token. Whatever happens after it was found, it is gone when the process ends."""
    base = tmp_path / "t"
    base.mkdir()
    code = ("import json, subprocess, sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, 'scripts')\n"
            "import pair\n"
            "pair.tailscale_exe = lambda: 'ts'\n"
            "def run(cmd, timeout=30.0):\n"
            "    (Path(cmd[-1]) / 'iris-pair.json').write_text(json.dumps({'token': 'secret'}))\n"
            "    return subprocess.CompletedProcess(cmd, 0, '', '')\n"
            "pair._run = run\n"
            "pair.load_pair_file = lambda f, now=None: {'_created': 0}\n"
            "found, _ = pair.find_pair_files()\n"
            "assert len(found) == 1 and found[0][0].is_file()\n"
            f"{ending}\n")
    env = dict(os.environ, TEMP=str(base), TMP=str(base), TMPDIR=str(base))
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
                       stdin=subprocess.DEVNULL)
    assert "AssertionError" not in r.stderr, r.stderr
    assert os.listdir(base) == [], r.stderr
