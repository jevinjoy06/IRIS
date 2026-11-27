"""ee_calc (W6-01): pure local electronics and maths helpers.

Tools: ``ee_calc`` (16 kinds), ``fixed_point``, ``bits_tool``, ``constants``, ``eng_ref``.

Pure computation on the arguments and the offline tables in ``eng_data``: no network, no files, no processes, so every
tool is ``read_only`` / local. Every ``ee_calc`` result carries ``formula`` (the equations used) and ``inputs`` (the
parsed numbers, in SI) so the answer can be checked by hand. Unit conversion goes through ``calc.convert``.
"""
from __future__ import annotations

import logging
import math
import re
from fractions import Fraction

from hub.tools import calc, eng_data as D, policy_decl

log = logging.getLogger("iris.tools.ee_calc")

TOOL_NAMES = ("ee_calc", "fixed_point", "bits_tool", "constants", "eng_ref")
MAX_LIST = 1000
MAX_BYTES = 65536
MAX_DUMP = 4096


class EeError(Exception):
    """Expected, user-facing failure (bad argument, out of range)."""


# ====================================================================================================== number helpers
_PREFIX = {"": 1.0, "p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "k": 1e3, "K": 1e3,
           "M": 1e6, "G": 1e9, "T": 1e12}
_SI_RE = re.compile(
    r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(meg|MEG|Meg|[pnuµμmkKMGT]?)\s*"
    r"((?i:ohms?|f|h|v|a|hz|w|s|db|dbm)|Ω)?\s*$")


def num(params: dict, key: str, *, required: bool = True, positive: bool = False, default: float | None = None,
        nonneg: bool = False) -> float | None:
    """Parse ``params[key]`` as a finite float. Accepts 4.7k, 10uF, 2.2Meg, 100n, 1e-6 style strings."""
    v = params.get(key)
    if v is None or v == "":
        if default is not None:
            return float(default)
        if required:
            raise EeError(f"missing parameter '{key}'")
        return None
    if isinstance(v, bool):
        raise EeError(f"'{key}' must be a number")
    if isinstance(v, (int, float)):
        x = float(v)
    else:
        sv = str(v)
        if len(sv) > 64:  # SA-W6-A H1: cap before matching
            raise EeError(f"'{key}' is too long to be a number")
        m = _SI_RE.match(sv)
        if not m:
            raise EeError(f"'{key}' = {str(v)[:40]!r} is not a number (examples: 4700, 4.7k, 10u, 2.2Meg)")
        mant, pre = m.group(1), m.group(2)
        x = float(mant) * (1e6 if pre.lower() == "meg" else _PREFIX[pre])
    if math.isnan(x) or math.isinf(x):
        raise EeError(f"'{key}' must be finite")
    if positive and x <= 0:
        raise EeError(f"'{key}' must be greater than zero")
    if nonneg and x < 0:
        raise EeError(f"'{key}' must not be negative")
    return x


def _r(x: float, sig: int = 6) -> float:
    if x == 0 or math.isnan(x) or math.isinf(x):
        return x
    return float(f"{x:.{sig}g}")


_ENG = [(1e12, "T"), (1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "u"), (1e-9, "n"),
        (1e-12, "p")]


def si(x: float, unit: str = "") -> str:
    """4700 -> '4.7 kohm' style engineering string."""
    if x == 0 or math.isnan(x) or math.isinf(x):
        return f"{x:g} {unit}".strip()
    ax = abs(x)
    for f, p in _ENG:
        if ax >= f * 0.9999999:
            return f"{_r(x / f, 4):g} {p}{unit}".strip()
    return f"{x:.3g} {unit}".strip()


def _out(kind: str, formula: list[str], inputs: dict, results: dict, summary: str, notes: list[str] | None = None) -> dict:
    out = {"ok": True, "kind": kind, "formula": formula,
           "inputs": {k: (_r(v) if isinstance(v, float) else v) for k, v in inputs.items()},
           "results": {k: (_r(v) if isinstance(v, float) else v) for k, v in results.items()}, "summary": summary}
    if notes:
        out["notes"] = notes
    return out


def _convert_len(value: float, frm: str, to: str) -> float:
    res = calc.convert(value, frm, to)
    if not res.get("ok"):
        raise EeError(str(res.get("error", "unit conversion failed")))
    return float(res["result"])


# ====================================================================================================== ee_calc kinds
def _ohms_law(p: dict) -> dict:
    vals = {k: num(p, k, required=False) for k in ("v", "i", "r", "p")}
    given = {k: v for k, v in vals.items() if v is not None}
    if len(given) != 2:
        raise EeError("ohms_law needs exactly two of v (volts), i (amps), r (ohms), p (watts)")
    v, i, r, pw = vals["v"], vals["i"], vals["r"], vals["p"]
    for k in ("r", "p"):
        if vals[k] is not None and vals[k] <= 0:
            raise EeError(f"'{k}' must be greater than zero")
    ks = set(given)
    if ks == {"v", "i"}:
        if i == 0:
            raise EeError("i must not be zero when solving r")
        r, pw = v / i, v * i
    elif ks == {"v", "r"}:
        i, pw = v / r, v * v / r
    elif ks == {"i", "r"}:
        v, pw = i * r, i * i * r
    elif ks == {"v", "p"}:
        if v == 0:
            raise EeError("v must not be zero when p is given")
        i, r = pw / v, v * v / pw
    elif ks == {"i", "p"}:
        if i == 0:
            raise EeError("i must not be zero when p is given")
        v, r = pw / i, pw / (i * i)
    else:                                                                    # r, p
        v, i = math.sqrt(pw * r), math.sqrt(pw / r)
    return _out("ohms_law", ["V = I*R", "P = V*I = I^2*R = V^2/R"], given, {"v": v, "i": i, "r": r, "p": pw},
                f"V={si(v, 'V')}, I={si(i, 'A')}, R={si(r, 'ohm')}, P={si(pw, 'W')}")


def _voltage_divider(p: dict) -> dict:
    vin = num(p, "vin")
    r1 = num(p, "r1", required=False, positive=True)
    r2 = num(p, "r2", required=False, positive=True)
    vout = num(p, "vout", required=False)
    rload = num(p, "rload", required=False, positive=True)
    f = ["Vout = Vin * R2 / (R1 + R2)", "with a load: R2 is replaced by R2 || Rload = R2*Rload/(R2+Rload)"]
    if vout is None:
        if r1 is None or r2 is None:
            raise EeError("give vin, r1 and r2 (to find vout) or vin, vout and one of r1/r2 (to find the other)")
        r2e = r2 * rload / (r2 + rload) if rload else r2
        vo = vin * r2e / (r1 + r2e)
        res = {"vout": vo, "current_a": vin / (r1 + r2e), "ratio": vo / vin if vin else 0.0}
        inp = {"vin": vin, "r1": r1, "r2": r2}
        if rload:
            inp["rload"] = rload
            res["vout_unloaded"] = vin * r2 / (r1 + r2)
        return _out("voltage_divider", f, inp, res, f"Vout = {si(vo, 'V')}")
    if vin == 0 or not (0 < vout / vin < 1):
        raise EeError("vout must be between 0 and vin (exclusive) for a resistive divider")
    if (r1 is None) == (r2 is None):
        raise EeError("give exactly one of r1 / r2 when solving from vout")
    ratio = vout / vin
    if r1 is not None:
        r2s = r1 * ratio / (1 - ratio)
        res = {"r2": r2s}
        inp = {"vin": vin, "vout": vout, "r1": r1}
        f = ["R2 = R1 * Vout / (Vin - Vout)"]
    else:
        r1s = r2 * (1 - ratio) / ratio
        res = {"r1": r1s}
        inp = {"vin": vin, "vout": vout, "r2": r2}
        f = ["R1 = R2 * (Vin - Vout) / Vout"]
    key = "r2" if "r2" in res else "r1"
    e24 = _nearest_series(res[key], "E24")
    res["nearest_e24"] = e24["nearest"]
    return _out("voltage_divider", f, inp, res, f"{key.upper()} = {si(res[key], 'ohm')} (nearest E24 {si(e24['nearest'], 'ohm')})")


