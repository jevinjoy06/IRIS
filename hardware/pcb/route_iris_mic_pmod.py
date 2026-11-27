#!/usr/bin/env python3
"""
Deterministic router for the IRIS mic Pmod (hardware/pcb/iris_mic_pmod).

Rewrites the track/via section of iris_mic_pmod.kicad_pcb from a hand-planned
layout that respects the project design rules (0.2 mm clearance, 0.25 mm hole
clearance, 0.5 mm copper-edge clearance). Pure Python; no KiCad needed to run it.
Re-run `kicad-cli pcb drc` afterwards to verify.

Layout (mm; board 30 x 22, U1 at 9,11; J1 Pmod header rotated 90 deg at 21,11):
  GND   F.Cu  one trunk at y=16.4 from the mic area to J1 pins 9/10
  +3V3  B.Cu  trunk at y=6.8 to J1 pins 11/12, plus a B.Cu loop for C2
  CLK   F.Cu stub -> via -> B.Cu corridor at y=9.73 -> J1 pin 3
  DATA  F.Cu stub -> via -> B.Cu at y=12.4          -> J1 pin 1
  WS    F.Cu stub -> via -> B.Cu at y=13.2          -> J1 pin 5
  L_R   F.Cu  U1.4 -> R1.1 (R1 ties the select pin to GND = left channel)

C1/C2 are rotated 180 deg so their GND pads face the GND routing, and the U1/J1
reference designators are moved off exposed pads.
"""

import re
import sys
from pathlib import Path

PCB = Path(__file__).parent / "iris_mic_pmod" / "iris_mic_pmod.kicad_pcb"

NET_GND, NET_3V3, NET_DATA, NET_CLK, NET_WS, NET_LR = 1, 2, 3, 4, 5, 6
VIA = "(size 0.8) (drill 0.4) (layers \"F.Cu\" \"B.Cu\")"


def seg(layer, net, width, *pts):
    out = []
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        out.append(
            f'  (segment (start {x1} {y1}) (end {x2} {y2}) '
            f'(width {width}) (layer "{layer}") (net {net}))'
        )
    return out


def via(x, y, net):
    return f"  (via (at {x} {y}) {VIA} (net {net}))"


def build_routes():
    r = []
    pw = 0.4   # power width
    sw = 0.25  # signal width

    # --- GND (F.Cu) ---------------------------------------------------
    r += seg("F.Cu", NET_GND, pw, (8.52, 8), (7.73, 8), (7.73, 10.365))     # C1.2 -> U1.1
    r += seg("F.Cu", NET_GND, pw, (7.73, 10.365), (5.6, 10.365), (5.6, 16.4),
             (24.81, 16.4), (24.81, 11), (24.81, 8.46))                      # trunk -> J1.9/J1.10
    r += seg("F.Cu", NET_GND, pw, (7.48, 16.4), (7.48, 14))                  # R1.2
    r += seg("F.Cu", NET_GND, pw, (8.52, 16.4), (8.52, 14))                  # C2.2

    # --- +3V3 ---------------------------------------------------------
    r += seg("F.Cu", NET_3V3, pw, (10.27, 10.365), (10.27, 8.8), (9.48, 8.8), (9.48, 8))  # U1.3 -> C1.1
    r += seg("F.Cu", NET_3V3, pw, (9.48, 8), (9.48, 6.8))                    # C1.1 -> via
    r += [via(9.48, 6.8, NET_3V3)]
    r += seg("B.Cu", NET_3V3, pw, (4.8, 6.8), (27.35, 6.8), (27.35, 11))     # trunk -> J1.12, J1.11
    r += seg("F.Cu", NET_3V3, pw, (9.48, 14), (9.48, 15.0))                  # C2.1 -> via
    r += [via(9.48, 15.0, NET_3V3)]
    r += seg("B.Cu", NET_3V3, pw, (9.48, 15.0), (4.8, 15.0), (4.8, 6.8))     # C2 loop to trunk

    # --- I2S signals --------------------------------------------------
    r += seg("F.Cu", NET_CLK, sw, (9, 10.365), (9, 9.73))
    r += [via(9, 9.73, NET_CLK)]
    r += seg("B.Cu", NET_CLK, sw, (9, 9.73), (17.19, 9.73), (17.19, 11))

    r += seg("F.Cu", NET_DATA, sw, (9, 11.635), (9, 12.4))
    r += [via(9, 12.4, NET_DATA)]
    r += seg("B.Cu", NET_DATA, sw, (9, 12.4), (14.65, 12.4), (14.65, 11))

    r += seg("F.Cu", NET_WS, sw, (10.27, 11.635), (10.27, 13.2))
    r += [via(10.27, 13.2, NET_WS)]
    r += seg("B.Cu", NET_WS, sw, (10.27, 13.2), (19.73, 13.2), (19.73, 11))

    # --- L/R select ---------------------------------------------------
    r += seg("F.Cu", NET_LR, sw, (7.73, 11.635), (6.52, 11.635), (6.52, 14))
    return r


def main():
    text = PCB.read_text(encoding="utf-8")
    idx = text.find("\n  (segment")
    if idx < 0:
        sys.exit("no routing section found")
    head = text[:idx].rstrip() + "\n"

    # Rotate C1/C2 (GND pad toward the GND routing); idempotent.
    head = head.replace('(at 9 8)\n    (descr "100nF', '(at 9 8 180)\n    (descr "100nF')
    head = head.replace('(at 9 14)\n    (descr "10uF', '(at 9 14 180)\n    (descr "10uF')
    # Move reference text off exposed pads (silk_over_copper).
    head = head.replace('"U1" (at 0 -2.5)', '"U1" (at -4.5 0)')
    head = head.replace('"J1" (at 0 -5)', '"J1" (at 4.6 0)')

    body = "\n".join(build_routes()) + "\n)\n"
    PCB.write_text(head + "\n" + body, encoding="utf-8", newline="\n")
    print(f"wrote {PCB}")


if __name__ == "__main__":
    main()
