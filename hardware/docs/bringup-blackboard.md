# IRIS hardware bring-up: RealDigital Blackboard (Zynq XC7Z007S)

> The Vivado build scripts this page names (`vivado/*.tcl`) are not in the public repository yet; the RTL, constraints,
> testbenches and the GUI steps are.

The Blackboard is the current target. Companion to `bringup.md` (the guide for the Basys 3, the original target and fallback). Same design, same simulated behaviour, different board I/O. Run sheet for the day: `bench-day-checklist-blackboard.md`. Nothing here has run on the real board or on Vivado: every "(needs hardware)" item is open.

Board: RealDigital Blackboard, part BB-D-Z007-1812, Zynq XC7Z007S in CLG400 (Vivado part `xc7z007sclg400-1`).

## Sources (pin data)

All pins come from RealDigital, nothing is guessed.

| What | URL |
|---|---|
| Board page (links to the files below) | https://www.realdigital.org/hardware/blackboard |
| Official master XDC (`blackboard.xdc`) | https://www.realdigital.org/downloads/615e6849c320c5615deeebaf0ea38e94.txt |
| Official schematic, Rev D | https://www.realdigital.org/downloads/bfea4bfc8ec2d05539fc8e2fa9cd66aa.pdf (same file as https://ranger.uta.edu/~jlosh/Xilinx/BlackBoard_Schematic.pdf) |
| RealDigital GitHub (board support files, Linux) | https://github.com/RealDigitalOrg/Blackboard , https://github.com/RealDigitalOrg/linux-blackboard |

The reference manual was not fetched: the page `realdigital.org/doc/102e3f54...` is only the "Getting Started" course overview, and no direct manual URL was found. Everything below that the manual would normally state (Pmod pin order, polarities) was read from the schematic text and is marked UNVERIFIED.

## What differs from the Basys 3

| Topic | Basys 3 | Blackboard | Consequence |
|---|---|---|---|
| PL clock | 100 MHz on W5 | **100 MHz oscillator (IC22, DSC6111CI2-100.0000) straight to PL pin H16** | The PS7 does **not** have to supply the clock. Same 10 ns constraint, same `CLK_DIV`/`BCLK_HALF`, no clocking changes. |
| PL-only bitstream | normal | Zynq PL can be configured over JTAG with the PS never booted | No PS7 instance, no FSBL, no software. First-run risk: the board's boot-mode jumper (see manual) must leave JTAG available; if Vivado Hardware Manager shows no PL device, check it. |
| USB-UART | A18, in the PL | **FT2232H UART is wired to the PS MIO (nets UART_TXD_IN / UART_RXD_OUT, schematic page 5), not to any PL pin** | `uart_tx` cannot go to the USB port from PL-only logic. It goes to **Pmod B pin 1** and needs an external 3.3 V USB-UART adapter (see below). |
| Reset | BTNC U18 | `btn[0]` W14 (BTN0) | Same active-high reset. |
| Mode / demo switch | `sw[15]` / `sw[0]` | `sw[7]` / `sw[0]` | Only SW0..SW7 are used; SW8..SW11 share nets with the VGA/DVI connector in the master XDC. |
| LEDs | 16 | 10 (+2 RGB, unused) | Level bar has 6 steps instead of 8 (thresholds 2^6, 2^7, 2^8, 2^10, 2^11, 2^13). |
| 7-segment | not used | wake counter in hex | New. Active-low anodes and segments (schematic: common-anode display with PNP anode drivers). |
| Mic Pmod | JA | Pmod A (JA) | Same 2x6 Pmod footprint. |

### The UART on the Blackboard

Two ways to get the 0x57 byte to the PC. This repo implements the first.

1. **Pmod B pin 1 plus an external 3.3 V USB-UART adapter** (any FTDI/CP2102/CH340 cable or a Digilent Pmod USBUART). Wire: Pmod B pin 1 (`uart_tx`, FPGA pin D19) to the adapter RX, Pmod B pin 5 or 11 (GND) to adapter GND. Do not connect adapter VCC to the Pmod 3V3 rail unless you intend the adapter to be powered by the board. Use a 3.3 V adapter; do not use 5 V logic into the FPGA pin. The pipeline needs no change: set `uart_wake_port` to the adapter's COM port.
2. **Via the PS (future, not implemented).** Export `uart_tx` to the PS as an EMIO/AXI GPIO and run a small bare-metal or Linux program on the Cortex-A9 that writes 'W' to the PS UART (the one wired to the USB-UART). This removes the adapter but needs a PS7 block design, an FSBL/boot image and software: a different project than "FPGA only". Left for after the first PL-only bring-up.

## Capacity (Yosys estimate, not Vivado)

`bash hardware/sim/synth_check.sh blackboard` (Yosys `synth_xilinx -family xc7`):

| Resource | `blackboard_top` | XC7Z007S PL | Use |
|---|---|---|---|
| LUT (LUT2..6) | 4,729 | 14,400 | 32.8 % |
| Flip-flops | 2,943 | 28,800 | 10.2 % |
| DSP48E1 | 9 | 66 (the brief says 60 to 66; AMD DS190 for the Z-7007S is the authority, re-check) | 13.6 % (15 % if only 60) |
| RAMB18 | 5 | 100 (50 RAMB36, 1.8 Mb) | 5 % |

For comparison `basys3_top` is 4,704 LUT / 2,895 FF / 9 DSP / 5 RAMB18 with the same tool. It fits with a large margin; timing at 100 MHz is unchecked (the build uses speed grade -1; the Basys 3 build also uses -1).

## Pin map (`hardware/constraints/blackboard.xdc`)

All FPGA pins are copied from the official master XDC (banks 34 and 35, LVCMOS33).