def _rc_filter(p: dict) -> dict:
    r = num(p, "r", required=False, positive=True)
    c = num(p, "c", required=False, positive=True)
    fc = num(p, "fc", required=False, positive=True)
    f = ["tau = R*C", "fc = 1/(2*pi*R*C)", "rise time 10-90% = 2.197*tau", "time to 99% = 4.605*tau"]
    inp: dict = {}
    if fc is not None and (r is None) != (c is None):
        if r is not None:
            c = 1 / (2 * math.pi * r * fc)
        else:
            r = 1 / (2 * math.pi * c * fc)
        f.append("solving: C = 1/(2*pi*R*fc) or R = 1/(2*pi*C*fc)")
        inp = {"fc": fc, "r": r if p.get("r") is not None else None, "c": c if p.get("c") is not None else None}
        inp = {k: v for k, v in inp.items() if v is not None}
    elif r is not None and c is not None and fc is None:
        inp = {"r": r, "c": c}
    else:
        raise EeError("rc_filter needs r and c, or fc plus one of r/c")
    tau = r * c
    fcalc = 1 / (2 * math.pi * tau)
    res = {"r": r, "c": c, "tau_s": tau, "fc_hz": fcalc, "rise_10_90_s": 2.197 * tau, "settle_99_s": 4.605 * tau}
    return _out("rc_filter", f, inp, res, f"tau={si(tau, 's')}, fc={si(fcalc, 'Hz')} (R={si(r, 'ohm')}, C={si(c, 'F')})")


def _rl_circuit(p: dict) -> dict:
    r, ll = num(p, "r", positive=True), num(p, "l", positive=True)
    tau = ll / r
    fc = r / (2 * math.pi * ll)
    return _out("rl_circuit", ["tau = L/R", "fc = R/(2*pi*L)"], {"r": r, "l": ll},
                {"tau_s": tau, "fc_hz": fc, "settle_99_s": 4.605 * tau},
                f"tau={si(tau, 's')}, fc={si(fc, 'Hz')}")


def _nearest_series(value: float, series: str) -> dict:
    s = D.E_SERIES[series]
    dec = math.floor(math.log10(value))
    cands = []
    for d in (dec - 1, dec, dec + 1):
        cands.extend(round(m * 10 ** d, 12) for m in s)
    cands.sort()
    below = max([c for c in cands if c <= value * (1 + 1e-12)], default=cands[0])
    above = min([c for c in cands if c >= value * (1 - 1e-12)], default=cands[-1])
    nearest = min(cands, key=lambda c: abs(math.log(c / value)))
    return {"nearest": nearest, "below": below, "above": above, "error_pct": (nearest - value) / value * 100}


def _e_series(p: dict) -> dict:
    v = num(p, "value", positive=True)
    series = str(p.get("series") or "E24").upper()
    if series not in D.E_SERIES:
        raise EeError(f"series must be one of {', '.join(D.E_SERIES)}")
    n = _nearest_series(v, series)
    return _out("e_series_nearest",
                [f"{series} decade values scaled by powers of 10; nearest is by ratio (log distance)"],
                {"value": v, "series": series},
                {"nearest": n["nearest"], "next_lower": n["below"], "next_higher": n["above"],
                 "error_pct": n["error_pct"]},
                f"nearest {series} to {si(v)} is {si(n['nearest'])} ({n['error_pct']:+.2f}%); "
                f"neighbours {si(n['below'])} / {si(n['above'])}")


def _led_resistor(p: dict) -> dict:
    vs, vf, i = num(p, "vs", positive=True), num(p, "vf", positive=True), num(p, "i", positive=True)
    if vs <= vf:
        raise EeError("supply voltage vs must be greater than the LED forward voltage vf")
    r = (vs - vf) / i
    series = str(p.get("series") or "E24").upper()
    if series not in D.E_SERIES:
        raise EeError(f"series must be one of {', '.join(D.E_SERIES)}")
    rn = _nearest_series(r, series)["above"]            # round UP so the LED current never exceeds the target
    iact = (vs - vf) / rn
    return _out("led_resistor", ["R = (Vs - Vf) / I", "P_R = I^2 * R", "choose the next standard value up (safe side)"],
                {"vs": vs, "vf": vf, "i": i},
                {"r_exact": r, f"r_{series.lower()}_up": rn, "actual_current_a": iact,
                 "resistor_power_w": iact * iact * rn, "led_power_w": vf * iact},
                f"R = {si(r, 'ohm')}; use {si(rn, 'ohm')} ({series}) giving {si(iact, 'A')}",
                ["pick a resistor rated at least 2x the dissipation"])


def _opamp_gain(p: dict) -> dict:
    cfg = str(p.get("config") or "inverting").lower().replace("-", "_").replace(" ", "_")
    cfg = {"non_inverting": "noninverting"}.get(cfg, cfg)
    if cfg not in ("inverting", "noninverting"):
        raise EeError("config must be 'inverting' or 'noninverting'")
    rf = num(p, "rf", positive=True)
    rg = num(p, "rin", required=False, positive=True) or num(p, "rg", required=False, positive=True)
    if rg is None:
        raise EeError("give rin (or rg): the input / ground-leg resistor")
    gain = -rf / rg if cfg == "inverting" else 1 + rf / rg
    ng = rf / rg + 1
    res = {"gain": gain, "gain_db": 20 * math.log10(abs(gain)), "noise_gain": ng}
    inp = {"config": cfg, "rf": rf, "rin": rg}
    gbw = num(p, "gbw_hz", required=False, positive=True)
    if gbw:
        inp["gbw_hz"] = gbw
        res["bandwidth_3db_hz"] = gbw / ng
    f = ["inverting: G = -Rf/Rin" if cfg == "inverting" else "non-inverting: G = 1 + Rf/Rg",
         "G_dB = 20*log10(|G|)", "bandwidth ~ GBW / (1 + Rf/Rin)"]
    return _out("opamp_gain", f, inp, res, f"gain {gain:.4g} ({res['gain_db']:.2f} dB)")


def _timer_555(p: dict) -> dict:
    mode = str(p.get("mode") or "astable").lower()
    c = num(p, "c", positive=True)
    if mode == "monostable":
        r = num(p, "r", positive=True)
        t = 1.1 * r * c
        return _out("timer_555", ["monostable: t = 1.1*R*C"], {"mode": mode, "r": r, "c": c}, {"pulse_s": t},
                    f"output pulse {si(t, 's')}")
    if mode != "astable":
        raise EeError("mode must be 'astable' or 'monostable'")
    r1, r2 = num(p, "r1", positive=True), num(p, "r2", positive=True)
    f = 1.44 / ((r1 + 2 * r2) * c)
    th, tl = 0.693 * (r1 + r2) * c, 0.693 * r2 * c
    return _out("timer_555", ["astable: f = 1.44/((R1+2*R2)*C)", "t_high = 0.693*(R1+R2)*C", "t_low = 0.693*R2*C",
                              "duty = (R1+R2)/(R1+2*R2)"],
                {"mode": mode, "r1": r1, "r2": r2, "c": c},
                {"freq_hz": f, "period_s": 1 / f, "t_high_s": th, "t_low_s": tl, "duty_pct": 100 * (r1 + r2) / (r1 + 2 * r2)},
                f"{si(f, 'Hz')}, duty {100 * (r1 + r2) / (r1 + 2 * r2):.1f}%")


