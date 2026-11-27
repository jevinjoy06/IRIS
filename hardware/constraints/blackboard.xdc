## RealDigital Blackboard (Zynq XC7Z007S-1CLG400C) constraints for blackboard_top (PL only, no PS7).
##
## Every PACKAGE_PIN / IOSTANDARD below is copied from RealDigital's official master XDC
##   https://www.realdigital.org/downloads/615e6849c320c5615deeebaf0ea38e94.txt
## (linked as "blackboard.xdc" from https://www.realdigital.org/hardware/blackboard, fetched 2026-11-24)
## and cross-checked against the official schematic (Rev D)
##   https://www.realdigital.org/downloads/bfea4bfc8ec2d05539fc8e2fa9cd66aa.pdf
## Nothing here is guessed. Items not confirmed are marked UNVERIFIED (see hardware/docs/bringup-blackboard.md).
## Banks 34 and 35 are used with LVCMOS33 exactly as in the master XDC.

# --- PL clock: 100 MHz oscillator (schematic: IC22 DSC6111CI2-100.0000 -> PL_CLK = H16). No PS7 needed. ---
set_property -dict { PACKAGE_PIN H16 IOSTANDARD LVCMOS33 } [get_ports clk]
create_clock -add -name sys_clk_pin -period 10.00 -waveform {0 5} [get_ports clk]

# --- Push buttons (schematic: 10K pull-down to GND, BTN0..3 are PL; BTN4/BTN5 are on the PS MIO) ---
# btn[0] = reset (active high). UNVERIFIED: button polarity is read from the schematic text (pull-down), not measured.
set_property -dict { PACKAGE_PIN W14 IOSTANDARD LVCMOS33 } [get_ports {btn[0]}]
set_property -dict { PACKAGE_PIN W13 IOSTANDARD LVCMOS33 } [get_ports {btn[1]}]
set_property -dict { PACKAGE_PIN P15 IOSTANDARD LVCMOS33 } [get_ports {btn[2]}]
set_property -dict { PACKAGE_PIN M14 IOSTANDARD LVCMOS33 } [get_ports {btn[3]}]

# --- Slide switches SW0..SW7. SW8..SW11 are NOT used: the master XDC labels them Sch=VGA_R4..R7_CON (shared nets). ---
# sw[7] = mic/demo mode, sw[0] = demo keyword/non-keyword.
set_property -dict { PACKAGE_PIN R17 IOSTANDARD LVCMOS33 } [get_ports {sw[0]}]
set_property -dict { PACKAGE_PIN U20 IOSTANDARD LVCMOS33 } [get_ports {sw[1]}]
set_property -dict { PACKAGE_PIN R16 IOSTANDARD LVCMOS33 } [get_ports {sw[2]}]
set_property -dict { PACKAGE_PIN N16 IOSTANDARD LVCMOS33 } [get_ports {sw[3]}]
set_property -dict { PACKAGE_PIN R14 IOSTANDARD LVCMOS33 } [get_ports {sw[4]}]
set_property -dict { PACKAGE_PIN P14 IOSTANDARD LVCMOS33 } [get_ports {sw[5]}]
set_property -dict { PACKAGE_PIN L15 IOSTANDARD LVCMOS33 } [get_ports {sw[6]}]
set_property -dict { PACKAGE_PIN M15 IOSTANDARD LVCMOS33 } [get_ports {sw[7]}]

# --- LEDs LD0..LD9 (schematic: 330R to GND, active high) ---
set_property -dict { PACKAGE_PIN N20 IOSTANDARD LVCMOS33 } [get_ports {led[0]}]
set_property -dict { PACKAGE_PIN P20 IOSTANDARD LVCMOS33 } [get_ports {led[1]}]
set_property -dict { PACKAGE_PIN R19 IOSTANDARD LVCMOS33 } [get_ports {led[2]}]
set_property -dict { PACKAGE_PIN T20 IOSTANDARD LVCMOS33 } [get_ports {led[3]}]
set_property -dict { PACKAGE_PIN T19 IOSTANDARD LVCMOS33 } [get_ports {led[4]}]
set_property -dict { PACKAGE_PIN U13 IOSTANDARD LVCMOS33 } [get_ports {led[5]}]
set_property -dict { PACKAGE_PIN V20 IOSTANDARD LVCMOS33 } [get_ports {led[6]}]
set_property -dict { PACKAGE_PIN W20 IOSTANDARD LVCMOS33 } [get_ports {led[7]}]
set_property -dict { PACKAGE_PIN W19 IOSTANDARD LVCMOS33 } [get_ports {led[8]}]
set_property -dict { PACKAGE_PIN Y19 IOSTANDARD LVCMOS33 } [get_ports {led[9]}]

