"""R2-09 D1 device health collector: recorded outputs, fake runner, no real commands."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "clients" / "laptop"))
import sys_health as H  # noqa: E402

BATTERY_XML = """<?xml version="1.0" encoding="UTF-8"?>
<BatteryReport xmlns="http://schemas.microsoft.com/battery/2012">
 <Batteries><Battery><Id>X</Id><Manufacturer>ACME</Manufacturer>
  <DesignCapacity>50000</DesignCapacity><FullChargeCapacity>40000</FullChargeCapacity><CycleCount>212</CycleCount>
 </Battery></Batteries></BatteryReport>"""

DISKS = json.dumps([{"FriendlyName": "NVMe A", "HealthStatus": "Healthy", "OperationalStatus": "OK",
                     "MediaType": "SSD", "Size": 512110190592}])
TS = json.dumps({"BackendState": "Running", "Self": {"Online": True, "HostName": "box"},
                 "Peer": {"a": {"Online": True}, "b": {"Online": False}, "c": {"Online": True}}})


class FakeRun:
    def __init__(self, table):
        self.table, self.calls = table, []

    def __call__(self, argv, env, timeout):
        self.calls.append((list(argv), env, timeout))
        for key, val in self.table.items():
            if key in argv[0] or key in " ".join(argv):
                if isinstance(val, Exception):
                    raise val
                return val
        return (1, "", "not found")


def _run(tmp_path, battery=BATTERY_XML):
    def powercfg(argv, env, timeout):
        out = Path(argv[argv.index("/output") + 1])
        out.write_text(battery, encoding="utf-8")
        return (0, "", "")

    def fake(argv, env, timeout):
        if argv[0] == "powercfg":
            return powercfg(argv, env, timeout)
        if argv[0] == "powershell":
            return (0, DISKS, "")
        if argv[0] == "tailscale":
            return (0, TS, "")
        return (1, "", "nope")
    return fake


def test_argv_table_is_fixed_and_shell_free():
    for name, argv in H.ARGV.items():
        assert isinstance(argv, tuple) and all(isinstance(a, str) for a in argv), name
        assert argv[0] in ("powercfg", "powershell", "tailscale")


def test_battery_parse_wear():
    b = H.parse_battery(BATTERY_XML)
    assert b == {"design_mwh": 50000, "full_mwh": 40000, "health_pct": 80.0, "cycles": 212}


def test_battery_parse_bad_xml_and_xxe_safe():
    assert H.parse_battery("<not xml") is None
    assert H.parse_battery('<!DOCTYPE x [<!ENTITY a SYSTEM "file:///etc/passwd">]><x>&a;</x>') is None


def test_disks_and_tailscale_parse():
    d = H.parse_disks(DISKS)
    assert d == [{"name": "NVMe A", "health": "Healthy", "status": "OK", "media": "SSD", "size_gb": 476.9}]
    assert H.parse_disks(json.dumps({"FriendlyName": "solo"}))[0]["name"] == "solo"  # PS emits an object for one disk
    assert H.parse_disks("garbage") == []
    assert H.parse_tailscale(TS) == {"state": "Running", "self_online": True, "peers_online": 2, "peers_total": 3}
    assert H.parse_tailscale("") is None


def test_collect_full_report(tmp_path):
    rep = H.collect(run=_run(tmp_path), reboot_pending=lambda: True, free=lambda p: (100 * 2**30, 400 * 2**30),
                    platform="win32", tmp_dir=tmp_path)
    assert rep["ok"] is True
    assert rep["battery"]["health_pct"] == 80.0
    assert rep["disks"][0]["health"] == "Healthy"
    assert rep["disk_free"] == {"free_gb": 100.0, "total_gb": 400.0, "free_pct": 25.0}
    assert rep["reboot_pending"] is True
    assert rep["tailscale"]["peers_online"] == 2
    assert rep["errors"] == {}
    assert list(tmp_path.iterdir()) == []  # temp battery report removed


def test_collector_failures_are_isolated(tmp_path):
    def run(argv, env, timeout):
        if argv[0] == "tailscale":
            raise FileNotFoundError("tailscale")
        if argv[0] == "powershell":
            return (0, DISKS, "")
        return (1, "", "no battery")
    rep = H.collect(run=run, reboot_pending=lambda: False, free=lambda p: (1, 2), platform="win32", tmp_dir=tmp_path)
    assert rep["battery"] is None and "battery" in rep["errors"]
    assert rep["tailscale"] is None and "tailscale" in rep["errors"]
    assert rep["disks"] and rep["reboot_pending"] is False


def test_non_windows_skips_windows_only_collectors(tmp_path):
    fr = FakeRun({})
    rep = H.collect(run=fr, free=lambda p: (1, 2), platform="linux", tmp_dir=tmp_path)
    assert all(c[0][0] == "tailscale" for c in fr.calls)
    assert rep["battery"] is None and rep["disks"] == [] and rep["reboot_pending"] is None


def test_subprocess_gets_explicit_minimal_env(tmp_path, monkeypatch):
    monkeypatch.setenv("IRIS_SECRET_TOKEN", "leak-me")
    fr = FakeRun({"tailscale": (0, TS, "")})
    H.collect(run=fr, free=lambda p: (1, 2), platform="linux", tmp_dir=tmp_path)
    env = fr.calls[0][1]
    assert isinstance(env, dict) and "IRIS_SECRET_TOKEN" not in env and "PATH" in env


def test_report_is_json_serialisable_and_bounded(tmp_path):
    rep = H.collect(run=_run(tmp_path), reboot_pending=lambda: False, free=lambda p: (1, 2),
                    platform="win32", tmp_dir=tmp_path)
    assert len(json.dumps(rep)) < 4000


class _WS:
    def __init__(self):
        self.sent = []

    async def send(self, data):
        self.sent.append(json.loads(data))


def test_agent_health_report_action(monkeypatch):
    import asyncio

    import agent
    monkeypatch.setattr(agent.sys_health, "collect", lambda: {"ok": True, "battery": None})
    ws = _WS()
    asyncio.run(agent.handle_message(ws, json.dumps({"type": "health_report", "request_id": "r1"})))
    assert ws.sent == [{"ok": True, "battery": None, "type": "exec_result", "request_id": "r1"}]
    asyncio.run(agent.handle_message(ws, json.dumps({"type": "health_report"})))  # malformed: ignored
    assert len(ws.sent) == 1
