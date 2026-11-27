"""R2-07 L2: screen_explain. Fake vision model; images stay in RAM; private apps refused; owner-initiated only."""
import asyncio
import json
import os
import sqlite3
import tempfile
from types import SimpleNamespace

import pytest

from hub import memory
from hub.agent import risk
from hub.connectors import egress
from hub.privacy import inventory
from hub.tools import registry
from hub.tools import screen_context as sc

IMG = "QUJD" * 50          # fake base64 payload


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def vision(monkeypatch, temp_db):
    seen = []
    clock = {"t": 1000.0}

    async def chat(role, messages, **kw):
        seen.append((role, messages))
        return SimpleNamespace(content="This is a Python traceback: a KeyError on line 3.", model="fake-vl")
    monkeypatch.setattr(sc, "CHAT", chat)
    monkeypatch.setattr(sc, "HAS_VISION", lambda role: True)
    monkeypatch.setattr(sc, "NOW", lambda: clock["t"])
    sc.clear()
    yield SimpleNamespace(seen=seen, clock=clock)
    sc.clear()


def test_explains_the_fresh_capture_and_drops_the_image(vision):
    assert sc.submit_frame("laptop", IMG, "Code.exe", "main.py - VS Code")["ok"]
    out = run(sc.run("screen_explain", {"question": "what does this error mean?"}, "laptop"))
    assert out["ok"] and "KeyError" in out["explanation"] and out["kept"] is False
    assert out["untrusted"] and out["untrusted_source"] == "private"
    role, msgs = vision.seen[0]
    assert role == "vision" and msgs[0]["images"] == [IMG] and "what does this error mean" in msgs[0]["content"]
    assert "laptop" not in sc._frames                                  # dropped after use
    again = run(sc.run("screen_explain", {}, "laptop"))
    assert again["ok"] is False and "Ctrl+Shift+L" in again["error"]    # nothing left to look at


def test_keep_holds_the_frame_in_memory_only_for_follow_ups(vision):
    sc.submit_frame("laptop", IMG, "Code.exe", "main.py")
    assert run(sc.run("screen_explain", {"keep": True}, "laptop"))["kept"] is True
    assert run(sc.run("screen_explain", {"question": "and the second line?"}, "laptop"))["ok"]
    vision.clock["t"] += sc.KEEP_TTL_S + 1
    sc.submit_frame("laptop", IMG, "Code.exe", "main.py")
    assert run(sc.run("screen_explain", {}, "laptop"))["ok"]


def test_stale_frames_expire(vision):
    sc.submit_frame("laptop", IMG, "Code.exe", "x")
    vision.clock["t"] += sc.TTL_S + 1
    assert run(sc.run("screen_explain", {}, "laptop"))["ok"] is False and vision.seen == []


@pytest.mark.parametrize("app,window", [("1Password.exe", "Vault"), ("chrome.exe", "Chase Online Banking - Chrome"),
                                        ("Code.exe", "PayPal sandbox notes")])
def test_denylisted_app_is_refused_and_never_sent_to_the_model(vision, app, window):
    r = sc.submit_frame("laptop", IMG, app, window)
    assert r["ok"] is False and r["private"] is True
    assert run(sc.run("screen_explain", {}, "laptop"))["ok"] is False
    assert vision.seen == [] and "laptop" not in sc._frames


def test_window_changed_to_private_after_capture_is_rechecked_at_explain(vision):
    sc.submit_frame("laptop", IMG, "Code.exe", "fine")
    sc._frames["laptop"]["window"] = "Bitwarden"
    out = run(sc.run("screen_explain", {}, "laptop"))
    assert out["ok"] is False and out.get("private") and vision.seen == []


def test_only_the_capturing_device_can_ask(vision):
    sc.submit_frame("laptop", IMG, "Code.exe", "x")
    assert run(sc.run("screen_explain", {}, "desktop"))["ok"] is False
    assert run(sc.run("screen_explain", {}, None))["ok"] is False        # scheduled / proactive: no origin device
    assert "laptop" in sc._frames and vision.seen == []


