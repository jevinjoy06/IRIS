from pathlib import Path

HUB_MAIN = Path(__file__).resolve().parents[1] / "hub" / "__main__.py"


def test_hub_host_default_is_loopback_not_wildcard():
    # The bind decision lives in hub.net_bind (importing hub.__main__ would start uvicorn): with no HUB_HOST the
    # hub listens on loopback only, never a wildcard; __main__ must route through it and never name a wildcard.
    from hub import net_bind

    bind = net_bind.compute_bind_set({"IRIS_REMOTE_ACCESS": "off"}, ipv6_ok=lambda: False)
    assert bind["addrs"] == ["127.0.0.1"] and not bind["host_override"]
    assert not set(bind["addrs"]) & net_bind.FORBIDDEN
    source = HUB_MAIN.read_text(encoding="utf-8")
    assert "net_bind.compute_bind_set()" in source
    assert '"0.0.0.0"' not in source
