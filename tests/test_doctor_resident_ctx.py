"""QW-09: doctor warns when a resident model's context is below what the hub will request."""
from hub import doctor


def _ps(ctx):
    return {"models": [{"name": "gpt-oss:20b", "context_length": ctx}]}


def test_warns_when_resident_context_smaller():
    out = doctor.check_resident_ctx({}, ps=_ps(4096), want_fn=lambda m: 16384)
    assert len(out) == 1 and out[0].status == doctor.WARN
    assert "4096" in out[0].detail and "16384" in out[0].detail and "gpt-oss:20b" in out[0].hint


def test_quiet_when_same_or_larger_or_unknown():
    assert doctor.check_resident_ctx({}, ps=_ps(16384), want_fn=lambda m: 16384) == []
    assert doctor.check_resident_ctx({}, ps=_ps(32768), want_fn=lambda m: 16384) == []
    assert doctor.check_resident_ctx({}, ps={"models": [{"name": "x"}]}, want_fn=lambda m: 16384) == []
    assert doctor.check_resident_ctx({}, ps={}, want_fn=lambda m: 1) == []
