"""ENV-04b: the hub yields the GPU (no warm, no evicting vision swap) while another process holds the lease."""
import asyncio
import json
import os
import time

import pytest

from hub import gpu_lease, models


@pytest.fixture(autouse=True)
def lease_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("IRIS_GPU_LEASE_DIR", str(tmp_path))
    monkeypatch.delenv("IRIS_GPU_LEASE_HOLDER", raising=False)
    monkeypatch.delenv("IRIS_GPU_YIELD", raising=False)
    return tmp_path


def write(d, holder="qa-live", ttl=3600, pid=None):
    (d / "lease.json").write_text(json.dumps({"holder": holder, "pid": pid or os.getpid(), "purpose": "live e2e",
                                              "expires_at": time.time() + ttl}), encoding="utf-8")


def test_free_when_no_file_expired_or_dead_holder(lease_dir):
    assert gpu_lease.yield_reason() is None
    write(lease_dir, ttl=-5)
    assert gpu_lease.yield_reason() is None
    write(lease_dir, pid=2 ** 22 + 12345)  # no such process
    assert gpu_lease.yield_reason() is None
    (lease_dir / "lease.json").write_text("{not json")
    assert gpu_lease.yield_reason() is None


def test_held_lease_yields_and_names_the_holder(lease_dir):
    write(lease_dir)
    assert "qa-live" in gpu_lease.yield_reason()


def test_leaseholders_own_children_do_not_yield(lease_dir, monkeypatch):
    write(lease_dir)
    monkeypatch.setenv("IRIS_GPU_LEASE_HOLDER", "qa-live")
    assert gpu_lease.yield_reason() is None


def test_opt_out_env(lease_dir, monkeypatch):
    write(lease_dir)
    monkeypatch.setenv("IRIS_GPU_YIELD", "0")
    assert gpu_lease.yield_reason() is None


def test_reader_never_modifies_the_lease_file(lease_dir):
    write(lease_dir, ttl=-5)               # stale: the script reclaims it, the hub must not
    before = (lease_dir / "lease.json").read_bytes()
    gpu_lease.yield_reason()
    assert (lease_dir / "lease.json").read_bytes() == before


def test_warm_is_skipped_while_leased_and_touches_no_network(lease_dir, monkeypatch):
    write(lease_dir)

    def boom(*a, **k):
        raise AssertionError("warm must not contact Ollama while the GPU is leased")

    monkeypatch.setattr(models, "_client", boom)
    monkeypatch.setattr(models, "resident_models", boom)
    out = asyncio.run(models.warm())
    assert set(out) == {"fast", "agent"} and all(v.startswith("skipped:") for v in out.values())


def test_vision_swap_that_would_evict_is_refused_while_leased(lease_dir, monkeypatch):
    write(lease_dir)

    async def would(model, others):
        return True

    async def unload(m):
        raise AssertionError("must not unload while leased")

    monkeypatch.setattr(models, "would_evict", would)
    monkeypatch.setattr(models, "_unload", unload)
    with pytest.raises(models.ModelChainError, match="GPU lease held"):
        asyncio.run(models._prepare_vision_swap("vision-m", {"agent-m": 100}))


def test_courtesy_light_composes_if_present(monkeypatch):
    monkeypatch.setattr(models, "courtesy_light", lambda: True, raising=False)
    assert "courtesy" in gpu_lease.yield_reason()
