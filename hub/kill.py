"""One ``kill`` control: pause autonomy, proactive, connectors and the Tool Forge WITHOUT stopping the hub (ENV-12).

    python -m hub kill [--reason TEXT]       # pause all three; the hub keeps serving chat, memory and the UI
    python -m hub kill --status
    python -m hub kill --resume              # put back exactly what was on before the kill (never turns on more)

Works with the hub down or up (it writes the settings in the hub database; a running hub re-reads settings on
every decision). It composes the existing switches only: ``hub.autonomy.killswitch`` (autonomy_paused + audit row +
pause callbacks), ``proactive_enabled`` and ``connectors_enabled`` (the global connector switch, which blocks every
connector tool, writes included) and ``forge_enabled`` (drafting, proposals and every forged tool; UD-F15; env
IRIS_FORGE=0 always wins). The previous values are saved in ``kill_state.json`` beside the database so
``--resume`` restores them; an env override (IRIS_AUTONOMY=0, IRIS_CONNECTORS=0) is reported, never touched.
Exit codes: 0 ok, 1 nothing to resume / state unreadable, 2 usage.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from hub import memory, settings
from hub.autonomy import killswitch

SWITCHES = ("proactive_enabled", "connectors_enabled", "forge_enabled")  # True = running; kill sets False (forge_enabled: UD-F15)


def state_path() -> Path:
    return memory._db_path().parent / "kill_state.json"  # beside the database this hub uses


def _read() -> dict | None:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def status() -> dict:
    st = _read()
    return {"killed": bool(st), "autonomy": killswitch.status(),
            "proactive_enabled": settings.get("proactive_enabled"), "connectors_enabled": settings.get("connectors_enabled"),
            "forge_enabled": settings.get("forge_enabled"),
            "since": (st or {}).get("ts")}


def kill(reason: str = "kill command", now: float | None = None) -> dict:
    """Pause autonomy + proactive + connectors. Idempotent: a second kill keeps the ORIGINAL saved state."""
    import time
    prev = _read()
    if prev is None:
        prev = {"ts": now if now is not None else time.time(),
                "autonomy_paused": bool(settings.get("autonomy_paused")),
                **{k: bool(settings.get(k)) for k in SWITCHES}}
        sp = state_path()
        sp.parent.mkdir(parents=True, exist_ok=True)
        tmp = sp.with_suffix(".tmp")
        tmp.write_text(json.dumps(prev), encoding="utf-8")
        os.replace(tmp, sp)
    killswitch.pause("user", reason, source="kill")
    settings.update({k: False for k in SWITCHES})
    return status()


def resume(reason: str = "kill resume") -> dict | None:
    """Restore the pre-kill values. None when there is no saved kill state."""
    prev = _read()
    if prev is None:
        return None
    settings.update({k: bool(prev[k]) for k in SWITCHES if k in prev})  # a key absent from an older state file is never turned on
    if not prev.get("autonomy_paused"):
        killswitch.resume("user", reason, source="kill")
    try:
        state_path().unlink()
    except OSError as exc:  # state is already applied; a leftover file only makes the next kill reuse it
        print(f"warning: could not remove {state_path()}: {exc}", file=sys.stderr)
    return status()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hub kill", description="Pause autonomy, proactive and connectors; the hub keeps running.")
    ap.add_argument("--reason", default="kill command")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--status", action="store_true")
    g.add_argument("--resume", action="store_true", help="restore what was on before the kill")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    memory.init_db()
    if a.status:
        print(json.dumps(status()))
        return 0
    if a.resume:
        st = resume(a.reason)
        if st is None:
            print("nothing to resume: no kill state saved", file=sys.stderr)
            return 1
        print(json.dumps(st))
        if st["autonomy"]["by_env"]:
            print("note: IRIS_AUTONOMY=0 is set in the environment; autonomy stays paused until it is removed.", file=sys.stderr)
        return 0
    print(json.dumps(kill(a.reason)))
    print("paused: autonomy, proactive, connectors, tool forge. The hub is still running. Undo: python -m hub kill --resume")
    return 0


if __name__ == "__main__":
    sys.exit(main())
