#!/usr/bin/env bash
# Yosys lint + Xilinx-7 synthesis estimate for the Basys 3 top module.
#
#   bash hardware/sim/synth_check.sh            # basys3_top, USE_SEQ=1 (the fitting design)
#   bash hardware/sim/synth_check.sh par        # iris_top with USE_SEQ=0 (shows why it does not fit)
#   bash hardware/sim/synth_check.sh blackboard # blackboard_top vs the XC7Z007S (RealDigital Blackboard) capacity
#
# Prints the resource summary (LUT / FF / DSP48E1 / BRAM) and compares it with the
# XC7A35T capacity (20800 LUT, 41600 FF, 90 DSP48E1, 50 RAMB36 = 100 RAMB18).
# Yosys numbers are an estimate; Vivado results differ (usually fewer LUTs).
# Output: hardware/sim/out/synth_<mode>.log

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

MODE="${1:-seq}"
SRC="rtl/mac_unit.v rtl/pe.v rtl/systolic_array.v rtl/relu.v rtl/wake_gate.v rtl/nn_2layer.v rtl/nn_seq.v rtl/uart_tx.v rtl/iris_top.v rtl/i2s_rx.v rtl/audio_fe.v rtl/basys3_top.v"
if [ "$MODE" = "par" ]; then
  TOP=iris_top
  PARAMS="chparam -set USE_SEQ 0 iris_top;"
elif [ "$MODE" = "blackboard" ]; then
  TOP=blackboard_top
  PARAMS=""
  sed 's#"\([a-z0-9_]*\.mem\)"#"rtl/weights/\1"#' rtl/blackboard_top.v > "$OUT/blackboard_top_synth.v"
  SRC="${SRC/rtl\/basys3_top.v/sim\/out\/blackboard_top_synth.v}"
else
  TOP=basys3_top
  PARAMS=""
  # Vivado-style bare .mem names -> repo-relative paths for yosys (temp copy of the top)
  sed 's#"\([a-z0-9_]*\.mem\)"#"rtl/weights/\1"#' rtl/basys3_top.v > "$OUT/basys3_top_synth.v"
  SRC="${SRC/rtl\/basys3_top.v/sim\/out\/basys3_top_synth.v}"
fi

yosys -q -l "$OUT/synth_$MODE.log" -p "read_verilog -sv $SRC; $PARAMS hierarchy -check -top $TOP; synth_xilinx -top $TOP -family xc7; stat" >/dev/null 2>"$OUT/synth_$MODE.err"
rc=$?
echo "yosys exit: $rc  (log: hardware/sim/out/synth_$MODE.log)"
[ "$rc" -ne 0 ] && { tail -20 "$OUT/synth_$MODE.err"; exit "$rc"; }
tac "$OUT/synth_$MODE.log" | awk '/Count including submodules/{exit} {print}' | tac | grep -E '^ +[0-9]+ +(cells|LUT[0-9]|FD[A-Z]+|DSP48E1|RAMB[0-9A-Z]+|CARRY4|MUXF[0-9])' | sed 's/^ */  /'
if [ "$MODE" = "blackboard" ]; then
  echo "XC7Z007S capacity (PL): 14400 LUT, 28800 FF, 66 DSP48E1, 50 RAMB36 (100 RAMB18) -- AMD DS190 Z-7007S; confirm"
else
  echo "XC7A35T capacity: 20800 LUT, 41600 FF, 90 DSP48E1, 50 RAMB36 (100 RAMB18)"
fi