def _color_code(p: dict) -> dict:
    bands = p.get("bands")
    if bands:
        if not isinstance(bands, list) or len(bands) not in (4, 5):
            raise EeError("bands must be a list of 4 or 5 colour names")
        names = [D.COLOR_ALIAS.get(str(b).strip().lower(), str(b).strip().lower()) for b in bands]
        nd = len(names) - 2
        try:
            digits = [D.COLOR_DIGIT[n] for n in names[:nd]]
            exp = D.COLOR_MULT[names[nd]]
            tol = D.COLOR_TOL[names[nd + 1]]
        except KeyError as e:
            raise EeError(f"unknown or misplaced colour {e.args[0]!r}") from None
        mant = int("".join(map(str, digits)))
        value = mant * 10.0 ** exp
        return _out("resistor_color_code",
                    [f"value = digits({nd}) x 10^multiplier; tolerance from the last band"],
                    {"bands": names}, {"ohms": value, "tolerance_pct": tol},
                    f"{si(value, 'ohm')} +/-{tol:g}%")
    v = num(p, "value", positive=True)
    nb = int(num(p, "band_count", default=4))
    if nb not in (4, 5):
        raise EeError("band_count must be 4 or 5")
    tol = num(p, "tolerance_pct", default=5.0)
    nd = nb - 2
    exp = math.floor(math.log10(v)) - (nd - 1)
    mant = round(v / 10 ** exp)
    if mant >= 10 ** nd:
        mant //= 10
        exp += 1
    if abs(mant * 10.0 ** exp - v) > 1e-9 * v:
        raise EeError(f"{si(v, 'ohm')} needs more than {nd} significant digits; try band_count=5")
    inv_d = {n: k for k, n in D.COLOR_DIGIT.items()}
    inv_m = {n: k for k, n in D.COLOR_MULT.items()}
    if exp not in inv_m:
        raise EeError("value is outside the multiplier colour range (x0.01 to x1e9)")
    tol_c = next((k for k, t in D.COLOR_TOL.items() if abs(t - tol) < 1e-9), None)
    if tol_c is None:
        raise EeError(f"no colour for tolerance {tol:g}% (use one of {sorted(set(D.COLOR_TOL.values()))})")
    out_bands = [inv_d[int(d)] for d in str(mant).zfill(nd)] + [inv_m[exp], tol_c]
    return _out("resistor_color_code", ["digits = significant digits; multiplier = 10^exp"],
                {"value": v, "band_count": nb, "tolerance_pct": tol}, {"bands": out_bands},
                f"{si(v, 'ohm')} = " + ", ".join(out_bands))


def _db_convert(p: dict) -> dict:
    keys = ("db", "voltage_ratio", "power_ratio", "dbm", "mw")
    given = {k: num(p, k) for k in keys if p.get(k) is not None}
    if len(given) != 1:
        raise EeError("give exactly one of db, voltage_ratio, power_ratio, dbm, mw")
    (k, v), = given.items()
    if k == "db":
        res = {"voltage_ratio": 10 ** (v / 20), "power_ratio": 10 ** (v / 10)}
    elif k in ("voltage_ratio", "power_ratio", "mw"):
        if v <= 0:
            raise EeError(f"{k} must be greater than zero")
        res = ({"db": 20 * math.log10(v)} if k == "voltage_ratio" else {"db": 10 * math.log10(v)} if k == "power_ratio"
               else {"dbm": 10 * math.log10(v)})
    else:
        res = {"mw": 10 ** (v / 10), "w": 10 ** (v / 10) / 1000}
    return _out("db_convert", ["dB = 20*log10(Vratio) = 10*log10(Pratio)", "dBm = 10*log10(P / 1 mW)"],
                given, res, ", ".join(f"{a}={_r(b, 5):g}" for a, b in res.items()))


def _adc_lsb(p: dict) -> dict:
    bits = int(num(p, "bits", positive=True))
    if not 1 <= bits <= 32:
        raise EeError("bits must be 1 to 32")
    vref = num(p, "vref", positive=True)
    lsb = vref / 2 ** bits
    res = {"levels": 2 ** bits, "lsb_v": lsb, "quantisation_error_pk_v": lsb / 2,
           "ideal_snr_db": 6.02 * bits + 1.76}
    inp = {"bits": bits, "vref": vref}
    vin = num(p, "vin", required=False)
    if vin is not None:
        code = min(2 ** bits - 1, max(0, int(vin / lsb)))
        res["code_for_vin"] = code
        res["code_hex"] = f"0x{code:X}"
        inp["vin"] = vin
    code_in = p.get("code")
    if code_in is not None:
        cv = int(num(p, "code"))
        if not 0 <= cv < 2 ** bits:
            raise EeError("code is outside the ADC range")
        res["voltage_for_code"] = cv * lsb
        inp["code"] = cv
    return _out("adc_lsb", ["LSB = Vref / 2^N (unipolar, floor quantiser)", "code = floor(Vin/LSB)",
                            "ideal SNR = 6.02*N + 1.76 dB"], inp, res, f"LSB = {si(lsb, 'V')} ({2 ** bits} levels)")


def _trace_width(p: dict) -> dict:
    cur = num(p, "current_a", positive=True)
    dt = num(p, "temp_rise_c", default=10.0)
    oz = num(p, "copper_oz", default=1.0)
    layer = str(p.get("layer") or "external").lower()
    if dt <= 0 or oz <= 0:
        raise EeError("temp_rise_c and copper_oz must be greater than zero")
    if layer not in ("external", "internal"):
        raise EeError("layer must be 'external' or 'internal'")
    k = 0.048 if layer == "external" else 0.024
    area_mil2 = (cur / (k * dt ** 0.44)) ** (1 / 0.725)
    thick_mil = oz * 1.378
    width_mil = area_mil2 / thick_mil
    width_mm = _convert_len(width_mil / 1000.0, "in", "mm")
    notes = ["IPC-2221 curves are valid for roughly 0-35 A, 10-100 C rise and 0.5-3 oz copper; "
             "add margin and check IPC-2152 for tight designs"]
    if cur > 35 or not 10 <= dt <= 100:
        notes.append("WARNING: inputs are outside the validated IPC-2221 range")
    return _out("trace_width_ipc2221",
                ["I = k * dT^0.44 * A^0.725  (A in mil^2, I in A, dT in C; k=0.048 external, 0.024 internal)",
                 "A = (I / (k*dT^0.44))^(1/0.725)", "width = A / thickness; 1 oz copper = 1.378 mil"],
                {"current_a": cur, "temp_rise_c": dt, "copper_oz": oz, "layer": layer},
                {"width_mil": width_mil, "width_mm": width_mm, "area_mil2": area_mil2},
                f"{width_mm:.3g} mm ({width_mil:.3g} mil) for {si(cur, 'A')}, {dt:g} C rise, {oz:g} oz {layer}", notes)


