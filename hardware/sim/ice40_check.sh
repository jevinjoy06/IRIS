#!/usr/bin/env bash
# Yosys synth_ice40 (+ nextpnr-ice40 attempt) resource estimate for the iCE40UP5K option (plan H3 / F5).
#
#   bash hardware/sim/ice40_check.sh            # nn_seq (trained params) and audio_fe, then their sum vs UP5K
#   bash hardware/sim/ice40_check.sh nn_seq     # one block
#   NEXTPNR=1 bash hardware/sim/ice40_check.sh  # also try nextpnr-ice40 (only meaningful for a block with <= 39 IO pins; bare blocks have more, so it fails on IO placement)
#
# Prints SB_LUT4 / SB_DFF* / SB_MAC16 / SB_RAM40_4K per block and the sum vs UP5K capacity
# (5280 LUT4, 5280 FF, 8 MAC16, 30 EBR). The plan's table (2026-11-20) is nn_seq ~5864 LUT / 2 MAC / 22 EBR,
# audio_fe ~3736 LUT / 24 MAC / 10 EBR: today's RTL does NOT fit an UP5K; this script tracks the refactor (H9/H10).
# Numbers are Yosys cell counts for each block alone (nn_seq with USE_BIAS=1 SHIFT1=13). They are about half of the plan table (nn_seq 5864 LUT, audio_fe 3736); the plan figures were a scratch run whose exact flags were not recorded, so treat these as the reproducible baseline.
# Output: hardware/sim/out/ice40_<block>.{log,json,pnr.log}. Tools: oss-cad-suite (no PATH edit needed).

set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HW="$(cd "$HERE/.." && pwd)"
OUT="$HERE/out"
for d in "$HOME/tools/oss/oss-cad-suite/bin" "$HOME/tools/oss/oss-cad-suite/lib"; do
  [ -d "$d" ] && PATH="$d:$PATH"
done
command -v yosys >/dev/null || { echo "yosys not found (oss-cad-suite)"; exit 2; }
mkdir -p "$OUT"
cd "$HW" || exit 2

declare -A SRC PARAM
SRC[nn_seq]="rtl/nn_seq.v";   PARAM[nn_seq]="chparam -set USE_BIAS 1 -set SHIFT1 13 nn_seq;"
SRC[audio_fe]="rtl/audio_fe.v"; PARAM[audio_fe]=""
BLOCKS=("$@"); [ "${#BLOCKS[@]}" -eq 0 ] && BLOCKS=(nn_seq audio_fe)

cnt() { grep -E "^ +[0-9]+ +$2\$" "$1" | tail -1 | awk '{print $1}'; }
sum_lut=0; sum_ff=0; sum_mac=0; sum_ebr=0
printf '%-10s %8s %8s %9s %8s  %s\n' block SB_LUT4 FF SB_MAC16 EBR place-and-route
for b in "${BLOCKS[@]}"; do
  [ -n "${SRC[$b]:-}" ] || { echo "unknown block $b (nn_seq|audio_fe)"; exit 2; }
  log="$OUT/ice40_$b.log"
  if ! yosys -q -l "$log" -p "read_verilog -sv ${SRC[$b]}; hierarchy -check -top $b; ${PARAM[$b]} synth_ice40 -dsp -top $b -json sim/out/ice40_$b.json; stat" >/dev/null 2>"$OUT/ice40_$b.err"; then
    echo "yosys failed for $b:"; tail -10 "$OUT/ice40_$b.err"; exit 1
  fi
  lut=$(cnt "$log" SB_LUT4); lut=${lut:-0}
  ff=$(grep -E "^ +[0-9]+ +SB_DFF" "$log" | tac | awk '/SB_DFF/{a[$2]=$1} END{for(k in a) s+=a[k]; print s+0}')
  mac=$(cnt "$log" SB_MAC16); mac=${mac:-0}
  ebr=$(cnt "$log" SB_RAM40_4K); ebr=${ebr:-0}
  pnr="skipped"
  if [ "${NEXTPNR:-0}" != "0" ] && command -v nextpnr-ice40 >/dev/null; then
    if timeout 300 nextpnr-ice40 --up5k --package sg48 --freq 12 --json sim/out/ice40_$b.json -l sim/out/ice40_$b.pnr.log --seed 1 >/dev/null 2>&1; then
      fmax=$(grep -E "Max frequency for clock" "$OUT/ice40_$b.pnr.log" | tail -1 | sed -E 's/.*: ([0-9.]+) MHz.*/\1/')
      pnr="fits, Fmax ${fmax:-?} MHz"
    else
      pnr="does not fit / failed (see ice40_$b.pnr.log)"
    fi
  fi
  printf '%-10s %8s %8s %9s %8s  %s\n' "$b" "$lut" "$ff" "$mac" "$ebr" "$pnr"
  sum_lut=$((sum_lut+lut)); sum_ff=$((sum_ff+ff)); sum_mac=$((sum_mac+mac)); sum_ebr=$((sum_ebr+ebr))
done
printf '%-10s %8s %8s %9s %8s\n' SUM "$sum_lut" "$sum_ff" "$sum_mac" "$sum_ebr"
printf '%-10s %8s %8s %9s %8s\n' UP5K 5280 5280 8 30
[ "$sum_lut" -le 5280 ] && [ "$sum_mac" -le 8 ] && [ "$sum_ebr" -le 30 ] && echo "verdict: fits UP5K by count" || echo "verdict: exceeds UP5K capacity"
exit 0
