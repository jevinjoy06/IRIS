"""R2-07 L1: the private-app list the Electron look hotkey checks must match the device agent's and the hub's, so a
window refused on one side is refused on all three."""
import json
from pathlib import Path

from clients.laptop import context_sensor
from hub.tools import screen_context

LIST = Path(__file__).resolve().parent.parent / "clients" / "laptop" / "electron" / "lib" / "private_apps.json"


def test_electron_list_matches_device_agent_and_hub():
    js = json.loads(LIST.read_text(encoding="utf-8"))
    assert js == context_sensor.DEFAULT_PRIVACY_APPS
    assert tuple(js) == screen_context.PRIVATE_APPS


def test_every_listed_app_is_refused_by_both_python_checks():
    for app in json.loads(LIST.read_text(encoding="utf-8")):
        assert context_sensor.is_private_app(f"{app} - window", "x.exe", context_sensor.DEFAULT_PRIVACY_APPS)
        assert screen_context.is_private("x.exe", f"{app} - window")