def _i2s(p: dict) -> dict:
    slot = int(num(p, "bits_per_slot", default=32))
    ch = int(num(p, "channels", default=2))
    mult = int(num(p, "mclk_multiple", default=256))
    if not (1 <= slot <= 64 and 1 <= ch <= 8 and mult in (64, 128, 192, 256, 384, 512, 768, 1024)):
        raise EeError("bits_per_slot 1-64, channels 1-8, mclk_multiple one of 64/128/192/256/384/512/768/1024")
    fs = num(p, "sample_rate_hz", required=False, positive=True)
    bclk_in = num(p, "bclk_hz", required=False, positive=True)
    if (fs is None) == (bclk_in is None):
        raise EeError("give exactly one of sample_rate_hz or bclk_hz")
    if fs is None:
        fs = bclk_in / (slot * ch)
    bclk = fs * slot * ch
    inp = {"sample_rate_hz": fs, "bits_per_slot": slot, "channels": ch, "mclk_multiple": mult}
    return _out("i2s_clocks", ["LRCLK (WS) = fs", "BCLK = fs * bits_per_slot * channels", "MCLK = fs * multiple"],
                inp, {"lrclk_hz": fs, "bclk_hz": bclk, "mclk_hz": fs * mult, "bclk_cycles_per_frame": slot * ch,
                      "bit_period_ns": 1e9 / bclk},
                f"fs={si(fs, 'Hz')}, BCLK={si(bclk, 'Hz')}, MCLK({mult}fs)={si(fs * mult, 'Hz')}")


def _resonance(p: dict) -> dict:
    ll, c = num(p, "l", positive=True), num(p, "c", positive=True)
    f0 = 1 / (2 * math.pi * math.sqrt(ll * c))
    z0 = math.sqrt(ll / c)
    res = {"f0_hz": f0, "z0_ohm": z0, "omega0_rad_s": 2 * math.pi * f0}
    inp = {"l": ll, "c": c}
    r = num(p, "r", required=False, positive=True)
    if r:
        q = z0 / r
        res.update({"q_series": q, "bandwidth_hz": f0 / q})
        inp["r"] = r
    return _out("resonance_lc", ["f0 = 1/(2*pi*sqrt(L*C))", "Z0 = sqrt(L/C)", "Q (series) = Z0/R; BW = f0/Q"],
                inp, res, f"f0 = {si(f0, 'Hz')}, Z0 = {si(z0, 'ohm')}")


def _series_parallel(p: dict) -> dict:
    vals = p.get("values")
    if not isinstance(vals, list) or not 2 <= len(vals) <= 50:
        raise EeError("values must be a list of 2 to 50 numbers")
    xs = [num({"v": v}, "v", positive=True) for v in vals]
    comp = str(p.get("component") or "resistor").lower()
    if comp not in ("resistor", "capacitor", "inductor"):
        raise EeError("component must be resistor, capacitor or inductor")
    ssum, sinv = sum(xs), 1 / sum(1 / x for x in xs)
    if comp == "capacitor":
        ser, par, f = sinv, ssum, ["capacitors: series 1/C = sum(1/Ci); parallel C = sum(Ci)"]
        unit = "F"
    else:
        ser, par, f = ssum, sinv, ["series R = sum(Ri); parallel 1/R = sum(1/Ri) (same for inductors, no coupling)"]
        unit = "ohm" if comp == "resistor" else "H"
    return _out("series_parallel", f, {"component": comp, "values": xs}, {"series": ser, "parallel": par},
                f"series {si(ser, unit)}, parallel {si(par, unit)}")


def _reactance(p: dict) -> dict:
    fr = num(p, "freq_hz", positive=True)
    c, ll = num(p, "c", required=False, positive=True), num(p, "l", required=False, positive=True)
    if c is None and ll is None:
        raise EeError("give c and/or l")
    w = 2 * math.pi * fr
    res: dict = {}
    inp: dict = {"freq_hz": fr}
    if c is not None:
        res["xc_ohm"] = 1 / (w * c)
        inp["c"] = c
    if ll is not None:
        res["xl_ohm"] = w * ll
        inp["l"] = ll
    return _out("reactance", ["Xc = 1/(2*pi*f*C)", "Xl = 2*pi*f*L"], inp, res,
                ", ".join(f"{k.upper()[:2]}={si(v, 'ohm')}" for k, v in res.items()))


KINDS = {
    "ohms_law": _ohms_law, "voltage_divider": _voltage_divider, "rc_filter": _rc_filter, "rl_circuit": _rl_circuit,
    "led_resistor": _led_resistor, "opamp_gain": _opamp_gain, "timer_555": _timer_555, "e_series_nearest": _e_series,
    "resistor_color_code": _color_code, "db_convert": _db_convert, "adc_lsb": _adc_lsb,
    "trace_width_ipc2221": _trace_width, "i2s_clocks": _i2s, "resonance_lc": _resonance,
    "series_parallel": _series_parallel, "reactance": _reactance,
}


def ee_calc(args: dict) -> dict:
    kind = str(args.get("kind") or "").strip().lower()
    if kind not in KINDS:
        raise EeError(f"kind must be one of: {', '.join(KINDS)}")
    params = args.get("params")
    if not isinstance(params, dict):
        params = {k: v for k, v in args.items() if k not in ("kind", "params")}
    return KINDS[kind](params)


# ====================================================================================================== fixed_point
def _fx_format(a: dict) -> tuple[int, int, bool]:
    bits = int(num(a, "total_bits", default=16))
    frac = int(num(a, "frac_bits", default=bits - 1 if a.get("signed", True) else bits))
    signed = a.get("signed", True)
    if not isinstance(signed, bool):
        raise EeError("signed must be true or false")
    if not 2 <= bits <= 64:
        raise EeError("total_bits must be 2 to 64")
    if not 0 <= frac <= bits + 32:
        raise EeError("frac_bits must be 0 to total_bits+32")
    return bits, frac, signed


def _fx_limits(bits: int, signed: bool) -> tuple[int, int]:
    return (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1)


def _fx_round(x: Fraction, mode: str) -> int:
    if mode == "floor":
        return math.floor(x)
    if mode == "trunc":
        return math.trunc(x)
    if mode == "nearest":                                                    # half away from zero
        return int(math.floor(abs(x) + Fraction(1, 2))) * (1 if x >= 0 else -1)
    raise EeError("rounding must be nearest, floor or trunc")


def _fx_quant(v: float, bits: int, frac: int, signed: bool, mode: str, saturate: bool) -> dict:
    lo, hi = _fx_limits(bits, signed)
    ideal = _fx_round(Fraction(v) * (1 << frac), mode) if frac >= 0 else 0
    raw, sat = ideal, False
    if ideal < lo or ideal > hi:
        if not saturate:
            raise EeError(f"{v:g} does not fit Q format ({lo}..{hi} raw); set saturate=true to clip")
        raw, sat = max(lo, min(hi, ideal)), True
    real = raw / (1 << frac)
    return {"raw": raw, "hex": f"0x{raw & ((1 << bits) - 1):0{(bits + 3) // 4}X}", "value": real, "error": real - v,
            "saturated": sat}


def _parse_raw(v: object, bits: int, signed: bool) -> int:
    if isinstance(v, bool):
        raise EeError("raw must be an integer or a 0x hex string")
    if isinstance(v, int):
        raw = v
    elif isinstance(v, str):
        s = v.strip().replace("_", "")
        try:
            raw = int(s, 16) if s.lower().startswith("0x") else int(s, 10)
        except ValueError:
            raise EeError(f"raw {s[:30]!r} is not an integer or 0x hex string") from None
        if s.lower().startswith("0x"):
            if raw >= 1 << bits:
                raise EeError("hex pattern is wider than total_bits")
            if signed and raw >= 1 << (bits - 1):
                raw -= 1 << bits
    else:
        raise EeError("raw must be an integer or a 0x hex string")
    lo, hi = _fx_limits(bits, signed)
    if not lo <= raw <= hi:
        raise EeError(f"raw {raw} is outside {lo}..{hi} for this format")
    return raw