# --- 4-digit 7-segment display (schematic: common-anode KW4-281ASB, anodes via PNP transistors, so anodes and
# --- segments are both driven LOW to light; UNVERIFIED polarity, wrong polarity only shows a garbled digit) ---
set_property -dict { PACKAGE_PIN K19 IOSTANDARD LVCMOS33 } [get_ports {seg_an[0]}]
set_property -dict { PACKAGE_PIN H17 IOSTANDARD LVCMOS33 } [get_ports {seg_an[1]}]
set_property -dict { PACKAGE_PIN M18 IOSTANDARD LVCMOS33 } [get_ports {seg_an[2]}]
set_property -dict { PACKAGE_PIN L16 IOSTANDARD LVCMOS33 } [get_ports {seg_an[3]}]
# seg_cat[0..7] = CA, CB, CC, CD, CE, CF, CG, DP
set_property -dict { PACKAGE_PIN K14 IOSTANDARD LVCMOS33 } [get_ports {seg_cat[0]}]
set_property -dict { PACKAGE_PIN H15 IOSTANDARD LVCMOS33 } [get_ports {seg_cat[1]}]
set_property -dict { PACKAGE_PIN J18 IOSTANDARD LVCMOS33 } [get_ports {seg_cat[2]}]
set_property -dict { PACKAGE_PIN J15 IOSTANDARD LVCMOS33 } [get_ports {seg_cat[3]}]
set_property -dict { PACKAGE_PIN M17 IOSTANDARD LVCMOS33 } [get_ports {seg_cat[4]}]
set_property -dict { PACKAGE_PIN J16 IOSTANDARD LVCMOS33 } [get_ports {seg_cat[5]}]
set_property -dict { PACKAGE_PIN H18 IOSTANDARD LVCMOS33 } [get_ports {seg_cat[6]}]
set_property -dict { PACKAGE_PIN K18 IOSTANDARD LVCMOS33 } [get_ports {seg_cat[7]}]

# --- Pmod A: iris_mic_pmod (SPH0645LM4H I2S MEMS mic) ---
# Master XDC nets: JA1_P = F16, JA1_N = F17, JA2_P = G19. The schematic (page 8, 200R series resistors, 3V3 on
# pins 6/12, GND on 5/11) lists the Pmod A nets in the order JA1_P, JA1_N, JA2_P, JA2_N on pins 1..4 and
# JA3_P, JA3_N, JA4_P, JA4_N on pins 7..10, the same convention as Digilent Zynq boards. Mic PCB pins:
# DATA = Pmod pin 1, BCLK = pin 2, WS = pin 3 (hardware/docs/architecture.md). The pin-number to net order is
# read from the schematic text layout: UNVERIFIED until a continuity check on bench day.
set_property -dict { PACKAGE_PIN F16 IOSTANDARD LVCMOS33 PULLDOWN true } [get_ports i2s_sd]
set_property -dict { PACKAGE_PIN F17 IOSTANDARD LVCMOS33 } [get_ports i2s_bclk]
set_property -dict { PACKAGE_PIN G19 IOSTANDARD LVCMOS33 } [get_ports i2s_ws]
# BCLK/WS are generated by logic, not clock-network sources
set_false_path -to [get_ports {i2s_bclk i2s_ws}]
set_false_path -from [get_ports i2s_sd]

# --- UART wake byte out: Pmod B pin 1 (master XDC JB1_P = D19), to an external 3.3 V USB-UART adapter RX. ---
# The Blackboard's own USB-UART (FT2232H, nets UART_TXD_IN/UART_RXD_OUT) goes to Zynq PS MIO pins (schematic
# page 5), NOT to a PL pin, so it cannot be driven from PL-only logic. Same pin-number note as Pmod A above.
set_property -dict { PACKAGE_PIN D19 IOSTANDARD LVCMOS33 } [get_ports uart_tx]
set_false_path -to [get_ports uart_tx]
set_false_path -from [get_ports {btn[*] sw[*]}]
set_false_path -to [get_ports {led[*] seg_an[*] seg_cat[*]}]

# --- NOT constrained (deliberately), all UNVERIFIED or unused ---
# RGB LEDs LD10/LD11 (RGB_led_A/B in the master XDC): not driven by blackboard_top.
# On-board PDM MEMS mic: master XDC M_clk N15, M_data L14 (confirmed pins, but PDM, not I2S; unused here).
# HDMI/DVI: the master XDC assigns F17 to hdmi_out_en AND to JA1_N; F17 is a net of Pmod A (see schematic), so
#   the HDMI block of the master XDC has at least one wrong entry. Do not enable HDMI from the master XDC unchanged.
# Pmod C (JC1..JC4, JC7..JC10) and servo headers share JC7..JC10 (G14/G15/G17/M19): not used.
