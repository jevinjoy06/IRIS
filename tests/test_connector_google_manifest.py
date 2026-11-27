"""Manifests derive from the tool table: scopes exact, writes never auto, reads auto only when listed."""
from hub.connectors.google import config as cfg
from hub.connectors.google import policy, tools
from hub.connectors.google.manifests import MANIFESTS


def test_all_tools_covered_once():
    names = [t.name for m in MANIFESTS.values() for t in m.tools]
    assert sorted(names) == sorted(tools.TOOL_NAMES) and len(names) == len(set(names))


def test_risk_is_fail_closed():
    for m in MANIFESTS.values():
        for t in m.tools:
            assert (t.risk == "auto") == (t.name in policy.READ_ONLY), t.name
            if t.cap == "write":
                assert t.risk == "ask" and t.assess is not None


def test_manifest_scopes_equal_the_capability_table():
    allm = {s for m in MANIFESTS.values() for s in m.scopes(write=True)}
    assert allm == set(cfg.scopes_for(list(cfg.CAPABILITIES)))
    reads = {s for m in MANIFESTS.values() for s in m.scopes(write=False)}
    assert reads == {s for c in cfg.CAPABILITIES.values() if not c.write for s in c.scopes}
    assert all(m.is_cloud and m.taint == "private" for m in MANIFESTS.values())
