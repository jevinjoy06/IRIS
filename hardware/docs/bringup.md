# IRIS hardware bring-up checklist

> The Vivado build scripts this page names (`vivado/*.tcl`) are not in the public repository yet; the RTL, constraints,
> testbenches and the GUI steps are.

The Basys 3 is the original target and is now the fallback; the current target is the Blackboard
([bringup-blackboard.md](bringup-blackboard.md)).

Human checklist for going from this repo to a Basys 3 that sends a wake byte to
the IRIS voice pipeline. Items marked **(needs hardware)** cannot be verified in
simulation. Everything else is already verified by `bash hardware/sim/run_all.sh`.

## 0. What the repo gives you (and what it does not)

| Item | State |
|---|---|
| RTL + testbenches | Simulated clean with Icarus Verilog (`hardware/sim/run_all.sh`) |
| Wake decision stage | `rtl/wake_gate.v`: 2 consecutive positive windows (~256 ms of the keyword) then a 16-window (~2 s) refractory; parameters `WAKE_N_CONSEC` / `WAKE_REFRACT` in `basys3_top`/`iris_top` (`1`/`0` = old single-window behaviour). Bit-exact vs `ml/wakegate.py` (`tb_wake_gate`, `tb_iris_gate`) |
| Wake byte on the wire | Verified in simulation: `iris_top` sends exactly one `0x57` ('W') frame, 8N1, start-bit width 8680 ns = 115200 baud at 100 MHz (`tb_iris_wake`, `tb_uart_tx`) |
| UART divisor | `CLK_DIV = 100_000_000 / 115_200 = 868` cycles/bit (0.5 % high, well inside the +/-2 % receiver tolerance) |
| Trained weights | `rtl/weights/w1.mem`, `w2.mem`, `b1.mem`, `b2.mem` from `hardware/ml/` (stand-in keyword **"marvin"**, not "IRIS"; retrained in Phase 5b: per-window precision 88 %, false-accept 0.05 % per window, about 1 false wake per hour of Speech Commands-style speech after the gate (was ~179), keyword caught 57 % of utterances in a stream; see architecture.md Phase 5b). Retrain for another word with `hardware/ml/train.py --keyword <word>` + `quantize.py` |
| Demo vectors | `rtl/weights/demo_feat_pos.mem` / `demo_feat_neg.mem`: a keyword and a non-keyword feature vector from the held-out set, used when `sw[15]` = 0 (no microphone needed) |
| Audio front-end | `rtl/i2s_rx.v` + `rtl/audio_fe.v`, bit-exact vs `hardware/ml/frontend.py`, verified in simulation with a behavioural mic (`tb_audio_fe`, `tb_basys3_mic`). **Never run on a real SPH0645** |
| Fits the XC7A35T | Use `USE_SEQ=1` (default, `nn_seq.v`): 1 MAC + block-RAM ROMs. The original fully-parallel `nn_2layer` needs ~2560 DSPs (device has 90) and cannot be implemented. See `architecture.md` |

## 1. Software prerequisites

1. Xilinx Vivado (WebPACK/ML Standard edition is free and supports the XC7A35T).
   Install with the "Artix-7" device family selected.
2. Digilent board files are optional; this guide sets the part manually.
3. A micro-USB cable (Basys 3 PROG/UART port, top-left) to the PC.
4. FTDI/Digilent USB drivers install with Vivado ("Install Cable Drivers"
   in `<Vivado>/data/xicom/cable_drivers/nt64/`, run `install_drivers.exe`).

## 2. Create the Vivado project

1. Vivado > Create Project > RTL Project > do not specify sources yet.
2. Part: `xc7a35tcpg236-1` (Basys 3).
3. Add Sources > Add or create design sources, add:
   - `hardware/rtl/mac_unit.v`, `pe.v`, `systolic_array.v`, `relu.v`, `nn_2layer.v`
     (only needed if `USE_SEQ=0`; harmless otherwise)
   - `hardware/rtl/nn_seq.v`, `uart_tx.v`, `iris_top.v`, `i2s_rx.v`, `audio_fe.v`, `basys3_top.v`
