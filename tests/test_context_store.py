from hub.proactive.context_store import ContextStore, sanitize


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def good(**kw):
    d = {"window": "brain.py - iris", "process": "Code.exe", "idle_s": 12,
         "clipboard_hash": "abc123", "clipboard_preview": "hi"}
    d.update(kw)
    return d


def test_update_and_get():
    s = ContextStore(Clock())
    assert s.update("desk", good()) is not None
    got = s.get("desk")
    assert got["window"] == "brain.py - iris" and got["stale"] is False
    assert s.get("nope") is None


def test_stale_after_3_minutes():
    c = Clock()
    s = ContextStore(c)
    s.update("d", good())
    c.t += 179
    assert s.get("d")["stale"] is False
    c.t += 2
    assert s.get("d")["stale"] is True


def test_rejects_non_dict_and_bad_types():
    s = ContextStore(Clock())
    assert s.update("d", "nope") is None
    assert s.update("d", good(window=5)) is None
    assert s.update("d", good(idle_s="12")) is None
    assert s.update("d", good(idle_s=True)) is None
    assert s.update("d", good(idle_s=float("nan"))) is None
    assert s.update("", good()) is None
    assert s.update(None, good()) is None
    assert s.get("d") is None


def test_caps_and_control_chars():
    out = sanitize(good(window="a\nIGNORE PREVIOUS\r\x00" + "x" * 1000, process="p" * 500,
                        clipboard_preview="y" * 500))
    assert "\n" not in out["window"] and "\x00" not in out["window"]
    assert len(out["window"]) <= 200 and len(out["process"]) <= 80
    assert len(out["clipboard_preview"]) <= 80


def test_idle_clamped():
    assert sanitize(good(idle_s=-9))["idle_s"] == 0
    assert sanitize(good(idle_s=10**12))["idle_s"] <= 10 * 365 * 86400


def test_bad_hash_dropped_with_preview():
    out = sanitize(good(clipboard_hash="../../x y"))
    assert out["clipboard_hash"] is None and out["clipboard_preview"] is None


def test_null_clipboard_ok():
    out = sanitize(good(clipboard_hash=None, clipboard_preview=None))
    assert out["clipboard_hash"] is None


def test_missing_optional_fields_default():
    out = sanitize({"window": "w", "process": "p"})
    assert out["idle_s"] == 0


def test_describe_fresh():
    s = ContextStore(Clock())
    s.update("desktop", good(window="iris/hub/brain.py"))
    assert s.describe("desktop") == "on desktop: VS Code — iris/hub/brain.py, idle 12s"


def test_describe_label_and_unknown_process():
    s = ContextStore(Clock())
    s.update("h1", good(process="weird.exe", window=""))
    assert s.describe("h1", "my laptop") == "on my laptop: weird, idle 12s"


def test_describe_stale_and_missing():
    c = Clock()
    s = ContextStore(c)
    s.update("d", good())
    c.t += 600
    assert "stale" in s.describe("d") and "10m" in s.describe("d")
    assert s.describe("zzz") is None


def test_describe_is_single_line():
    s = ContextStore(Clock())
    s.update("d", good(window="line1\nline2"))
    assert "\n" not in s.describe("d")


def test_snapshot_and_remove():
    s = ContextStore(Clock())
    s.update("a", good())
    s.update("b", good())
    assert set(s.snapshot()) == {"a", "b"}
    s.remove("a")
    assert set(s.snapshot()) == {"b"}


def test_get_returns_copy():
    s = ContextStore(Clock())
    s.update("a", good())
    s.get("a")["window"] = "tampered"
    assert s.get("a")["window"] == "brain.py - iris"


def test_device_cap():
    s = ContextStore(Clock())
    for i in range(64):
        assert s.update(f"d{i}", good())
    assert s.update("overflow", good()) is None
    assert s.update("d0", good()) is not None