def fixed_point(args: dict) -> dict:
    op = str(args.get("op") or "to_fixed").lower()
    bits, frac, signed = _fx_format(args)
    mode = str(args.get("rounding") or "nearest").lower()
    sat = args.get("saturate", True)
    if not isinstance(sat, bool):
        raise EeError("saturate must be true or false")
    lo, hi = _fx_limits(bits, signed)
    lsb = 2.0 ** -frac
    fmt_info = {"total_bits": bits, "frac_bits": frac, "signed": signed, "rounding": mode, "saturate": sat}
    base = {"ok": True, "op": op, "format": fmt_info,
            "q_name": f"Q{bits - frac - (1 if signed else 0)}.{frac}" + (" signed" if signed else " unsigned")}
    if op == "range":
        return {**base, "formula": ["lsb = 2^-frac", "max = (2^(bits-1)-1)*lsb (signed)", "min = -2^(bits-1)*lsb"],
                "inputs": fmt_info, "results": {"min": lo * lsb, "max": hi * lsb, "lsb": lsb, "raw_min": lo,
                                                "raw_max": hi, "dynamic_range_db": 20 * math.log10(2 ** bits)},
                "summary": f"{base['q_name']}: {lo * lsb:g} to {hi * lsb:.10g}, step {lsb:g}"}
    if op == "to_fixed":
        v = num(args, "value")
        q = _fx_quant(v, bits, frac, signed, mode, sat)
        return {**base, "formula": ["raw = round(value * 2^frac)", "value_q = raw / 2^frac", "negative raw is stored "
                "as two's complement in total_bits"], "inputs": {**fmt_info, "value": v}, "results": q,
                "summary": f"{v:g} -> raw {q['raw']} ({q['hex']}) = {q['value']:.10g}"
                           + (" SATURATED" if q["saturated"] else "")}
    if op == "from_fixed":
        raw = _parse_raw(args.get("raw"), bits, signed)
        val = raw / (1 << frac)
        return {**base, "formula": ["value = raw / 2^frac"], "inputs": {**fmt_info, "raw": raw},
                "results": {"value": val, "raw": raw}, "summary": f"raw {raw} = {val:.10g}"}
    if op == "multiply":
        a, b = _parse_raw(args.get("a_raw"), bits, signed), _parse_raw(args.get("b_raw"), bits, signed)
        prod = a * b
        shifted = _fx_round(Fraction(prod, 1 << frac), mode)
        clipped = max(lo, min(hi, shifted))
        return {**base, "formula": ["full product has 2*frac fractional bits (width 2*total_bits)",
                                    "result = round(product / 2^frac), saturated to total_bits"],
                "inputs": {**fmt_info, "a_raw": a, "b_raw": b},
                "results": {"full_product_raw": prod, "full_product_frac_bits": 2 * frac, "result_raw": clipped,
                            "result_value": clipped / (1 << frac), "exact_value": prod / (1 << (2 * frac)),
                            "saturated": clipped != shifted},
                "summary": f"{a} x {b} = {prod} (Q{2 * frac} frac) -> raw {clipped} = {clipped / (1 << frac):.10g}"}
    if op in ("quantize_list", "suggest_format"):
        vals = args.get("values")
        if not isinstance(vals, list) or not 1 <= len(vals) <= MAX_LIST:
            raise EeError(f"values must be a list of 1 to {MAX_LIST} numbers")
        xs = [num({"v": v}, "v") for v in vals]
        peak = max(abs(x) for x in xs)
        if op == "suggest_format":
            # largest frac with peak (and the most-negative value for signed) still in range
            best = None
            for f in range(bits + 32, -1, -1):
                lo_f, hi_f = lo / (1 << f), hi / (1 << f)
                if all(lo_f <= x <= hi_f for x in xs):
                    best = f
                    break
            if best is None:
                raise EeError("values do not fit even with frac_bits=0; increase total_bits")
            return {**base, "formula": ["choose the largest frac_bits so min(values) and max(values) are in range"],
                    "inputs": {**fmt_info, "count": len(xs), "peak_abs": peak},
                    "results": {"frac_bits": best, "lsb": 2.0 ** -best, "min": min(xs), "max": max(xs)},
                    "summary": f"use frac_bits={best} (step {2.0 ** -best:g}) for total_bits={bits}"}
        rows = [_fx_quant(x, bits, frac, signed, mode, True) for x in xs]
        errs = [abs(r["error"]) for r in rows]
        return {**base, "formula": ["raw_i = round(x_i * 2^frac), saturated", "error_i = raw_i/2^frac - x_i"],
                "inputs": {**fmt_info, "count": len(xs)},
                "results": {"raw": [r["raw"] for r in rows], "hex": [r["hex"] for r in rows],
                            "max_abs_error": max(errs), "rms_error": math.sqrt(sum(e * e for e in errs) / len(errs)),
                            "saturated_indices": [i for i, r in enumerate(rows) if r["saturated"]],
                            "suggested_peak_fit": peak <= hi * lsb},
                "summary": f"{len(xs)} values quantised, max error {max(errs):.3g}, "
                           f"{sum(r['saturated'] for r in rows)} saturated"}
    raise EeError("op must be to_fixed, from_fixed, range, multiply, quantize_list or suggest_format")


# ====================================================================================================== bits_tool
def _crc_engine(name: str, data: bytes) -> int:
    width, poly, init, refl, xorout, _chk = D.CRCS[name]
    mask = (1 << width) - 1
    if refl:
        rpoly = int(f"{poly:0{width}b}"[::-1], 2)
        reg = int(f"{init:0{width}b}"[::-1], 2)
        for byte in data:
            reg ^= byte
            for _ in range(8):
                reg = (reg >> 1) ^ rpoly if reg & 1 else reg >> 1
    else:
        reg = init
        top = 1 << (width - 1)
        for byte in data:
            reg ^= byte << (width - 8)
            for _ in range(8):
                reg = ((reg << 1) ^ poly) & mask if reg & top else (reg << 1) & mask
    return (reg ^ xorout) & mask


def _int_arg(v: object, key: str = "value") -> int:
    if isinstance(v, bool) or v is None:
        raise EeError(f"'{key}' must be an integer")
    if isinstance(v, int):
        x = v
    elif isinstance(v, float) and v.is_integer():
        x = int(v)
    else:
        s = str(v).strip().replace("_", "").lower()
        neg = s.startswith("-")
        s = s.lstrip("+-")
        try:
            x = int(s, 0) if s.startswith(("0x", "0b", "0o")) else int(s, 10)
        except ValueError:
            raise EeError(f"'{key}' = {str(v)[:30]!r} is not an integer (decimal, 0x.., 0b.. or 0o..)") from None
        x = -x if neg else x
    if x.bit_length() > 256:
        raise EeError(f"'{key}' is too large (max 256 bits)")
    return x


def _data_bytes(a: dict) -> bytes:
    hx, txt = a.get("hex"), a.get("data")
    if (hx is None) == (txt is None):
        raise EeError("give exactly one of data (text) or hex (hex bytes)")
    if hx is not None:
        s = re.sub(r"[\s,:_-]|0x", "", str(hx))
        if len(s) % 2 or not re.fullmatch(r"[0-9a-fA-F]*", s):
            raise EeError("hex must be an even number of hex digits")
        b = bytes.fromhex(s)
    else:
        enc = str(a.get("encoding") or "utf-8").lower()
        if enc not in ("utf-8", "utf8", "ascii", "latin-1", "latin1", "utf-16-le", "utf-16-be"):
            raise EeError("encoding must be utf-8, ascii, latin-1, utf-16-le or utf-16-be")
        try:
            b = str(txt).encode(enc)
        except UnicodeEncodeError:
            raise EeError(f"text cannot be encoded as {enc}") from None
    if len(b) > MAX_BYTES:
        raise EeError(f"data is limited to {MAX_BYTES} bytes")
    return b


