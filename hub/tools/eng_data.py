"""eng_data (W6-01): offline engineering tables for ``ee_calc`` / ``constants`` / ``eng_ref`` / ``bits_tool``.

Data only, no I/O and no hub imports. Values are textbook / datasheet figures meant for design estimates; every
table that is approximate says so in ``NOTES`` so the tools can repeat it to the user.
"""
from __future__ import annotations

import math

# ---------------------------------------------------------------------------------------------------- E series
E_SERIES: dict[str, list[float]] = {
    "E3": [1.0, 2.2, 4.7],
    "E6": [1.0, 1.5, 2.2, 3.3, 4.7, 6.8],
    "E12": [1.0, 1.2, 1.5, 1.8, 2.2, 2.7, 3.3, 3.9, 4.7, 5.6, 6.8, 8.2],
    "E24": [1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.4, 2.7, 3.0, 3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2,
            6.8, 7.5, 8.2, 9.1],
    "E96": [1.00, 1.02, 1.05, 1.07, 1.10, 1.13, 1.15, 1.18, 1.21, 1.24, 1.27, 1.30, 1.33, 1.37, 1.40, 1.43, 1.47,
            1.50, 1.54, 1.58, 1.62, 1.65, 1.69, 1.74, 1.78, 1.82, 1.87, 1.91, 1.96, 2.00, 2.05, 2.10, 2.15, 2.21,
            2.26, 2.32, 2.37, 2.43, 2.49, 2.55, 2.61, 2.67, 2.74, 2.80, 2.87, 2.94, 3.01, 3.09, 3.16, 3.24, 3.32,
            3.40, 3.48, 3.57, 3.65, 3.74, 3.83, 3.92, 4.02, 4.12, 4.22, 4.32, 4.42, 4.53, 4.64, 4.75, 4.87, 4.99,
            5.11, 5.23, 5.36, 5.49, 5.62, 5.76, 5.90, 6.04, 6.19, 6.34, 6.49, 6.65, 6.81, 6.98, 7.15, 7.32, 7.50,
            7.68, 7.87, 8.06, 8.25, 8.45, 8.66, 8.87, 9.09, 9.31, 9.53, 9.76],
}
E_SERIES["E48"] = E_SERIES["E96"][::2]

# ---------------------------------------------------------------------------------------------------- colour code
COLOR_DIGIT = {"black": 0, "brown": 1, "red": 2, "orange": 3, "yellow": 4, "green": 5, "blue": 6, "violet": 7,
               "grey": 8, "white": 9}
COLOR_ALIAS = {"gray": "grey", "purple": "violet"}
COLOR_MULT = {**COLOR_DIGIT, "gold": -1, "silver": -2}                       # value = digits * 10**exp
COLOR_TOL = {"brown": 1.0, "red": 2.0, "green": 0.5, "blue": 0.25, "violet": 0.1, "grey": 0.05, "gold": 5.0,
             "silver": 10.0}

# ---------------------------------------------------------------------------------------------------- CRC catalogue
# name -> (width, poly, init, reflected in/out, xorout, check value for b"123456789")
CRCS: dict[str, tuple[int, int, int, bool, int, int]] = {
    "crc8": (8, 0x07, 0x00, False, 0x00, 0xF4),
    "crc8_maxim": (8, 0x31, 0x00, True, 0x00, 0xA1),
    "crc16_ccitt_false": (16, 0x1021, 0xFFFF, False, 0x0000, 0x29B1),
    "crc16_xmodem": (16, 0x1021, 0x0000, False, 0x0000, 0x31C3),
    "crc16_kermit": (16, 0x1021, 0x0000, True, 0x0000, 0x2189),
    "crc16_arc": (16, 0x8005, 0x0000, True, 0x0000, 0xBB3D),
    "crc16_modbus": (16, 0x8005, 0xFFFF, True, 0x0000, 0x4B37),
    "crc32": (32, 0x04C11DB7, 0xFFFFFFFF, True, 0xFFFFFFFF, 0xCBF43926),
    "crc32c": (32, 0x1EDC6F41, 0xFFFFFFFF, True, 0xFFFFFFFF, 0xE3069283),
    "crc32_mpeg2": (32, 0x04C11DB7, 0xFFFFFFFF, False, 0x00000000, 0x0376E6E7),
}

# ---------------------------------------------------------------------------------------------------- physical constants
_h = 6.62607015e-34
_e = 1.602176634e-19
_kB = 1.380649e-23
_NA = 6.02214076e23
_c = 299792458.0
_eps0 = 8.8541878188e-12
_mu0 = 1.25663706127e-6

