"""ReDoS check for the shell classifier / secret gate on very long hostile command strings."""
import time

import pytest

from hub.agent import shellclass

N = 200_000
CASES = {
    "spaces": "type " + " " * N,
    "dots": "type " + "." * N,
    "tildes": "dir " + "~" * N,
    "quotes": "type " + '"a" ' * (N // 4),
    "percent": "echo " + "%a%" * (N // 3),
    "colons": "type " + "a:" * (N // 2),
    "slashes": "type " + "\\" * N,
    "brackets": "gc " + "[" * N,
    "pipes": "dir " + "| more " * (N // 7),
    "vars": "gc " + "$env:" * (N // 5),
    "words": " ".join(["gc"] * (N // 3)),
    "wild": "gc " + "*?" * (N // 2),
    "cmd-for": "for " * (N // 4),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_classifier_is_fast_on_hostile_long_commands(name):
    cmd = CASES[name]
    t0 = time.perf_counter()
    shellclass.secret_reason(cmd)
    shellclass.is_read_only(cmd)
    assert time.perf_counter() - t0 < 2.0, name