| RTL port | Board function | FPGA pin | Notes |
|---|---|---|---|
| `clk` | PL_CLK 100 MHz | H16 | |
| `btn[0]` | BTN0, reset | W14 | active high (UNVERIFIED, schematic shows 10K pull-down) |
| `btn[1..3]` | BTN1..3 | W13, P15, M14 | unused, constrained to avoid UCIO DRC |
| `sw[0..7]` | SW0..SW7 | R17, U20, R16, N16, R14, P14, L15, M15 | `sw[7]` mic mode, `sw[0]` demo keyword |
| `led[0..9]` | LD0..LD9 | N20, P20, R19, T20, T19, U13, V20, W20, W19, Y19 | active high |
| `seg_an[0..3]` | SSEG_AN0..3 | K19, H17, M18, L16 | active low |
| `seg_cat[0..7]` | CA..CG, DP | K14, H15, J18, J15, M17, J16, H18, K18 | active low |
| `i2s_sd` | Pmod A pin 1 (JA1_P) | F16 | pull-down |
| `i2s_bclk` | Pmod A pin 2 (JA1_N) | F17 | |
| `i2s_ws` | Pmod A pin 3 (JA2_P) | G19 | |
| `uart_tx` | Pmod B pin 1 (JB1_P) | D19 | external USB-UART adapter |

LED meaning: `led[0]` wake latch (BTN0 clears), `led[1]` feature window computed, `led[2]` front-end overrun, `led[3]` mic mode, `led[9:4]` mic level thermometer. 7-segment: number of `W` frames sent since reset, hex, digit 0 on the right if anode 0 is the rightmost digit (UNVERIFIED digit order).

### Pins left out of the XDC, and what is unverified

- **Pmod pin number to net order** (UNVERIFIED, moderate confidence): the master XDC gives FPGA pins for nets JA1_P, JA1_N, JA2_P, ... but not which physical Pmod pin each net is on. The schematic text (page 8) lists them in the order JA1_P, JA1_N, JA2_P, JA2_N against pins 1 to 4 and JA3_P.. against pins 7 to 10, which matches the Digilent Zynq convention and is what the XDC uses. Do a continuity check (or read the manual / schematic image) before plugging the mic PCB in.
- **Polarities** (buttons active high, LEDs active high, 7-seg anodes and segments active low, 7-seg digit order) come from schematic text, not from the reference manual.
- **RGB LEDs** (master XDC `RGB_led_A/B`), the PDM mic (M_clk N15, M_data L14), HDMI, Pmod C, servos, IMU, speaker: not used, not in the XDC.
- **Master XDC errors found:** F17 is assigned to both `hdmi_out_en` and `JA1_N`; `sw[8..11]` carry VGA_R comments. Do not copy the HDMI block of the master XDC unchanged.

## Mic Pmod: voltage and wiring

- The Blackboard Pmods are 3.3 V (VCC3V3, LVCMOS33 banks 34/35). The `iris_mic_pmod` PCB and the SPH0645LM4H run from 3V3 on Pmod pins 6 and 12 with GND on pins 5 and 11: voltage matches, no level shifter needed. The Blackboard puts 200 ohm series resistors on the JA and JB signal lines, harmless at a 1 MHz BCLK.
- Pins used by the mic PCB are Pmod pins 1 (DATA), 2 (BCLK), 3 (WS), as on the Basys 3, so it plugs into **Pmod A** in the same orientation. Check the connector orientation: pin 1 end is marked on the board, the mic PCB footprint pad 1 = Pmod pin 1.
- Care: the Blackboard's Pmod A pins 1 to 4 are differential P/N pairs (JA1_P/N). That only matters for routing, not here: all are driven single-ended. Do not plug the mic PCB into Pmod C: JC7..JC10 are shared with the servo headers. Pmod B is used by the UART adapter on pin 1 only, so the mic must stay on A.
- The PCB is not fabricated yet; first try a breakout on jumpers.

## Vivado steps

1. Install Vivado WebPACK with **Zynq-7000** device support selected (the Artix-7-only install of `bringup.md` is not enough for `xc7z007s`).
2. Scripted build, from `hardware/`:

       vivado -mode batch -source vivado/build_blackboard.tcl -log vivado/out/vivado.log -journal vivado/out/vivado.jou
       vivado -mode batch -source vivado/build_blackboard.tcl -tclargs synth_only

   Outputs `vivado/out/blackboard_top.bit`, utilization and timing reports, `status.txt`. Exit 0 means WNS >= 0 and WHS >= 0 at 100 MHz. Lint without Vivado: `python scripts/hw_tcl_lint.py hardware/vivado/build_blackboard.tcl`. The script has never run on real Vivado; expect small fixes on the first run.
3. GUI project instead: part `xc7z007sclg400-1`, the same RTL and `.mem` files as `bringup.md` section 2 but with `blackboard_top.v` as top and `constraints/blackboard.xdc`.
4. Program: Hardware Manager > Open Target > Auto Connect, choose the PL device (`xc7z007s`; the ARM DAP also appears in the chain, ignore it) > Program Device with `blackboard_top.bit` **(needs hardware)**. A JTAG-loaded bitstream is lost on power cycle; persistent boot needs a QSPI/SD boot image and is out of scope for the first bring-up.

## Running and verifying

Same behaviour as the Basys 3 guide sections 4 to 7, with the Blackboard names: demo mode is `sw[7]` = 0 and keyword select is `sw[0]`; mic mode is `sw[7]` = 1. `W` appears on the **adapter's** COM port at 115200 8N1, not on the board's USB port.

## Remaining open items

Vivado never run (timing, DRC on a Zynq part with no PS7); Pmod pin order and polarities (above); the UART route (adapter now, PS route later); real SPH0645 behaviour; the wake word is still the stand-in "marvin".