# key -> (display name, value, SI unit, uncertainty note, aliases). CODATA 2022; SI-defining values are exact.
CONSTANTS: dict[str, tuple[str, float, str, str, tuple[str, ...]]] = {
    "c": ("speed of light in vacuum", _c, "m/s", "exact", ("speed of light", "light speed")),
    "h": ("Planck constant", _h, "J*s", "exact", ("planck",)),
    "hbar": ("reduced Planck constant", _h / (2 * math.pi), "J*s", "derived (h/2pi)", ("h-bar", "dirac constant")),
    "e": ("elementary charge", _e, "C", "exact", ("electron charge", "charge")),
    "k_B": ("Boltzmann constant", _kB, "J/K", "exact", ("boltzmann", "kb", "k")),
    "N_A": ("Avogadro constant", _NA, "1/mol", "exact", ("avogadro", "na")),
    "R": ("molar gas constant", _kB * _NA, "J/(mol*K)", "derived (k_B*N_A), exact",
          ("gas constant", "universal gas constant")),
    "F": ("Faraday constant", _e * _NA, "C/mol", "derived (e*N_A), exact", ("faraday",)),
    "G": ("Newtonian constant of gravitation", 6.67430e-11, "m3/(kg*s2)", "CODATA 2022, rel. u 2.2e-5",
          ("gravitational constant", "big g", "newton gravitation")),
    "g_n": ("standard gravity", 9.80665, "m/s2", "exact (conventional)", ("gravity", "standard gravity", "g")),
    "m_e": ("electron mass", 9.1093837139e-31, "kg", "CODATA 2022", ("electron mass",)),
    "m_p": ("proton mass", 1.67262192595e-27, "kg", "CODATA 2022", ("proton mass",)),
    "m_n": ("neutron mass", 1.67492750056e-27, "kg", "CODATA 2022", ("neutron mass",)),
    "u": ("atomic mass constant", 1.66053906892e-27, "kg", "CODATA 2022", ("dalton", "amu", "atomic mass unit")),
    "eps0": ("vacuum electric permittivity", _eps0, "F/m", "CODATA 2022",
             ("epsilon0", "epsilon_0", "permittivity of free space", "vacuum permittivity")),
    "mu0": ("vacuum magnetic permeability", _mu0, "N/A2", "CODATA 2022",
            ("mu_0", "permeability of free space", "vacuum permeability")),
    "Z0": ("characteristic impedance of vacuum", math.sqrt(_mu0 / _eps0), "ohm", "derived (sqrt(mu0/eps0))",
           ("impedance of free space", "z_0")),
    "k_e": ("Coulomb constant", 1 / (4 * math.pi * _eps0), "N*m2/C2", "derived (1/(4 pi eps0))",
            ("coulomb constant", "electric constant")),
    "alpha": ("fine-structure constant", 7.2973525643e-3, "1", "CODATA 2022", ("fine structure constant",)),
    "sigma": ("Stefan-Boltzmann constant", 2 * math.pi ** 5 * _kB ** 4 / (15 * _h ** 3 * _c ** 2), "W/(m2*K4)",
              "derived, exact", ("stefan boltzmann", "stefan-boltzmann")),
    "b_wien": ("Wien displacement constant", 2.897771955e-3, "m*K", "CODATA 2018", ("wien", "wien displacement")),
    "a0": ("Bohr radius", 5.29177210544e-11, "m", "CODATA 2022", ("bohr radius",)),
    "R_inf": ("Rydberg constant", 10973731.568157, "1/m", "CODATA 2022", ("rydberg", "rydberg constant")),
    "mu_B": ("Bohr magneton", 9.2740100657e-24, "J/T", "CODATA 2022", ("bohr magneton",)),
    "eV": ("electronvolt", _e, "J", "exact", ("electron volt", "ev")),
    "atm": ("standard atmosphere", 101325.0, "Pa", "exact", ("atmosphere", "standard pressure")),
    "T0": ("zero Celsius in kelvin", 273.15, "K", "exact", ("zero celsius", "freezing point of water")),
    "V_T_300K": ("thermal voltage kT/q at 300 K", _kB * 300 / _e, "V", "derived (k_B*300/e)",
                 ("thermal voltage", "kt/q", "vt")),
}