4. Add the weight/ROM files as design sources too (file type "Memory File" / "Data"):
   `hardware/rtl/weights/w1.mem`, `w2.mem`, `b1.mem`, `b2.mem`, `demo_feat_pos.mem`,
   `demo_feat_neg.mem`, `sin_rom.mem`, `hann_rom.mem`.
   `$readmemh` in Vivado resolves bare file names against the project sources, which
   is why `basys3_top` defaults to bare names (`"w1.mem"`, ...); simulation and Yosys pass
   `rtl/weights/...` paths instead. If Vivado warns that a `.mem` cannot be found, set the
   generics on `basys3_top` (Settings > Generics) to full paths. `SHIFT1` (default 13) must match
   `hardware/ml/quantize.py` output (it patches `basys3_top.v` itself).
5. Add Constraints: `hardware/constraints/basys3.xdc` (contains clk W5, BTNC U18,
   UART TX A18, LD0-LD3 + LD8-LD15, SW0-15 and the Pmod JA mic pins J1/L2/J2).
6. Set top module: `basys3_top`.
7. Expected (Yosys estimate; Vivado should be similar or smaller): ~4.7k LUT, ~2.9k FF, 9 DSP48E1, 5 RAMB18. If Vivado reports
   thousands of DSPs you are on `USE_SEQ=0`.

## 2b. Scripted build (no GUI)

Instead of sections 2 and 3 steps 1, run the batch script from `hardware/`:

    vivado -mode batch -source vivado/build.tcl -log vivado/out/vivado.log -journal vivado/out/vivado.jou
    vivado -mode batch -source vivado/build.tcl -tclargs synth_only      # utilization only, fast

It reads the same sources and `constraints/basys3.xdc`, passes absolute `.mem` paths through the top-level generics,
and writes `vivado/out/` (gitignored): `basys3_top.bit`, utilization and timing reports, `status.txt`. Exit code 0 means
WNS >= 0 and WHS >= 0 at 100 MHz. Programming the board stays manual (section 3). Without Vivado you can still run
`python scripts/hw_tcl_lint.py hardware/vivado/build.tcl` (brace/quote balance, file lists). The script has not been
run on real Vivado yet; expect to fix small command-name or generic-quoting issues on the first run.

## 3. Build and program

1. Run Synthesis > Implementation > Generate Bitstream. Check Timing Summary: WNS >= 0 at 10 ns.
2. Basys 3 power switch ON, JP1 on JTAG/QSPI as desired, board connected via micro-USB.
3. Open Hardware Manager > Open Target > Auto Connect > Program Device with `basys3_top.bit`
   **(needs hardware)**.
4. For persistence across power cycles: Add Configuration Memory Device
   (`s25fl032p-spi-x1_x2_x4`), program it, and set JP1 to QSPI.

## 4. Pmod wiring for the mic board

The `iris_mic_pmod` PCB (SPH0645LM4H) plugs into **Pmod JA** (constraints already in `basys3.xdc`;
JXADC is analog-only, do not use it). Table derived from the nets in `iris_mic_pmod.kicad_pcb`
(footprint pads are numbered odd/even across the two rows: pad 2r-1 = Pmod pin r, pad 2r = pin 6+r):

| Pmod pin | Signal | PCB pad | Basys 3 pin | RTL port |
|---|---|---|---|---|
| 1 | I2S_DATA (mic out -> FPGA) | J1.1 | JA1 = J1 | `i2s_sd` |
| 2 | I2S_CLK (BCLK, FPGA -> mic) | J1.3 | JA2 = L2 | `i2s_bclk` |
| 3 | I2S_WS (LRCLK, FPGA -> mic) | J1.5 | JA3 = J2 | `i2s_ws` |
| 5, 11 | GND | J1.9, J1.10 | | |
| 6, 12 | 3V3 | J1.11, J1.12 | | |
| 4, 7-10 | unused | | | |

SPH0645 notes (Knowles datasheet Rev C): SELECT is tied to GND through R1 (left slot, mic drives
DATA while WS = 0); BCLK must be 1.024-4.096 MHz with WS = BCLK/64 (the FPGA generates 1.0417 MHz /
16.28 kHz); I2S, 24-bit two's complement MSB first (18-bit precision), MSB one BCLK after the WS edge.
**(needs hardware)** First checks with the mic board plugged in:
1. Power up with `sw[15]` = 1: LD3 on. LD8..LD15 is a level bar (thermometer of the peak sample over
   ~0.5 s, thresholds 2^6..2^13). In a quiet room 1-3 LEDs should be lit and tapping/talking
   should light more. All off = no data (check wiring, 3V3, that DATA is not stuck low);
   all on at silence = data stuck high or bit-misaligned.
