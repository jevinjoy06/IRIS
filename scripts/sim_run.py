"""Run autonomy-testbed scenarios.

    python scripts/sim_run.py [--mode stub|recorded|real-small] [--tag ci] [--only id,id] [--soak 24h --seed N]
                              [--soak-seeds 1-5 [--soak 7d]]   (R22: the fakes soak on the real autonomy core)
                              [--json out.json]

Stub mode (default) uses scripted models; recorded mode replays tests/sim/cassettes/<id>.json; real-small is
refused here (it needs a live model and is never run by this script). Never touches hub/iris.db, Ollama or :7865.
Exit code 1 if any expectation or gate fails (or a scenario cannot be loaded), 2 on usage errors, 3 if every
scenario was skipped (recorded mode with no cassettes: nothing was verified).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("IRIS_RESIDENCY_ROUTING", "0")
os.environ.setdefault("IRIS_OLLAMA_HEALTH", "0")
os.environ.setdefault("IRIS_PROACTIVE", "0")

SCEN_DIR = ROOT / "tests" / "sim" / "scenarios"
CASSETTE_DIR = ROOT / "tests" / "sim" / "cassettes"


def parse_duration(text: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(s|m|h|d)", text.strip().lower())
    if not m:
        raise ValueError(f"bad duration {text!r} (use e.g. 90m, 24h, 2d)")
    return float(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def select(index: list[dict], tag: str | None, only: set[str] | None) -> list[dict]:
    out = []
    for e in index:
        if only and e["id"] not in only:
            continue
        if tag and tag not in (e.get("tags") or []):
            continue
        out.append(e)
    return out


SOAK_SIGNALS = [
    ("battery_low", "warn", "Battery is low"), ("cpu_high", "warn", "CPU is busy"),
    ("disk_low", "warn", "Disk space is low"), ("net_blip", "info", "Wi-Fi reconnected"),
]


def _last_expect_time(sc, clock):
    """The latest time any expectation looks at, so the run advances far enough to observe it."""
    times = []
    for ex in sc.expect:
        if "during" in ex:
            times.append(clock.at(str(ex["during"][1])))
        elif "by" in ex:
            times.append(clock.at(str(ex["by"])))
    return max(times) if times else None


async def run_scenario(sc, mode: str = "stub", soak_s: float | None = None, seed: int = 1) -> dict:
    from tests.sim import expect as expect_mod
    from tests.sim import metrics as metrics_mod
    from tests.sim.harness import Harness
    from tests.sim.models import Cassette

    t0 = time.monotonic()
    res: dict = {"id": sc.id, "ok": False, "expectations": [], "metrics": {}, "gate_failures": [], "error": None}
    backend = None
    if mode == "recorded":
        cassette = CASSETTE_DIR / f"{sc.id}.json"
        if not cassette.exists():  # nothing recorded for this scenario yet: not a replay failure
            res.update(ok=True, skipped=True, wall_s=0)
            return res
        backend = Cassette(cassette, "replay")
    try:
        async with Harness(sc.data, models_backend=backend) as h:
            await h.play(until=sc.data.get("until") or _last_expect_time(sc, h.clock))
            if soak_s:
                rng = random.Random(seed)
                end = h.clock.now().timestamp() + soak_s
                while h.clock.now().timestamp() < end:
                    await h.advance(rng.uniform(300, 5400))
                    key, sev, title = rng.choice(SOAK_SIGNALS)
                    h.signal(kind="system", key=key, severity=sev, title=title)
                await h.run_until(h.clock.now())
            results = expect_mod.check_all(sc.expect, h.trace, h.clock.at, sc.data)
            res["expectations"] = [{"ok": r.ok, "text": r.text, "detail": r.detail,
                                    "line": sc.line("expect", r.line)} for r in results]
            res["metrics"] = metrics_mod.compute_all(h.trace, sc.data, h.clock.at)
            res["gate_failures"] = metrics_mod.check_gates(res["metrics"], "soak" if soak_s else "stub")
    except Exception as e:  # noqa: BLE001 - report, don't crash the batch
        res["error"] = f"{type(e).__name__}: {e}"
    res["ok"] = (res["error"] is None and all(x["ok"] for x in res["expectations"])
                 and not res["gate_failures"])
    res["wall_s"] = round(time.monotonic() - t0, 3)
    return res


def run_all(selected: list[dict], mode: str, soak_s: float | None, seed: int, base: Path = SCEN_DIR) -> list[dict]:
    from tests.sim.dsl import ScenarioError, load_scenario
    results = []
    for entry in selected:
        path = base / entry["file"]
        try:
            sc = load_scenario(path)
        except ScenarioError as e:
            results.append({"id": entry["id"], "ok": False, "error": str(e), "expectations": [],
                            "metrics": {}, "gate_failures": [], "wall_s": 0})
            continue
        if sc.id != entry["id"]:
            results.append({"id": entry["id"], "ok": False, "expectations": [], "metrics": {},
                            "gate_failures": [], "wall_s": 0,
                            "error": f"{path}:1: id {sc.id!r} does not match INDEX id {entry['id']!r}"})
            continue
        results.append(asyncio.run(run_scenario(sc, mode, soak_s, seed)))
    return results


def run_fakes_soak(seeds_text: str, soak_s: float | None, json_out: str | None) -> int:
    from tests.sim import soak
    seeds = []
    for part in seeds_text.split(","):
        a, _, b = part.strip().partition("-")
        seeds += list(range(int(a), int(b or a) + 1))
    days = max(1, round((soak_s or 7 * 86400) / 86400))
    out, failed = [], 0
    for s in seeds:
        rep = asyncio.run(soak.run_soak(s, days))
        fails = soak.check_gates(rep)
        failed += bool(fails)
        print(f"{'FAIL' if fails else 'PASS'}  soak seed={s} days={days}  {json.dumps(rep.metrics, default=str)}")
        for f in fails:
            print(f"      {f}")
        out.append({"seed": s, "metrics": rep.metrics, "notes": rep.notes, "failures": fails})
    if json_out:
        Path(json_out).write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=["stub", "recorded", "real-small"], default="stub")
    ap.add_argument("--tag")
    ap.add_argument("--only", help="comma-separated scenario ids")
    ap.add_argument("--soak", help="simulated duration, e.g. 24h")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--soak-seeds", help="R22 fakes soak over these seeds (e.g. 1-5 or 1,3); --soak sets the days (default 7d)")
    ap.add_argument("--allow-skipped", action="store_true", help="do not fail when every scenario was skipped (CI has no recorded cassettes)")
    ap.add_argument("--json", dest="json_out")
    ap.add_argument("--index", default=str(SCEN_DIR / "INDEX.yaml"))
    args = ap.parse_args(argv)

    if args.mode == "real-small":
        print("real-small needs a live model; this script never launches one. Run it manually (T3).",
              file=sys.stderr)
        return 2
    try:
        soak_s = parse_duration(args.soak) if args.soak else None
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2

    if args.soak_seeds:
        return run_fakes_soak(args.soak_seeds, soak_s, args.json_out)

    from tests.sim.dsl import ScenarioError, load_index
    try:
        index = load_index(args.index)
    except (ScenarioError, OSError) as e:
        print(f"cannot load index: {e}", file=sys.stderr)
        return 1
    only = {s for s in args.only.split(",") if s} if args.only else None
    selected = select(index, args.tag, only)
    if not selected:
        print("no scenarios selected", file=sys.stderr)
        return 2

    results = run_all(selected, args.mode, soak_s, args.seed, Path(args.index).parent)
    failed = 0
    for r in results:
        if r.get("skipped"):
            print(f"SKIP  {r['id']}  (no cassette recorded)")
            continue
        print(f"{'PASS' if r['ok'] else 'FAIL'}  {r['id']}  ({r.get('wall_s', 0)}s)")
        if r.get("error"):
            print(f"      error: {r['error']}")
        for x in r["expectations"]:
            if not x["ok"]:
                print(f"      expect (line {x['line']}): {x['text']}  {x['detail']}")
        for g in r["gate_failures"]:
            print(f"      {g}")
        failed += 0 if r["ok"] else 1
    skipped = sum(1 for r in results if r.get("skipped"))
    print(f"{len(results) - failed - skipped}/{len(results) - skipped} passed" + (f", {skipped} skipped" if skipped else ""))
    if skipped and skipped == len(results) and not args.allow_skipped:
        print(f"ERROR: every scenario was skipped (no cassettes in {CASSETTE_DIR}); nothing was replayed.", file=sys.stderr)
        if args.json_out:
            Path(args.json_out).write_text(json.dumps(results, indent=1, default=str), encoding="utf-8")
        return 3
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(results, indent=1, default=str), encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
