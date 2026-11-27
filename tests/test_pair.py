"""scripts/pair.py + setup.py pairing flow (hardened): fake tailscale CLI, temp dirs, no real tailscale."""
import copy
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import pair  # noqa: E402

TOKEN = "PAIRSECRET" + "z" * 40
CODE = "482913"
STATUS = {
    "Self": {"HostName": "laptop", "UserID": 7, "DNSName": "laptop.tail1234.ts.net.", "TailscaleIPs": ["100.64.0.2"]},
    "Peer": {
        "a": {"HostName": "desktop", "UserID": 7, "DNSName": "desktop.tail1234.ts.net.", "TailscaleIPs": ["100.101.102.50", "fd7a:115c:a1e0::1"], "Online": True},
        "b": {"HostName": "phone", "UserID": 7, "DNSName": "phone.tail1234.ts.net.", "TailscaleIPs": ["100.64.0.3"], "Online": False},
        "c": {"HostName": "friend-pc", "UserID": 99, "DNSName": "friend-pc.tail1234.ts.net.", "TailscaleIPs": ["100.64.0.9"], "Online": True},
    },
}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("IRIS_NO_TAILSCALE", raising=False)
    for k in ("HUB_HOST", "HUB_PORT", "IRIS_TOKEN"):
        monkeypatch.delenv(k, raising=False)


