#!/usr/bin/env bash
# Re-route (optional), run DRC, and regenerate Gerbers + drill files for the mic Pmod
# using kicad-cli (KiCad 10). Fails (nonzero) if DRC reports any violation.
#
#   bash hardware/pcb/export_fab.sh            # DRC + fab export
#   bash hardware/pcb/export_fab.sh --reroute  # also regenerate the tracks first
#
# kicad-cli is found on PATH, in $KICAD_CLI, or in the usual Windows install dirs.

set -eu
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PCB_DIR="$HERE/iris_mic_pmod"
PCB="iris_mic_pmod.kicad_pcb"

KCLI="${KICAD_CLI:-}"
if [ -z "$KCLI" ]; then
  if command -v kicad-cli >/dev/null 2>&1; then KCLI="$(command -v kicad-cli)"
  else
    for c in "$HOME/AppData/Local/Programs/KiCad/10.0/bin/kicad-cli.exe" \
             "/c/Program Files/KiCad/10.0/bin/kicad-cli.exe"; do
      [ -x "$c" ] && KCLI="$c" && break
    done
  fi
fi
[ -n "$KCLI" ] || { echo "kicad-cli not found (winget install KiCad.KiCad, or set KICAD_CLI)"; exit 2; }

if [ "${1:-}" = "--reroute" ]; then
  python "$HERE/route_iris_mic_pmod.py"
fi

cd "$PCB_DIR"
echo "== DRC =="
"$KCLI" pcb drc --format report --severity-all --units mm --exit-code-violations \
  -o drc_report_new.txt "$PCB"

echo "== Gerbers + drill =="
rm -rf gerbers && mkdir gerbers
"$KCLI" pcb export gerbers \
  --layers F.Cu,B.Cu,F.Paste,F.Mask,B.Mask,F.SilkS,B.SilkS,Edge.Cuts \
  --subtract-soldermask --output gerbers/ "$PCB"
"$KCLI" pcb export drill --format excellon --drill-origin absolute --excellon-units mm \
  --excellon-separate-th --generate-map --map-format gerberx2 --output gerbers/ "$PCB"
echo "done: $PCB_DIR/gerbers"
