#!/usr/bin/env python3
"""Software vs FPGA wake-word benchmark, reproduced from STORED artifacts (no retraining, no audio, no GPU).

    python scripts/hw_benchmark.py            # print the comparison table
    python scripts/hw_benchmark.py --json     # machine-readable
    python scripts/hw_benchmark.py --check    # also assert the numbers quoted in docs/plans/2026-11-20-hardware-plan.md

Sources:
  FPGA ("marvin" stand-in network, Speech Commands streams, wake gate N=2 consecutive windows, R=16 refractory):
      hardware/ml/eval_after.json   (produced by hardware/ml/eval_wake.py)
  Software ("hey iris" openWakeWord, threshold 0.8, held-out Kokoro voices):
      docs/voice/wakeword_eval.json (produced by the voice/training eval)
To REGENERATE the FPGA artifact (needs torch + the Speech Commands dataset, minutes to hours; not run here):
      python hardware/ml/eval_wake.py        # see hardware/ml/README.md
The two rows are NOT the same task: different keyword, different corpora. Neither is a real-room number
(plan section 1). The harness only guarantees the quoted figures match the committed artifacts.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FPGA_JSON = ROOT / "hardware" / "ml" / "eval_after.json"
SW_JSON = ROOT / "docs" / "voice" / "wakeword_eval.json"
GATE = "N2_R16"

# Figures quoted in the plan, with the tolerance used by --check (absolute, in the unit of the figure).
PLAN = {
    "fpga_stream_recall_clean_pct": (57.0, 0.5),
    "fpga_stream_recall_noisy_pct": (56.0, 0.5),
    "fpga_false_wakes_per_hour_clean": (0.86, 0.005),
    "fpga_false_wakes_per_hour_noisy": (4.9, 0.05),
    "sw_recall_pct": (94.8, 0.05),
    "sw_false_accepts_per_hour_realistic": (3.3, 0.05),
    "sw_false_accepts_per_hour_ordinary": (5.7, 0.05),
}


def load(p: Path) -> dict:
    if not p.exists():
        raise SystemExit(f"artifact missing: {p.relative_to(ROOT)}")
    return json.loads(p.read_text(encoding="utf-8"))


def compute() -> dict[str, float]:
    f = load(FPGA_JSON)
    s = load(SW_JSON)["at_chosen"]
    return {
        "fpga_stream_recall_clean_pct": f["stream_recall"]["clean"][GATE]["recall"] * 100,
        "fpga_stream_recall_noisy_pct": f["stream_recall"]["noisy"][GATE]["recall"] * 100,
        "fpga_false_wakes_per_hour_clean": f["stream"]["speech_clean"][GATE]["per_hour"],
        "fpga_false_wakes_per_hour_noisy": f["stream"]["speech_noisy"][GATE]["per_hour"],
        "fpga_false_wakes_per_hour_background": f["stream"]["background_noise"][GATE]["per_hour"],
        "fpga_ungated_recall_clean_pct": f["stream_recall"]["clean"]["N1_R0"]["recall"] * 100,
        "fpga_ungated_false_wakes_per_hour_clean": f["stream"]["speech_clean"]["N1_R0"]["per_hour"],
        "sw_recall_pct": s["recall"] * 100,
        "sw_false_accepts_per_hour_realistic": s["fa_per_hour_realistic"],
        "sw_false_accepts_per_hour_ordinary": s["fa_per_hour_ordinary"],
    }


def table(v: dict[str, float]) -> str:
    rows = [
        ("FPGA gated (N=2,R=16), clean speech", f"{v['fpga_stream_recall_clean_pct']:.1f} %", f"{v['fpga_false_wakes_per_hour_clean']:.2f} /h"),
        ("FPGA gated, noisy speech", f"{v['fpga_stream_recall_noisy_pct']:.1f} %", f"{v['fpga_false_wakes_per_hour_noisy']:.2f} /h"),
        ("FPGA gated, background noise only", "-", f"{v['fpga_false_wakes_per_hour_background']:.2f} /h"),
        ("FPGA ungated (N=1,R=0), clean speech", f"{v['fpga_ungated_recall_clean_pct']:.1f} %", f"{v['fpga_ungated_false_wakes_per_hour_clean']:.2f} /h"),
        ("Software openWakeWord, realistic mix", f"{v['sw_recall_pct']:.1f} %", f"{v['sw_false_accepts_per_hour_realistic']:.2f} /h"),
        ("Software openWakeWord, ordinary talk", f"{v['sw_recall_pct']:.1f} %", f"{v['sw_false_accepts_per_hour_ordinary']:.2f} /h"),
    ]
    w = max(len(r[0]) for r in rows)
    out = [f"{'detector / condition'.ljust(w)}  recall    false wakes", "-" * (w + 26)]
    out += [f"{a.ljust(w)}  {b:<8}  {c}" for a, b, c in rows]
    out.append("")
    out.append("Caveat: FPGA = stand-in keyword 'marvin' on Speech Commands; software = 'hey iris' on Kokoro voices. Not a real-room test.")
    return "\n".join(out)


def check(v: dict[str, float]) -> list[str]:
    bad = []
    for k, (want, tol) in PLAN.items():
        if abs(v[k] - want) > tol:
            bad.append(f"{k}: artifact says {v[k]:.3f}, plan quotes {want} (tol {tol})")
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--check", action="store_true", help="fail if the artifacts disagree with the plan's quoted numbers")
    a = ap.parse_args()
    v = compute()
    print(json.dumps(v, indent=2) if a.json else table(v))
    if a.check:
        bad = check(v)
        for b in bad:
            print("MISMATCH", b)
        print("benchmark check:", "FAIL" if bad else "OK (artifacts match the plan)")
        return 1 if bad else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