def hub_root(tmp_path, host=None, token=TOKEN):
    (tmp_path / "hub").mkdir()
    lines = [f"IRIS_TOKEN={token}"] + ([f"HUB_HOST={host}"] if host else [])
    (tmp_path / "hub" / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return tmp_path


def status_as_desktop():
    st = copy.deepcopy(STATUS)
    st["Self"], st["Peer"]["a"] = st["Peer"]["a"], st["Self"]
    st["Peer"]["a"]["Online"] = True
    return st


def make(created=None, ttl=30, hub_url="ws://100.101.102.50:7865/ws", name="desktop", code=CODE, token=TOKEN):
    created = created or dt.datetime.now(dt.timezone.utc)
    d = {"version": 2, "hub_url": hub_url, "token": token, "hub_device_name": name,
         "created_at": pair._iso(created), "expires_at": pair._iso(created + dt.timedelta(minutes=ttl)),
         "token_fp": pair.token_fingerprint(token)}
    d["mac"] = pair.make_mac(d, code)
    return d


def write(path, **kw):
    path.write_text(json.dumps(make(**kw)), encoding="utf-8")
    return path


def verify(data, code=CODE, status=STATUS):
    return pair.verify_pairing(pair.load_pair_file(_tmp(data)), status, code)


def _tmp(data, _c=[0]):
    import tempfile
    _c[0] += 1
    p = Path(tempfile.mkdtemp()) / f"iris-pair{_c[0]}.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


# --- picking the machine ------------------------------------------------------------

def test_pick_only_own_machines():
    assert pair.peer_name(pair.pick_peer(STATUS_AS_LAPTOP_ONLY_DESKTOP(), None)) == "laptop"
    st = status_as_desktop()
    # friend-pc (other user) is online but never offered
    assert pair.peer_name(pair.pick_peer(st, None)) == "laptop"
    with pytest.raises(pair.PairError):
        pair.pick_peer(st, "friend-pc")


def STATUS_AS_LAPTOP_ONLY_DESKTOP():
    st = status_as_desktop()
    st["Peer"].pop("c")
    return st


def test_pick_several_online_asks_or_fails():
    st = status_as_desktop()
    st["Peer"]["b"]["Online"] = True
    with pytest.raises(pair.PairError, match="pass one"):
        pair.pick_peer(st, None, interactive=False)
    assert pair.peer_name(pair.pick_peer(st, None, ask=lambda _: "2", interactive=True)) in ("laptop", "phone")


# --- payload / sending ----------------------------------------------------------------

def test_payload_derives_tailscale_ip_binds_code_and_warns_on_loopback(tmp_path):
    payload, warn = pair.build_payload(hub_root(tmp_path), status_as_desktop(), code=CODE)
    assert payload["hub_url"] == "ws://100.101.102.50:7865/ws" and payload["token"] == TOKEN and warn and "HUB_HOST" in warn
    assert payload["mac"] == pair.make_mac(payload, CODE) != pair.make_mac(payload, "000000")
    assert TOKEN not in payload["token_fp"]


def test_payload_requires_strong_token(tmp_path):
    with pytest.raises(pair.PairError):
        pair.build_payload(hub_root(tmp_path, token="short"), status_as_desktop(), code=CODE)


def test_main_sends_deletes_prints_code_not_token(tmp_path, monkeypatch, capsys):
    sent = {}

    def fake_send(path, machine):
        sent.update(machine=machine, path=Path(path), data=json.loads(Path(path).read_text(encoding="utf-8")))
    monkeypatch.setattr(pair, "ROOT", hub_root(tmp_path))
    monkeypatch.setattr(pair, "tailscale_status", status_as_desktop)
    monkeypatch.setattr(pair, "send", fake_send)
    assert pair.main([]) == 0
    out = capsys.readouterr()
    assert sent["machine"] == "laptop" and not sent["path"].exists()
    m = pair.re.search(r"Pairing code: (\d{6})", out.out)
    assert m and sent["data"]["mac"] == pair.make_mac(sent["data"], m.group(1))
    assert TOKEN not in out.out + out.err


def test_send_invokes_tailscale_file_cp(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(pair, "tailscale_exe", lambda: "ts")
    monkeypatch.setattr(pair, "_run", lambda cmd, timeout=30.0: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    pair.send(tmp_path / "iris-pair.json", "laptop")
    assert calls[0][:3] == ["ts", "file", "cp"] and calls[0][-1] == "laptop:"


# --- verification (the security properties) -----------------------------------------------

def test_good_file_verifies_and_matches_sender_host():
    assert verify(make()) is True


def test_wrong_code_rejected_without_leaking():
    with pytest.raises(pair.PairError, match="code does not match") as e:
        verify(make(), code="111111")
    assert TOKEN not in str(e.value)


def test_tampered_hub_url_breaks_mac():
    d = make()
    d["hub_url"] = "ws://100.64.0.9:7865/ws"  # attacker swaps the destination, keeps the old mac
    with pytest.raises(pair.PairError, match="code does not match"):
        verify(d)


def test_expired_rejected():
    with pytest.raises(pair.PairError, match="expired"):
        verify(make(created=dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)))


def test_future_dated_rejected_but_small_skew_ok():
    now = dt.datetime.now(dt.timezone.utc)
    with pytest.raises(pair.PairError, match="future"):
        verify(make(created=now + dt.timedelta(minutes=10)))
    assert verify(make(created=now + dt.timedelta(seconds=30)))


def test_overlong_ttl_rejected():
    with pytest.raises(pair.PairError, match="lifetime"):
        verify(make(ttl=24 * 60))


@pytest.mark.parametrize("url", [
    "ws://localhost:7865/ws", "ws://127.0.0.1:7865/ws", "ws://[::1]:7865/ws",
    "ws://8.8.8.8:7865/ws", "ws://evil.example.com:7865/ws", "ws://192.168.1.50:7865/ws",
])
def test_non_tailscale_or_loopback_host_rejected(url):
    with pytest.raises(pair.PairError, match="not a Tailscale address"):
        verify(make(hub_url=url))


def test_magicdns_name_in_status_accepted():
    assert verify(make(hub_url="ws://desktop.tail1234.ts.net:7865/ws")) is True


def test_sender_not_own_machine_rejected():
    with pytest.raises(pair.PairError, match="not one of your own"):
        verify(make(name="friend-pc", hub_url="ws://100.64.0.9:7865/ws"))  # other user's machine
    with pytest.raises(pair.PairError, match="not one of your own"):
        verify(make(name="ghost"))


def test_host_not_senders_own_address_returns_false():
    # valid tailscale IP of the user's OTHER machine (phone) while claiming to be desktop
    assert verify(make(hub_url="ws://100.64.0.3:7865/ws")) is False


# --- inbox-only search -----------------------------------------------------------------------

def test_find_reads_only_the_tailscale_inbox(tmp_path, monkeypatch):
    dl, cwd = tmp_path / "dl", tmp_path / "cwd"
    dl.mkdir()
    cwd.mkdir()
    monkeypatch.setenv("IRIS_DOWNLOADS", str(dl))
    monkeypatch.chdir(cwd)
    write(dl / "iris-pair.json")      # planted
    write(cwd / "iris-pair.json")     # planted
    monkeypatch.setattr(pair, "tailscale_exe", lambda: "ts")

    def fake_run(cmd, timeout=30.0):  # empty inbox
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(pair, "_run", fake_run)
    found, _ = pair.find_pair_files()
    assert found == []


def test_inbox_file_found_and_unrelated_files_returned(tmp_path, monkeypatch):
    dl = tmp_path / "dl"
    dl.mkdir()
    monkeypatch.setenv("IRIS_DOWNLOADS", str(dl))
    monkeypatch.setattr(pair, "tailscale_exe", lambda: "ts")

    def fake_run(cmd, timeout=30.0):
        dest = Path(cmd[-1])
        write(dest / "iris-pair.json")
        (dest / "holiday.jpg").write_bytes(b"x")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(pair, "_run", fake_run)
    found, _ = pair.find_pair_files()
    assert len(found) == 1 and (dl / "holiday.jpg").exists()
    pair.cleanup_inbox_copies(found)
    assert not found[0][0].parent.exists()


def test_no_tailscale_means_no_search(monkeypatch):
    monkeypatch.setenv("IRIS_NO_TAILSCALE", "1")
    found, notes = pair.find_pair_files()
    assert found == [] and "--token-file" in notes[0]


# --- setup.py end to end (fake tailscale on PATH) -----------------------------------------------

FAKE_TS = '''\
import json, os, shutil, sys
a = sys.argv[1:]
if a[:2] == ["status", "--json"]:
    print(open(os.environ["FAKE_TS_STATUS"], encoding="utf-8").read())
elif a[:2] == ["file", "get"]:
    inbox = os.environ.get("FAKE_TS_INBOX")
    if inbox and os.path.isdir(inbox):
        for n in os.listdir(inbox):
            shutil.move(os.path.join(inbox, n), os.path.join(a[-1], n))
else:
    sys.exit(1)
'''


@pytest.fixture
def lab(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "fake_ts.py").write_text(FAKE_TS, encoding="utf-8")
    if os.name == "nt":
        (bindir / "tailscale.cmd").write_text(f'@"{sys.executable}" "%~dp0fake_ts.py" %*\r\n', encoding="utf-8")
    else:
        exe = bindir / "tailscale"
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/fake_ts.py" "$@"\n', encoding="utf-8")
        exe.chmod(0o755)
    status = tmp_path / "status.json"
    status.write_text(json.dumps(STATUS), encoding="utf-8")
    inbox, dl, work, root = (tmp_path / n for n in ("inbox", "dl", "work", "repo"))
    for d in (inbox, dl, work):
        d.mkdir()
    for rel in ("hub/.env.template", "hub/models.json", "clients/laptop/config.json.template", "voice/config.json.template"):
        t = root / rel
        t.parent.mkdir(parents=True, exist_ok=True)
        t.write_bytes((REPO / rel).read_bytes())
    env = dict(os.environ, IRIS_ROOT=str(root), NO_COLOR="1", IRIS_DOWNLOADS=str(dl), FAKE_TS_STATUS=str(status),
               FAKE_TS_INBOX=str(inbox), PATH=str(bindir) + os.pathsep + os.environ["PATH"])
    env.pop("IRIS_NO_TAILSCALE", None)

    def run(*args):
        return subprocess.run([sys.executable, str(REPO / "scripts" / "setup.py"), "--skip-models", "--skip-npm", "--skip-pip",
                               "--skip-doctor", *args], capture_output=True, text=True, env=env, cwd=work, timeout=120, input="")
    return type("Lab", (), {"run": staticmethod(run), "inbox": inbox, "dl": dl, "work": work, "root": root})


def laptop_cfg(lab):
    p = lab.root / "clients/laptop/config.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def test_e2e_inbox_file_with_code_pairs_and_is_deleted(lab):
    write(lab.inbox / "iris-pair.json")
    r = lab.run("--client-only", "--yes", "--pair-code", CODE)
    assert r.returncode == 0, r.stdout + r.stderr
    cfg = laptop_cfg(lab)
    assert cfg["hub_url"] == "ws://100.101.102.50:7865/ws" and cfg["hub_token"] == TOKEN
    assert TOKEN not in r.stdout + r.stderr
    assert not list(lab.inbox.iterdir())


def test_e2e_planted_file_in_downloads_or_cwd_is_ignored(lab):
    write(lab.dl / "iris-pair.json")
    write(lab.work / "iris-pair.json", hub_url="ws://8.8.8.8:7865/ws")
    r = lab.run("--client-only", "--yes", "--pair-code", CODE)
    assert r.returncode == 2 and "no pairing file found" in r.stdout
    assert laptop_cfg(lab) is None


def test_e2e_wrong_code_rejected(lab):
    write(lab.inbox / "iris-pair.json")
    r = lab.run("--client-only", "--yes", "--pair-code", "000000")
    assert r.returncode == 2 and "code does not match" in r.stdout and TOKEN not in r.stdout + r.stderr
    assert laptop_cfg(lab) is None


def test_e2e_code_required_when_not_interactive(lab):
    write(lab.inbox / "iris-pair.json")
    r = lab.run("--client-only", "--yes")
    assert r.returncode == 2 and "--pair-code" in r.stdout and laptop_cfg(lab) is None


def test_e2e_non_tailscale_host_and_stranger_rejected(lab):
    write(lab.inbox / "iris-pair.json", hub_url="ws://evil.example.com:7865/ws")
    r = lab.run("--client-only", "--yes", "--pair-code", CODE)
    assert r.returncode == 2 and "not a Tailscale address" in r.stdout and laptop_cfg(lab) is None
    write(lab.inbox / "iris-pair.json", name="friend-pc", hub_url="ws://100.64.0.9:7865/ws")
    r = lab.run("--client-only", "--yes", "--pair-code", CODE)
    assert r.returncode == 2 and "not one of your own" in r.stdout and laptop_cfg(lab) is None


def test_e2e_sender_mismatch_host_never_auto_accepted_with_yes(lab):
    write(lab.inbox / "iris-pair.json", hub_url="ws://100.64.0.3:7865/ws")  # phone's IP, claims desktop
    r = lab.run("--client-only", "--yes", "--pair-code", CODE)
    assert r.returncode == 2 and "refusing to auto-accept" in r.stdout and laptop_cfg(lab) is None


def test_e2e_token_file_pairing_json_still_needs_code(lab):
    f = write(lab.work / "my-pair.json")
    assert lab.run("--client-only", "--yes", "--token-file", str(f), "--pair-code", "111111").returncode == 2
    r = lab.run("--client-only", "--yes", "--token-file", str(f), "--pair-code", CODE)
    assert r.returncode == 0, r.stdout + r.stderr
    assert laptop_cfg(lab)["hub_token"] == TOKEN


def test_e2e_plain_token_file_and_explicit_flags_still_work(lab):
    tf = lab.work / "tok.txt"
    tf.write_text(TOKEN + "\n", encoding="utf-8")
    r = lab.run("--hub-url", "100.64.0.9", "--token-file", str(tf))
    assert r.returncode == 0, r.stdout + r.stderr
    assert laptop_cfg(lab)["hub_token"] == TOKEN