def test_bad_frames_are_rejected(vision):
    assert not sc.submit_frame("laptop", "", "a", "b")["ok"]
    assert not sc.submit_frame("laptop", "x" * (sc.MAX_IMAGE_B64 + 1), "a", "b")["ok"]
    assert not sc.submit_frame("", IMG, "a", "b")["ok"]
    for i in range(10):
        sc.submit_frame(f"d{i}", IMG, "a", "b")
    assert len(sc._frames) <= sc.MAX_DEVICES


def test_no_vision_role_or_vision_failure_is_a_clean_error(vision, monkeypatch):
    sc.submit_frame("laptop", IMG, "Code.exe", "x")
    monkeypatch.setattr(sc, "HAS_VISION", lambda role: False)
    assert "vision role" in run(sc.run("screen_explain", {}, "laptop"))["error"]
    monkeypatch.setattr(sc, "HAS_VISION", lambda role: True)

    async def boom(*a, **k):
        raise RuntimeError("gpu on fire")
    monkeypatch.setattr(sc, "CHAT", boom)
    out = run(sc.run("screen_explain", {}, "laptop"))
    assert out["ok"] is False and "gpu" not in out["error"] and "laptop" not in sc._frames


def test_image_is_never_written_to_disk_or_memory_facts(vision, monkeypatch, tmp_path):
    opened = []
    real_open = open

    def spy(file, mode="r", *a, **k):
        if any(c in str(mode) for c in "wax+"):
            opened.append(str(file))
        return real_open(file, mode, *a, **k)
    monkeypatch.setattr("builtins.open", spy)
    tmp_before = set(os.listdir(tempfile.gettempdir()))
    facts_before = len(memory.recall("") or []) if hasattr(memory, "recall") else 0
    sc.submit_frame("laptop", IMG, "Code.exe", "x")
    run(sc.run("screen_explain", {"keep": True}, "laptop"))
    assert not [p for p in opened if not p.endswith((".db", ".db-journal", ".db-wal", ".log"))]
    new = set(os.listdir(tempfile.gettempdir())) - tmp_before
    assert not [n for n in new if n.lower().endswith((".png", ".jpg", ".jpeg", ".bmp", ".b64"))]
    conn = memory._connect()
    try:
        dump = " ".join(str(tuple(r)) for t in ("facts", "turns", "activity")
                        for r in conn.execute(f"SELECT * FROM {t}"))
    finally:
        conn.close()
    assert IMG not in dump and facts_before >= 0


def test_screen_events_hold_metadata_only(vision):
    sc.submit_frame("laptop", IMG, "Code.exe", "secret document title")
    run(sc.run("screen_explain", {"keep": True}, "laptop"))
    sc.submit_frame("laptop", IMG, "1Password.exe", "Vault")
    rows = inventory.screen_log()
    assert [r["outcome"] for r in rows] == ["refused_private", "explained"]
    assert rows[0]["app"] == "" and rows[1]["app"] == "Code.exe" and rows[1]["kept"] is True
    flat = json.dumps(rows)
    assert "secret document title" not in flat and "KeyError" not in flat and IMG not in flat
    stores = {s["store"]: s for s in inventory.stores()}
    assert stores["screen_events"]["rows"] == 2 and "screen_events" in inventory.OWNER_TABLES


def test_policy_registration_and_unattended_block(vision):
    assert "screen_explain" in {d["function"]["name"] for d in registry.TOOL_DEFINITIONS}
    assert risk.policy_class("screen_explain") is not None
    for kw in ({"autonomous": True}, {"tainted": True, "taint_level": "strict"}, {"tainted": True, "taint_level": "low"}):
        assert risk.extra_gate("screen_explain", {}, allow_autonomous_exec=False,
                               **{"autonomous": False, "tainted": False, **kw}) is not None
    assert egress.BUILTIN_EGRESS["screen_explain"] == "local"


def test_dispatch_without_origin_device_refuses(vision):
    sc.submit_frame("laptop", IMG, "Code.exe", "x")
    out = json.loads(run(registry.async_dispatch("screen_explain", {}, None, None)))
    assert out["ok"] is False and "laptop" in sc._frames
