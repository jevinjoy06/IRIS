"""Neutral seam between the tool layer and the edge-device subsystem (SA-W6-D M3).

The edge package is the only one allowed to touch device data (guard: tests/test_edge_sec_independent.py). A tool that wants a
fenced, numeric view of it calls ``summary(...)`` here; the edge package's reader module registers the adapter when the edge package is
loaded. Nothing in this module imports the edge registry, so tool modules never name it.
"""
from __future__ import annotations

from typing import Callable

_summary: Callable[..., dict] | None = None


def register(fn: Callable[..., dict]) -> None:
    global _summary
    _summary = fn


def available() -> bool:
    return _summary is not None


def summary(**kw) -> dict:
    """Sensor summaries (see the edge reader adapter); raises LookupError for an unknown device, RuntimeError if edge is absent."""
    if _summary is None:
        raise RuntimeError("edge devices are not available")
    return _summary(**kw)
