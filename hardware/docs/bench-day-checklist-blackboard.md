# Bench-day checklist: Blackboard (Zynq XC7Z007S) first bring-up

> The Vivado build scripts this page names (`vivado/*.tcl`) are not in the public repository yet; the RTL, constraints,
> testbenches and the GUI steps are.

Ordered run sheet. Background, pin map and sources: `bringup-blackboard.md`. The Basys 3 version is `bench-day-checklist.md`. Nothing here has run on the real board; tick each box and note what happened.

## Bring
- Blackboard (BB-D-Z007-1812) and its micro-USB cable (the board's USB-JTAG/UART port)
- **A 3.3 V USB-UART adapter** (FTDI/CP2102/CH340 cable or Pmod USBUART) and 2 to 3 jumper wires: the board's own USB-UART goes to the ARM, not to the FPGA fabric
- iris_mic_pmod board (or an SPH0645 breakout on jumpers), a multimeter (continuity)
- PC with Vivado WebPACK **with Zynq-7000 device support**; `pip install pyserial>=3.5`

## 0. Sanity before touching hardware (PC only)
- [ ] `bash hardware/sim/run_all.sh` all PASS (16 benches including `tb_blackboard_demo`)
- [ ] `python scripts/hw_tcl_lint.py hardware/vivado/build_blackboard.tcl` OK
- [ ] Open `blackboard.xdc` next to the schematic PDF; no unexpected pin conflicts

## 1. Pin-order check (multimeter, board unpowered)
- [ ] Pmod A pin 1 (find it from the silkscreen or the schematic) is the FPGA net JA1_P (pin F16 per master XDC); pin 2 = JA1_N (F17); pin 3 = JA2_P (G19). Check against the schematic or by continuity to a known point. If the order differs, edit `blackboard.xdc` before building
- [ ] Pmod B pin 1 = JB1_P (D19)
- [ ] Pmod pins 6 and 12 read 3.3 V once powered, pins 5 and 11 are GND

## 2. Vivado build
- [ ] `vivado -mode batch -source vivado/build_blackboard.tcl -tclargs synth_only` from `hardware/`; utilization roughly 4.7k LUT, 9 DSP, 5 RAMB18 (of 14.4k / 66 / 100)
- [ ] Full run: timing WNS >= 0 and WHS >= 0 at 10 ns (first ever 100 MHz check); `status.txt` reads PASS
- [ ] DRC: no unconstrained-port or no-PS7 errors in `vivado/out/drc.rpt`; report anything unexpected before changing RTL

## 3. Program, no mic, no adapter yet
- [ ] Mic board NOT plugged in. Power on, micro-USB connected, boot-mode jumper per the manual so JTAG works
- [ ] Hardware Manager > Auto Connect: `xc7z007s` PL device visible (the ARM DAP is also listed; ignore it)
- [ ] Program Device with `blackboard_top.bit`. Expect: `sw[7]` = 0, so led[3] (mic mode) off, led[0] off
- [ ] 7-seg shows `0000` (UNVERIFIED digit order and polarity: if garbled or inverted, note it, it is cosmetic)

## 4. UART trigger (demo mode)
- [ ] Wire adapter RX to Pmod B pin 1, adapter GND to Pmod B pin 5 (or 11). No VCC connection. Adapter set to 3.3 V
- [ ] Note the adapter's COM port; serial monitor 115200 8N1, no flow control
- [ ] Press BTN0 (reset). If reset is wrongly polarised the design stays in reset: led[0]/7-seg stay dead; note it
- [ ] `sw[7]` = 0, `sw[0]` = 0: nothing sent
- [ ] `sw[0]` = 1: a stream of `W` (0x57), about one per 190 ms; led[0] latches; 7-seg counts up in hex
- [ ] `sw[0]` back to 0: `W` stops; BTN0 clears led[0] and the count
- [ ] Close the monitor (one program per port)

## 5. IRIS end to end (demo mode)
- [ ] `"uart_wake_port": "COMx"` (the adapter) in `voice/config.json` (never commit it); run `KERAS_BACKEND=torch python clients/laptop/main.py --voice`
- [ ] `sw[0]` = 1: `[uart_wake] trigger received`, wake cue plays

## 6. Mic
- [ ] Power off. Plug iris_mic_pmod into **Pmod A** (pin 1 at pin 1; 3V3 pins 6/12, GND 5/11). Not Pmod C (servo-shared pins)
- [ ] Power on, `sw[7]` = 1: led[3] on. led[9:4] level bar: quiet room 1 to 2 LEDs lit, talking or tapping lights more
- [ ] led[1] blinks about every 126 ms after ~640 ms of audio; led[2] (overrun) stays off
- [ ] Say "marvin": one `W`, led[0] latches. About 4 in 10 are missed by design; repeat
- [ ] Bar jumps by about 2x or looks like noise: change `MSB_DELAY` of `i2s_rx` (instantiated in `blackboard_top`) from 1 to 0 or 2

## 7. Expected outputs at a glance
| Signal | Meaning |
|---|---|
| UART `W` (0x57), 115200 8N1 on Pmod B pin 1 | wake decision (2 consecutive positive windows, then ~2 s refractory) |
| led[0] | wake latch, cleared by BTN0 |
| led[1] | feature window computed |
| led[2] | front-end overrun, latched, should never light |
| led[3] | mic mode (`sw[7]` = 1) |
| led[9:4] | mic peak thermometer, thresholds 2^6 2^7 2^8 2^10 2^11 2^13 |
| 7-seg | count of `W` frames since reset, hex |

## 8. Troubleshooting
| Symptom | Likely cause / fix |
|---|---|
| No PL device in Hardware Manager | Boot-mode jumper, USB cable (data, not charge-only), Xilinx cable drivers (`install_drivers.exe`) |
| Vivado: part not found | Zynq-7000 support not installed; add it in the Vivado installer |
| Nothing on the board's own USB COM port | By design: the FPGA does not drive it; use the adapter on Pmod B pin 1 |
| Garbage on the adapter monitor | Wrong baud, or adapter is 5 V / wrong pin |
| Design stuck dead, no LED | Reset polarity: BTN0 may need checking; unplug-replug and try again |
| 7-seg garbled | Polarity or digit order in the schematic reading is wrong (cosmetic) |
| No mic data | Pin-order check (section 1), 3V3, DATA stuck low |
| Timing not met | Report the failing paths in `nn_seq` / `audio_fe` before changing RTL |