def _crc_name(raw: object) -> str:
    """'CRC-32', 'crc 32', 'CRC32', 'crc16 modbus' -> the catalogue key; unknown text is returned lower-cased."""
    low = str(raw or "crc32").lower().strip()
    if low in D.CRCS:
        return low
    squash = re.sub(r"[\s_-]+", "", low)
    for key in D.CRCS:
        if re.sub(r"[\s_-]+", "", key) in (squash, "crc" + squash):
            return key
    return low


def bits_tool(args: dict) -> dict:
    op = str(args.get("op") or "").lower().strip()
    # tolerate a model that puts the algorithm in op ("crc32") or leaves op out when it has text/hex to checksum
    if op not in ("hexdump", "convert", "endian", "twos_complement", "bit_info", "bit_field", "crc"):
        if op.startswith("crc") and (_crc_name(op) in D.CRCS or not args.get("algorithm")):
            args = {**args, "algorithm": args.get("algorithm") or op}
            op = "crc"
        elif not op and (args.get("data") is not None or args.get("hex") is not None):
            op = "crc"
    if op == "crc":
        name = _crc_name(args.get("algorithm"))
        if name not in D.CRCS:
            raise EeError(f"algorithm must be one of: {', '.join(D.CRCS)}")
        data = _data_bytes(args)
        w, poly, init, refl, xo, _ = D.CRCS[name]
        v = _crc_engine(name, data)
        return {"ok": True, "op": op, "algorithm": name,
                "formula": [f"CRC-{w}: poly=0x{poly:0{(w + 3) // 4}X} init=0x{init:0{(w + 3) // 4}X} "
                            f"reflect_in_out={refl} xorout=0x{xo:0{(w + 3) // 4}X}"],
                "inputs": {"bytes": len(data)}, "results": {"crc_hex": f"0x{v:0{(w + 3) // 4}X}", "crc_dec": v,
                                                           "width": w},
                "summary": f"{name} of {len(data)} bytes = 0x{v:0{(w + 3) // 4}X}"}
    if op == "hexdump":
        data = _data_bytes(args)[:MAX_DUMP]
        lines = []
        for off in range(0, len(data), 16):
            chunk = data[off:off + 16]
            hx = " ".join(f"{b:02x}" for b in chunk).ljust(47)
            asc = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
            lines.append(f"{off:08x}  {hx}  |{asc}|")
        return {"ok": True, "op": op, "formula": ["16 bytes per row: offset, hex, ASCII"],
                "inputs": {"bytes": len(data)}, "results": {"dump": lines}, "summary": f"{len(data)} bytes dumped"}
    if op == "convert":
        v = _int_arg(args.get("value"))
        width = int(num(args, "width", required=False, default=0) or 0) or None
        if width is not None and not 1 <= width <= 256:
            raise EeError("width must be 1 to 256 bits")
        pat = v
        if width is not None:
            if v < -(1 << (width - 1)) or v >= (1 << width):
                raise EeError(f"{v} does not fit in {width} bits")
            pat = v & ((1 << width) - 1)
        elif v < 0:
            raise EeError("give width to convert a negative number to a bit pattern")
        w = width or max(1, pat.bit_length())
        return {"ok": True, "op": op, "formula": ["negative values use two's complement at the given width"],
                "inputs": {"value": v, "width": width},
                "results": {"decimal": v, "hex": f"0x{pat:0{(w + 3) // 4}X}", "binary": f"0b{pat:0{w}b}",
                            "octal": f"0o{pat:o}", "unsigned": pat},
                "summary": f"{v} = 0x{pat:0{(w + 3) // 4}X} = 0b{pat:0{w}b}"}
    if op == "endian":
        v = _int_arg(args.get("value"))
        nb = int(num(args, "bytes", default=4))
        if not 1 <= nb <= 32:
            raise EeError("bytes must be 1 to 32")
        if v < 0 or v >= 1 << (8 * nb):
            raise EeError(f"value must be 0 to 2^{8 * nb}-1 for {nb} bytes")
        be, le = v.to_bytes(nb, "big"), v.to_bytes(nb, "little")
        return {"ok": True, "op": op, "formula": ["byte-swap: reverse the order of the bytes"],
                "inputs": {"value": v, "bytes": nb},
                "results": {"big_endian_bytes": be.hex(" "), "little_endian_bytes": le.hex(" "),
                            "swapped_value": f"0x{int.from_bytes(le, 'big'):0{2 * nb}X}",
                            "swapped_dec": int.from_bytes(le, "big")},
                "summary": f"BE {be.hex(' ')} / LE {le.hex(' ')}"}
    if op == "twos_complement":
        bits = int(num(args, "bits", positive=True))
        if not 1 <= bits <= 256:
            raise EeError("bits must be 1 to 256")
        lo, hi = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
        if args.get("pattern") is not None:
            pv = _int_arg(args["pattern"], "pattern")
            if pv < 0 or pv >= 1 << bits:
                raise EeError(f"pattern does not fit in {bits} bits")
            sv = pv - (1 << bits) if pv >> (bits - 1) else pv
            return {"ok": True, "op": op, "formula": ["signed = pattern - 2^N when the top bit is set"],
                    "inputs": {"pattern": pv, "bits": bits}, "results": {"signed": sv, "range": [lo, hi]},
                    "summary": f"0x{pv:X} as {bits}-bit signed = {sv}"}
        v = _int_arg(args.get("value"))
        if not lo <= v <= hi:
            raise EeError(f"{v} is outside the {bits}-bit signed range {lo}..{hi}")
        pat = v & ((1 << bits) - 1)
        return {"ok": True, "op": op, "formula": ["pattern = value mod 2^N"], "inputs": {"value": v, "bits": bits},
                "results": {"hex": f"0x{pat:0{(bits + 3) // 4}X}", "binary": f"0b{pat:0{bits}b}", "range": [lo, hi]},
                "summary": f"{v} = 0x{pat:0{(bits + 3) // 4}X} ({bits}-bit two's complement)"}
    if op == "bit_info":
        v = _int_arg(args.get("value"))
        if v < 0:
            raise EeError("value must not be negative (use twos_complement first)")
        width = int(num(args, "width", default=max(8, v.bit_length())))
        if not 1 <= width <= 256 or v >= 1 << width:
            raise EeError("width must be 1 to 256 and wide enough for the value")
        pos = [i for i in range(width) if v >> i & 1]
        return {"ok": True, "op": op, "formula": ["popcount = number of 1 bits; parity = popcount mod 2"],
                "inputs": {"value": v, "width": width},
                "results": {"popcount": len(pos), "parity": "odd" if len(pos) % 2 else "even",
                            "bit_length": v.bit_length(), "leading_zeros": width - v.bit_length(),
                            "trailing_zeros": (v & -v).bit_length() - 1 if v else width, "set_bits": pos,
                            "power_of_two": v > 0 and v & (v - 1) == 0},
                "summary": f"{len(pos)} bits set at {pos}"}
    if op == "bit_field":
        v = _int_arg(args.get("value"))
        hi_b, lo_b = int(num(args, "high")), int(num(args, "low"))
        if v < 0 or not 0 <= lo_b <= hi_b <= 255:
            raise EeError("need value >= 0 and 0 <= low <= high <= 255")
        n = hi_b - lo_b + 1
        f = (v >> lo_b) & ((1 << n) - 1)
        return {"ok": True, "op": op, "formula": ["field = (value >> low) & (2^(high-low+1) - 1)"],
                "inputs": {"value": v, "high": hi_b, "low": lo_b},
                "results": {"field": f, "hex": f"0x{f:X}", "binary": f"0b{f:0{n}b}", "width": n},
                "summary": f"bits [{hi_b}:{lo_b}] = {f} (0x{f:X})"}
    raise EeError("op must be crc, hexdump, convert, endian, twos_complement, bit_info or bit_field")