2. If the bar jumps by a factor of ~2 or the signal looks like noise, the bit alignment is off:
   change `MSB_DELAY` (generic of `i2s_rx`, instantiated in `basys3_top`) from 1 to 0 or 2.
3. LD1 should blink about every 126 ms once 640 ms of audio has been collected (feature windows).
   LD2 on = front-end overrun (should never happen).
4. Say the keyword ("marvin" for these weights) clearly, as a word of ~0.5 s: a `W` should arrive on the UART and LD0 latches. The decision stage needs two consecutive positive windows, so a short or mumbled utterance can be missed (about 4 in 10 are in simulation); just repeat it. Leave the board running for an hour in the room and count `W` bytes without the keyword (this is the real false-wake rate; the simulation numbers are Speech Commands-based). If it misses too often or fires too often, change `--fa-per-hour` / the val threshold table in `train_report.json` and re-run `quantize.py`, or set `WAKE_N_CONSEC=1` in `basys3_top` for the old behaviour.

## 5. Find the COM port

1. Windows: Device Manager > Ports (COM & LPT) > "USB Serial Port (COMx)" appears when the
   Basys 3 is powered. A Basys 3 exposes two interfaces (JTAG and UART); only the UART one is a
   COM port. PowerShell: `Get-CimInstance Win32_PnPEntity | ? Name -match 'COM\d'`.
   Python: `python -m serial.tools.list_ports -v` (look for VID:PID 0403:6010, "Digilent").
2. Linux: `ls /dev/ttyUSB*` (usually `/dev/ttyUSB1`), may need `sudo usermod -aG dialout $USER`.

## 6. Verify the UART path with a serial monitor (needs hardware)

1. Open the COM port at **115200 8N1**, no flow control (PuTTY, Tera Term, or
   `python -m serial.tools.miniterm COMx 115200`).
2. Press BTNC to reset. LD0 off, no output.
3. DEMO mode (`sw[15]` = 0, no microphone needed): set SW0 high. A canned keyword feature vector goes
   through the trained network every ~10.5 ms; the wake gate turns that into one `W` per ~190 ms (2 windows
   + 16 refractory windows) and LD0 latches (until BTNC).
   SW0 low: a non-keyword vector, nothing is sent. This checks nn_seq + UART + LED on the board.
4. If you see garbage instead of `W`, check baud rate and that the port is the UART interface.

## 7. Point IRIS at the board

1. Copy `voice/config.json.template` to `voice/config.json` if you have not (never commit it).
2. Set:
   ```json
   "uart_wake_port": "COM5",
   "uart_wake_baud": 115200
   ```
   (use the port from step 5; leave `null` to keep the software wake word only).
3. `pip install pyserial>=3.5` in the voice environment.
4. Close the serial monitor (only one program can own the port), then run the pipeline
   (`KERAS_BACKEND=torch python clients/laptop/main.py --voice`). The log shows
   `[uart_wake] listening on COM5 at 115200 baud`, then `[uart_wake] trigger received` for each
   `W`, and the pipeline starts listening exactly as for a software wake.
5. Software-only check with no board: `bash hardware/sim/run_all.sh` (tb_iris_wake) proves the
   byte stream; `python voice/training/test_wake_word.py` checks the software wake model.

## 8. Remaining work before this is a real wake-word accelerator

1. Run on hardware: Vivado build + timing check (never done; 100 MHz closure is unverified), I2S bit alignment
   with a real SPH0645, mic DC offset, real-room accuracy.
2. Wake word: weights are for "marvin" (stand-in). For "IRIS" follow `hardware/docs/iris_wakeword.md`
   (Kokoro multi-voice corpus + real recordings, `dataset_v2.py --extra-dir`, `train_fa.py`, `quantize.py`;
   not trained yet).
3. Accuracy: Phase 5b (2-window gate + mined/retrained network) cut false wakes about 200x in
   simulation at the cost of detection (57 % of utterances caught in a stream). Still open: real-room
   false-wake rate, richer features / bigger network for better recall at the same false-wake budget.
4. Fab the PCB after running `bash hardware/pcb/export_fab.sh` and reviewing its DRC report (see architecture.md), and check
   the mechanical fit on a Basys 3 Pmod header.
