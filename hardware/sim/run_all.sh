#!/usr/bin/env bash
# Compile and run every testbench in hardware/tb/ with Icarus Verilog.
#
#   bash hardware/sim/run_all.sh            # all benches
#   bash hardware/sim/run_all.sh tb_pe ...  # selected benches
#
# Per-bench result is PASS/FAIL. A bench FAILS if it does not compile, vvp exits
# nonzero, it times out, its output contains a failure marker
# (FAIL / ERROR / MISMATCH / $error / $fatal / Assertion), or it never prints
# a completion marker (a PASS / complete / summary style line).
# Logs go to hardware/sim/out/ (gitignored). Exit status is nonzero if any
# bench fails.
#
# Tools: iverilog/vvp on PATH, or in $IVERILOG_BIN, or in the oss-cad-suite
# install at ~/tools/oss/oss-cad-suite (see hardware/docs/bringup.md).

set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HW="$(cd "$HERE/.." && pwd)"
OUT="$HERE/out"
TIMEOUT="${SIM_TIMEOUT:-300}"

for d in "${IVERILOG_BIN:-}" "$HOME/tools/oss/oss-cad-suite/bin" "$HOME/tools/oss/oss-cad-suite/lib" "/c/Program Files/iverilog/bin"; do
  if [ -n "$d" ] && [ -d "$d" ]; then PATH="$d:$PATH"; fi
done

command -v iverilog >/dev/null || { echo "iverilog not found (see hardware/docs/bringup.md)"; exit 2; }
command -v vvp >/dev/null || { echo "vvp not found"; exit 2; }

mkdir -p "$OUT"
rm -f "$OUT"/*.log "$OUT"/*.vvp

# Sims run from hardware/ because the RTL/TBs use cwd-relative paths
# (rtl/weights/*.mem, sim/*.vcd).
cd "$HW" || exit 2

# Synthetic weights for tb_iris_wake: W1[0][0]=1, W2[0][1]=1 -> logits=[0,x0].
awk 'BEGIN{for(i=0;i<2560;i++) printf "%04x\n",(i==0)?1:0}' > "$OUT/wake_w1.mem"
awk 'BEGIN{for(i=0;i<128;i++)  printf "%04x\n",(i==1)?1:0}' > "$OUT/wake_w2.mem"

# Deterministic random weights for tb_nn_seq_equiv (signed +/-40, fixed seed).
awk 'BEGIN{srand(42); for(i=0;i<2560;i++){v=int(rand()*81)-40; printf "%04x\n",(v+65536)%65536}}' > "$OUT/rand_w1.mem"
awk 'BEGIN{srand(43); for(i=0;i<128;i++){v=int(rand()*81)-40; printf "%04x\n",(v+65536)%65536}}' > "$OUT/rand_w2.mem"

RTL=(rtl/mac_unit.v rtl/pe.v rtl/systolic_array.v rtl/relu.v rtl/wake_gate.v rtl/nn_2layer.v rtl/nn_seq.v rtl/uart_tx.v rtl/iris_top.v rtl/i2s_rx.v rtl/audio_fe.v rtl/basys3_top.v rtl/blackboard_top.v)
FAILRE='FAIL|ERROR|MISMATCH|\$error|\$fatal|Assertion'

if [ "$#" -gt 0 ]; then
  BENCHES=("$@")
else
  BENCHES=()
  for f in tb/tb_*.v; do BENCHES+=("$(basename "$f" .v)"); done
fi

pass=0; fail=0; rows=()
for tb in "${BENCHES[@]}"; do
  log="$OUT/$tb.log"
  reason=""
  if ! iverilog -g2012 -Wall -s "$tb" -o "$OUT/$tb.vvp" "${RTL[@]}" "tb/$tb.v" > "$OUT/$tb.compile.log" 2>&1; then
    reason="compile error (see sim/out/$tb.compile.log)"
  else
    if command -v timeout >/dev/null; then
      timeout "$TIMEOUT" vvp -n "$OUT/$tb.vvp" > "$log" 2>&1; rc=$?
    else
      vvp -n "$OUT/$tb.vvp" > "$log" 2>&1; rc=$?
    fi
    if [ "$rc" -eq 124 ]; then reason="timeout after ${TIMEOUT}s"
    elif [ "$rc" -ne 0 ]; then reason="vvp exit code $rc"
    elif grep -Eq "$FAILRE" "$log"; then
      reason="failure marker: $(grep -Em1 "$FAILRE" "$log" | cut -c1-70)"
    elif ! grep -Eqi 'PASS|complete|summary|all tests' "$log"; then
      reason="no pass/completion marker in output"
    fi
  fi
  if [ -z "$reason" ]; then
    pass=$((pass+1)); rows+=("PASS  $tb")
  else
    fail=$((fail+1)); rows+=("FAIL  $tb  -- $reason")
  fi
done

echo
echo "==== IRIS hardware simulation summary ===="
printf '%s\n' "${rows[@]}"
echo "----"
echo "passed: $pass   failed: $fail   (logs: hardware/sim/out/)"
[ "$fail" -eq 0 ]