# ====================================================================================================== constants
def _norm(s: object) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def constants(args: dict) -> dict:
    q = _norm(args.get("name"))
    unit = str(args.get("unit") or "").strip()
    if not q or q in ("list", "all"):
        return {"ok": True, "formula": [], "inputs": {}, "note": D.NOTES["constants"],
                "results": {"constants": [{"key": k, "name": v[0], "value": v[1], "unit": v[2]}
                                          for k, v in D.CONSTANTS.items()]},
                "summary": f"{len(D.CONSTANTS)} constants"}
    hits = [k for k, v in D.CONSTANTS.items()
            if q == _norm(k) or q == _norm(v[0]) or q in {_norm(a) for a in v[4]}]
    if not hits:
        hits = [k for k, v in D.CONSTANTS.items() if q in _norm(v[0]) or any(q in _norm(a) for a in v[4])]
    if not hits:
        raise EeError(f"no constant matches {str(args.get('name'))[:40]!r}; use name='list' to see them all")
    rows = []
    for k in hits[:10]:
        nm, val, u, unc, _ = D.CONSTANTS[k]
        row = {"key": k, "name": nm, "value": val, "unit": u, "uncertainty": unc}
        if unit and len(hits) == 1:
            conv = calc.convert(val, u, unit)
            if conv and conv.get("ok"):
                row["converted"] = {"value": conv["result"], "unit": unit}
            else:
                row["convert_note"] = "unit conversion is only available for simple SI units (m, kg, Pa, J, K ...)"
        rows.append(row)
    return {"ok": True, "formula": [], "inputs": {"name": args.get("name")}, "note": D.NOTES["constants"],
            "results": {"constants": rows},
            "summary": "; ".join(f"{r['name']} = {r['value']:.10g} {r['unit']} ({r['uncertainty']})" for r in rows)}


# ====================================================================================================== eng_ref
TOPICS = ("resistivity", "awg", "dielectric", "e_series", "basys3")


def _alias(name: str, table: dict, aliases: dict) -> str | None:
    n = _norm(name).replace(" ", "_")
    n = aliases.get(n, n)
    if n in table:
        return n
    near = [k for k in table if n and n in k]
    return near[0] if len(near) == 1 else None


def eng_ref(args: dict) -> dict:
    topic = str(args.get("topic") or "").lower()
    q = args.get("query")
    if topic == "resistivity":
        if not q:
            rows = [{"material": k, "ohm_m": v[0], "tempco_per_k": v[1]} for k, v in D.RESISTIVITY.items()]
            return {"ok": True, "topic": topic, "results": {"materials": rows}, "note": D.NOTES["resistivity"],
                    "formula": ["R = rho * L / A", "rho(T) = rho20 * (1 + alpha*(T-20))"], "inputs": {},
                    "summary": f"{len(rows)} materials"}
        k = _alias(str(q), D.RESISTIVITY, D.RESISTIVITY_ALIAS)
        if not k:
            raise EeError(f"unknown material {str(q)[:30]!r}; leave query empty to list: {', '.join(D.RESISTIVITY)}")
        rho, alpha = D.RESISTIVITY[k]
        res = {"material": k, "resistivity_ohm_m": rho, "conductivity_s_m": 1 / rho, "tempco_per_k": alpha}
        inp = {"query": k}
        formula = ["R = rho * L / A", "rho(T) = rho20 * (1 + alpha*(T-20))"]
        length, area = num(args, "length_m", required=False, positive=True), num(args, "area_mm2", required=False, positive=True)
        if length and area:
            res["resistance_ohm_20c"] = rho * length / (area * 1e-6)
            inp.update({"length_m": length, "area_mm2": area})
        t = num(args, "temp_c", required=False)
        if t is not None:
            res["resistivity_at_temp"] = rho * (1 + alpha * (t - 20))
            inp["temp_c"] = t
        return {"ok": True, "topic": topic, "formula": formula, "inputs": inp, "results": res,
                "note": D.NOTES["resistivity"], "summary": f"{k}: {rho:.3g} ohm*m at 20 C"}
    if topic == "awg":
        if q is None:
            raise EeError("give query = AWG gauge number (0 to 40), e.g. 22")
        n = int(num({"q": q}, "q"))
        if not 0 <= n <= 40:
            raise EeError("AWG gauge must be 0 to 40")
        d = D.awg_diameter_mm(n)
        area = math.pi * d * d / 4
        rkm = D.COPPER_RHO_20C / (area * 1e-6) * 1000
        res = {"gauge": n, "diameter_mm": d, "area_mm2": area, "ohm_per_km_copper_20c": rkm,
               "ohm_per_100ft": rkm * 0.03048}
        inp = {"query": n}
        amp = D.AWG_AMPACITY.get(n)
        if amp is not None:
            res["chassis_ampacity_a"] = amp
        length, cur = num(args, "length_m", required=False, positive=True), num(args, "current_a", required=False, positive=True)
        if length:
            rr = rkm * length / 1000
            res["resistance_ohm"] = rr
            inp["length_m"] = length
            if cur:
                res["voltage_drop_v"] = rr * cur
                res["power_loss_w"] = rr * cur * cur
                inp["current_a"] = cur
        return {"ok": True, "topic": topic, "formula": ["d = 0.127 mm * 92^((36-n)/39)", "R = rho_cu * L / A",
                                                         "Vdrop = I*R (one conductor; double L for a round trip)"],
                "inputs": inp, "results": res, "note": D.NOTES["awg_ampacity"],
                "summary": f"AWG {n}: {d:.3f} mm, {rkm:.4g} ohm/km" + (f", ~{amp} A chassis" if amp else "")}
    if topic == "dielectric":
        if not q:
            return {"ok": True, "topic": topic, "formula": [], "inputs": {}, "note": D.NOTES["dielectrics"],
                    "results": {"materials": [{"material": k, "er": v[0], "note": v[1]} for k, v in D.DIELECTRICS.items()]},
                    "summary": f"{len(D.DIELECTRICS)} materials"}
        k = _alias(str(q), D.DIELECTRICS, D.DIELECTRIC_ALIAS)
        if not k:
            raise EeError(f"unknown material {str(q)[:30]!r}; leave query empty to list: {', '.join(D.DIELECTRICS)}")
        er, note = D.DIELECTRICS[k]
        return {"ok": True, "topic": topic, "formula": ["C = er * eps0 * A / d"], "inputs": {"query": k},
                "results": {"material": k, "er": er, "note": note}, "note": D.NOTES["dielectrics"],
                "summary": f"{k}: er = {er:g}" + (f" ({note})" if note else "")}
    if topic == "e_series":
        s = str(q or "E24").upper()
        if s not in D.E_SERIES:
            raise EeError(f"series must be one of {', '.join(D.E_SERIES)}")
        return {"ok": True, "topic": topic, "formula": [], "inputs": {"series": s},
                "results": {"series": s, "values": D.E_SERIES[s], "count": len(D.E_SERIES[s])},
                "summary": f"{s}: {len(D.E_SERIES[s])} values per decade"}
    if topic == "basys3":
        qn = _norm(q).replace(" ", "_") if q else ""
        rows = {k: v for k, v in D.BASYS3.items() if not qn or qn in k}
        if not rows:
            raise EeError(f"unknown Basys 3 item; leave query empty to list: {', '.join(D.BASYS3)}")
        return {"ok": True, "topic": topic, "formula": [], "inputs": {"query": q}, "results": rows,
                "note": D.NOTES["basys3"], "summary": "; ".join(f"{k}: {v}" for k, v in rows.items())}
    raise EeError(f"topic must be one of: {', '.join(TOPICS)}")


