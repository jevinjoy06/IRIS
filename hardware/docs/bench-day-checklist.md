# Bench-day checklist: first real bring-up

Short, ordered run sheet for the first time the Basys 3 and mic board are on the desk. Background
and rationale live in `bringup.md` (read it once first). Nothing here has run on real hardware yet;
tick each box and note what actually happened.

## Bring
- Basys 3, micro-USB cable, iris_mic_pmod board (SPH0645), PC with Vivado (WebPACK is fine)
- `pip install pyserial>=3.5` in the voice environment

## 0. Sanity before touching hardware (PC only)
- [ ] `bash hardware/sim/run_all.sh` all PASS (needs iverilog; see `bringup.md`)
- [ ] `python -m pytest tests/test_wake_listener.py -q` passes

## 1. Vivado build
- [ ] New RTL project, part `xc7a35tcpg236-1`, sources and `.mem` files as in `bringup.md` section 2
- [ ] Constraints `hardware/constraints/basys3.xdc`, top `basys3_top`
- [ ] Synthesis, implementation, bitstream. Timing Summary: WNS >= 0 at 10 ns (first ever 100 MHz check)
- [ ] Utilization roughly 4.7k LUT, 9 DSP, 5 RAMB18. Thousands of DSPs means `USE_SEQ=0`

## 2. Program, no mic yet
- [ ] Mic board NOT plugged in. Power switch on, USB connected, JP1 on JTAG
- [ ] Hardware Manager > Auto Connect > Program Device with `basys3_top.bit`
- [ ] Expect: board alive, LD3 (mic mode) off because `sw[15]` = 0 (demo mode), LD0 off

## 3. COM port
- [ ] Windows Device Manager > Ports: "USB Serial Port (COMx)" appears. Note x
      (`python -m serial.tools.list_ports -v`, Digilent VID:PID 0403:6010; two interfaces, only the UART one is a COM port)
- [ ] Linux: `/dev/ttyUSB1` usually; may need the `dialout` group

## 4. Verify the UART trigger (demo mode, no mic)
- [ ] Serial monitor on COMx, 115200 8N1, no flow control (`python -m serial.tools.miniterm COMx 115200`)
- [ ] Press BTNC (reset): LD0 off, monitor silent
- [ ] `sw[15]` = 0, `sw[0]` = 0: nothing sent
- [ ] `sw[0]` = 1: a stream of `W` (0x57), about one per 190 ms, LD0 latches on (BTNC clears it)
- [ ] `sw[0]` back to 0: `W` stops
- [ ] Close the serial monitor (only one program can own the port)

## 5. IRIS end to end (still demo mode)
- [ ] Set `"uart_wake_port": "COMx"` in `voice/config.json` (never commit it)
- [ ] Run the pipeline (`KERAS_BACKEND=torch python clients/laptop/main.py --voice`)
- [ ] Log shows `[uart_wake] opened COMx at 115200 baud`
- [ ] `sw[0]` = 1: `[uart_wake] trigger received` then `[wake] FPGA hardware trigger received`, wake cue plays.
      The listener debounces repeats (0.5 s), so a stream of `W` causes one wake per session
- [ ] Unplug USB: log says `retrying every 2.0s`; replug: `opened` again with no restart

## 6. Mic board
- [ ] Power off. Plug iris_mic_pmod into Pmod JA (JA1 data, JA2 BCLK, JA3 WS; pin map in `bringup.md` section 4)
- [ ] Power on, `sw[15]` = 1: LD3 on
- [ ] LD8..LD15 level bar: quiet room 1-3 LEDs, talking/tapping lights more
- [ ] LD1 blinks about every 126 ms after ~640 ms of audio; LD2 (overrun) stays off
- [ ] Say "marvin" (stand-in keyword): one `W`, LD0 latches. About 4 in 10 are missed by design; repeat

## 7. Expected outputs, at a glance
| Signal | Meaning |
|---|---|
| UART `W` (0x57), 115200 8N1 | wake decision (2 consecutive positive windows, then ~2 s refractory) |
| LD0 | wake latch, cleared by BTNC |
| LD1 | feature window computed (blinks ~126 ms in mic mode) |
| LD2 | front-end overrun, latched; should never light |
| LD3 | mic mode (`sw[15]` = 1) |
| LD8..LD15 | mic peak level thermometer, thresholds 2^6..2^13 |

## 8. Troubleshooting
| Symptom | Likely cause / fix |
|---|---|
| No COM port | Cable is charge-only, wrong USB port (use PROG/UART), drivers: run `install_drivers.exe` from Vivado `data/xicom/cable_drivers` |
| Garbage on monitor | Wrong baud, or you opened the JTAG interface instead of the UART one |
| Monitor silent in demo mode | `sw[15]` must be 0 and `sw[0]` 1; press BTNC; check the bitstream actually programmed |
| `[uart_wake] ... could not open port` | Port busy (close the monitor), wrong COM number, board unplugged. It keeps retrying |
| `pyserial not installed` | `pip install pyserial>=3.5`; UART wake stays disabled, software wake word still works |
| `W` arrives but pipeline ignores it | `uart_wake_port` unset or wrong in `voice/config.json`; the listener only runs when it is set |
| Timing not met at 100 MHz | Check Timing Summary paths in `nn_seq` / `audio_fe`; report before changing RTL |
| Level bar all off | No mic data: check 3V3, wiring, DATA stuck low |
| Level bar all on at silence | DATA stuck high or bit misaligned |
| Level jumps x2 / noise-like | I2S bit alignment: change `MSB_DELAY` of `i2s_rx` from 1 to 0 or 2 |
| Misses the keyword often | Expected (57 % of utterances in simulation); repeat clearly, or `WAKE_N_CONSEC=1` |
| False wakes in the room | Count `W` per hour with no keyword; retune per `bringup.md` section 4 |