# ---------------------------------------------------------------------------------------------------- eng_ref tables
# material -> (resistivity ohm*m at 20 C, temperature coefficient 1/K)
RESISTIVITY: dict[str, tuple[float, float]] = {
    "silver": (1.59e-8, 0.0038), "copper": (1.68e-8, 0.00393), "gold": (2.44e-8, 0.0034),
    "aluminium": (2.82e-8, 0.0039), "tungsten": (5.60e-8, 0.0045), "brass": (6.4e-8, 0.0015),
    "nickel": (6.99e-8, 0.006), "iron": (9.71e-8, 0.00651), "platinum": (1.06e-7, 0.003927),
    "tin": (1.09e-7, 0.0045), "solder_63_37": (1.45e-7, 0.0), "lead": (2.2e-7, 0.0042),
    "constantan": (4.9e-7, 0.00001), "stainless_304": (6.9e-7, 0.00094), "nichrome": (1.10e-6, 0.0004),
    "graphite": (3.5e-5, -0.0005), "silicon_intrinsic": (640.0, -0.075),
}
RESISTIVITY_ALIAS = {"aluminum": "aluminium", "al": "aluminium", "cu": "copper", "ag": "silver", "au": "gold",
                     "w": "tungsten", "ni": "nickel", "fe": "iron", "pt": "platinum", "sn": "tin", "pb": "lead",
                     "solder": "solder_63_37", "stainless": "stainless_304", "steel": "stainless_304",
                     "carbon": "graphite", "silicon": "silicon_intrinsic"}

# material -> (relative permittivity, note)
DIELECTRICS: dict[str, tuple[float, str]] = {
    "vacuum": (1.0, "by definition"), "air": (1.0006, "dry air, 1 atm"), "ptfe": (2.1, "Teflon"),
    "polyethylene": (2.25, ""), "paper": (3.0, "approx"), "silicon_dioxide": (3.9, "thermal oxide"),
    "rogers_ro4003c": (3.38, "datasheet, 10 GHz"), "rogers_ro4350b": (3.48, "datasheet, 10 GHz"),
    "polyimide": (3.4, "Kapton, approx"), "fr4": (4.5, "typical 4.2-4.8 depending on resin content and frequency"),
    "glass": (5.5, "approx; 4-7 depending on type"), "mica": (5.4, "approx"), "alumina": (9.8, "96% Al2O3"),
    "silicon": (11.7, ""), "gaas": (12.9, ""), "water": (80.0, "20 C, low frequency"),
}
DIELECTRIC_ALIAS = {"teflon": "ptfe", "fr_4": "fr4", "pcb": "fr4", "kapton": "polyimide", "pe": "polyethylene",
                    "sio2": "silicon_dioxide", "oxide": "silicon_dioxide", "ro4003c": "rogers_ro4003c",
                    "ro4350b": "rogers_ro4350b", "al2o3": "alumina", "ceramic": "alumina", "gallium_arsenide": "gaas"}

# AWG: chassis-wiring rule-of-thumb ampacity (A, single copper conductor, free air). Approximate, NOT code-compliant.
AWG_AMPACITY: dict[int, float] = {10: 55.0, 12: 41.0, 14: 32.0, 16: 22.0, 18: 16.0, 20: 11.0, 22: 7.0, 24: 3.5,
                                  26: 2.2, 28: 1.4, 30: 0.86}
COPPER_RHO_20C = 1.68e-8


def awg_diameter_mm(n: int) -> float:
    return 0.127 * 92 ** ((36 - n) / 39)


# Digilent Basys 3 FPGA (Xilinx Artix-7 XC7A35T-1CPG236C), datasheet DS180 / board reference manual.
BASYS3: dict[str, str] = {
    "fpga": "Xilinx Artix-7 XC7A35T-1CPG236C", "logic_cells": "33,280", "slices": "5,200 (4 LUT6 + 8 FF each)",
    "luts": "20,800", "flip_flops": "41,600", "block_ram": "1,800 Kb (50 x 36 Kb)",
    "dsp48e1": "90 slices (25x18 MAC)", "clock_mgmt": "5 CMTs (1 MMCM + 1 PLL each)",
    "xadc": "1 (12-bit, 1 MSPS)", "system_clock": "100 MHz oscillator (W5)",
    "user_io": "16 switches, 16 LEDs, 5 buttons, 4-digit 7-segment, VGA, USB-HID, USB-UART, 4 Pmod",
    "config": "QSPI flash 32 Mb, JTAG",
}

NOTES = {
    "awg_ampacity": "chassis-wiring rule of thumb for one copper conductor in free air; bundled or enclosed wire "
                    "carries much less. Use NEC/UL tables or the wire datasheet for anything safety-critical.",
    "resistivity": "values at 20 C; alloys vary with composition; use as design estimates",
    "dielectrics": "relative permittivity at low frequency unless noted; real boards and parts vary",
    "constants": "CODATA 2022 where measured; SI-defining constants are exact",
    "basys3": "from the Xilinx DS180 datasheet and Digilent Basys 3 reference manual; confirm against your board revision",
}