# ====================================================================================================== registry glue
def _fn(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": required or []}}}


TOOL_DEFINITIONS = [
    _fn("ee_calc",
        "Electronics calculator for the owner's bench and FPGA/PCB work. Use it for any 'what resistor / how much "
        "current / what cutoff / what trace width / what BCLK' question instead of doing the arithmetic yourself. "
        "Pick kind and pass numbers in params (plain numbers or strings like 4.7k, 10u, 100n, 2.2Meg). kinds and "
        "params: ohms_law {two of v,i,r,p}; voltage_divider {vin,r1,r2[,rload]} or {vin,vout,r1|r2}; rc_filter "
        "{r,c} or {fc,r|c}; rl_circuit {r,l}; led_resistor {vs,vf,i[,series]}; opamp_gain {config inverting|"
        "noninverting,rf,rin[,gbw_hz]}; timer_555 {mode astable r1,r2,c | monostable r,c}; e_series_nearest "
        "{value,series E3..E96}; resistor_color_code {bands:[colours]} or {value[,band_count,tolerance_pct]}; "
        "db_convert {one of db,voltage_ratio,power_ratio,dbm,mw}; adc_lsb {bits,vref[,vin|code]}; "
        "trace_width_ipc2221 {current_a[,temp_rise_c,copper_oz,layer]}; i2s_clocks {sample_rate_hz|bclk_hz[,"
        "bits_per_slot,channels,mclk_multiple]}; resonance_lc {l,c[,r]}; series_parallel {values[],component}; "
        "reactance {freq_hz,c|l}. Every result lists the formula and the inputs used; show the formula to the user.",
        {"kind": {"type": "string", "enum": list(KINDS)},
         "params": {"type": "object", "description": "the numbers for this kind (see the tool description)"}},
        ["kind"]),
    _fn("fixed_point",
        "Fixed-point (Q format) helper for FPGA/DSP weights: convert a number to a raw integer and hex, decode a raw "
        "value, show the range and step of a format, multiply two raw values the way a MAC does, quantise a whole "
        "list (INT16/INT32 weights) with the error and any clipping, or suggest the best frac_bits for a list. "
        "op: to_fixed|from_fixed|range|multiply|quantize_list|suggest_format. Format: total_bits (default 16), "
        "frac_bits (default 15 signed, i.e. Q1.15), signed (default true), rounding nearest|floor|trunc, "
        "saturate (default true).",
        {"op": {"type": "string", "enum": ["to_fixed", "from_fixed", "range", "multiply", "quantize_list",
                                           "suggest_format"]},
         "value": {"type": "number"}, "raw": {"type": ["integer", "string"], "description": "integer or 0x hex"},
         "a_raw": {"type": ["integer", "string"]}, "b_raw": {"type": ["integer", "string"]},
         "values": {"type": "array", "items": {"type": "number"}, "description": f"up to {MAX_LIST}"},
         "total_bits": {"type": "integer"}, "frac_bits": {"type": "integer"}, "signed": {"type": "boolean"},
         "rounding": {"type": "string", "enum": ["nearest", "floor", "trunc"]}, "saturate": {"type": "boolean"}},
        ["op"]),
    _fn("bits_tool",
        "Bit and byte utilities: CRC-8/16/32 checksums of text or hex bytes (crc8, crc8_maxim, crc16_ccitt_false, "
        "crc16_xmodem, crc16_kermit, crc16_arc, crc16_modbus, crc32, crc32c, crc32_mpeg2), hex dump, hex/binary/"
        "decimal conversion with width, endianness byte order, two's complement encode/decode, popcount/parity, "
        "and register bit-field extraction. op: crc|hexdump|convert|endian|twos_complement|bit_info|bit_field. "
        "Text example, CRC32 of the word iris: {op:'crc', algorithm:'crc32', data:'iris'} (crc32 is the default "
        "algorithm; use data for plain text, hex for raw bytes; op may be left out then).",
        {"op": {"type": "string", "enum": ["crc", "hexdump", "convert", "endian", "twos_complement", "bit_info",
                                           "bit_field"]},
         "algorithm": {"type": "string", "enum": list(D.CRCS)},
         "data": {"type": "string", "description": "text input (crc, hexdump)"},
         "hex": {"type": "string", "description": "hex bytes input instead of data, e.g. '31 32 33'"},
         "encoding": {"type": "string"}, "value": {"type": ["integer", "string"], "description": "decimal or 0x/0b"},
         "pattern": {"type": ["integer", "string"], "description": "bit pattern to decode (twos_complement)"},
         "width": {"type": "integer"}, "bits": {"type": "integer"}, "bytes": {"type": "integer"},
         "high": {"type": "integer"}, "low": {"type": "integer"}},
        []),
    _fn("constants",
        "Look up a physical constant (CODATA 2022, offline): speed of light, Planck, Boltzmann, elementary charge, "
        "Avogadro, gas constant, gravitational constant, electron/proton mass, permittivity/permeability of free "
        "space, fine-structure, Stefan-Boltzmann, thermal voltage at 300 K and more. Use name='list' for all. "
        "Returns the value, SI unit and whether it is exact or measured.",
        {"name": {"type": "string", "description": "e.g. 'speed of light', 'k_B', 'electron mass', 'list'"},
         "unit": {"type": "string", "description": "optional unit to convert a single result to"}}, ["name"]),
    _fn("eng_ref",
        "Engineering reference tables (offline): topic resistivity (material resistivity and temperature "
        "coefficient; optional length_m + area_mm2 gives wire resistance), awg (wire gauge diameter, ohms per km, "
        "chassis current; optional length_m and current_a give resistance and voltage drop), dielectric (relative "
        "permittivity of FR-4, PTFE, alumina, silicon ...), e_series (standard resistor/capacitor values E3 to "
        "E96), basys3 (Digilent Basys 3 / Artix-7 XC7A35T resources: LUTs, DSPs, block RAM, clocks).",
        {"topic": {"type": "string", "enum": list(TOPICS)},
         "query": {"type": ["string", "integer"], "description": "material name, AWG number, E series name or item"},
         "length_m": {"type": "number"}, "area_mm2": {"type": "number"}, "current_a": {"type": "number"},
         "temp_c": {"type": "number"}}, ["topic"]),
]

EE_CALC_TOOL_NAMES = frozenset(TOOL_NAMES)
_HANDLERS = {"ee_calc": ee_calc, "fixed_point": fixed_point, "bits_tool": bits_tool, "constants": constants,
             "eng_ref": eng_ref}

for _n in TOOL_NAMES:
    policy_decl.declare(_n, policy_decl.ToolPolicy(
        policy="read_only", egress="local", domain="observe",
        runs_on="hub machine (pure in-process arithmetic and offline tables; no files, network or programs)"))


def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    fn = _HANDLERS.get(name)
    if fn is None:
        return {"ok": False, "error": f"unknown tool '{name}'"}
    try:
        return fn(a)
    except EeError as e:
        return {"ok": False, "error": str(e)}
    except (OverflowError, ZeroDivisionError, ValueError) as e:
        return {"ok": False, "error": f"cannot compute that: {type(e).__name__} (check the inputs for zero or huge values)"}
    except Exception as e:  # noqa: BLE001 - reported, never raised into the agent loop
        log.warning("%s failed: %s", name, type(e).__name__)
        return {"ok": False, "error": f"{name} failed: {type(e).__name__}"}
