"""The simulation template: a sheet a person drew, filled from the design, run as given.

Until now the flow drew its own simulation sheet from the design's values and simulated
that. Its drawing was the thing that kept falling short, and the sheet it drew had a
fault a reader found at once (ramp-reset switches expecting 0-5 V driven by comparators
giving 0-1 V) that none of the flow's checks could see, because the checks judge the
drawing's arrangement, not its function. A colleague drew a template instead
(``vrm_template_wrk``: a two-phase buck with a generic constant-on-time controller, one
power-stage cell per phase standing for one TDA21472, the input network, both output
banks, the load path and a pulsed load), with three VAR blocks -- VAR_DESIGN from the
design, VAR_ASSUMED with no datasheet source, VAR_TEST for the test conditions -- and
one rule: change values only in the three VAR blocks, move nothing.

So that is what this does. :func:`fill` maps the iteration's inputs onto the blocks,
saying for each value where it came from, and leaves alone what the inputs do not
source; :func:`scenarios` sets the test block for each test; the readers take every
number from the dataset the template's own transient produced. The load-step test is
run first and compared with the specification; the loop gain is measured by the
template's own injection source, one frequency per run. The template is not the MP2888A
and its author says which of its values are assumed; those caveats travel with every
number taken from it.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np

BLOCKS = ("VAR_DESIGN", "VAR_ASSUMED", "VAR_TEST")
R_SENSE_OHM = 1e-3                 # the template's current-sense scale: 1 mV = 1 A
HF_CAP_MAX_F = 0.5e-6              # an input capacitor this small is the HF pair at the IC
SETTLE_BAND = 0.01                 # settled: within this fraction of the set point

PREFIXES = [(1e-12, "p"), (1e-9, "n"), (1e-6, "u"), (1e-3, "m"), (1.0, ""), (1e3, "k"), (1e6, "M"), (1e9, "G")]
UNIT_TEXT = {"s": "sec", "ohm": "Ohm", "Ohm": "Ohm", "H": "H", "F": "F", "V": "V", "A": "A", "Hz": "Hz"}


def si(value: float, unit: str = "") -> str:
    """A value the way the template writes one: ``1.15 mOhm``, ``160 nH``, ``55 nsec``;
    a bare number as ``36``, ``12600`` or ``2e6`` (its author's spelling, not ``2e+06``)."""
    if not unit:
        s = f"{float(value):.6g}"
        if "e" in s:
            mant, exp = s.split("e")
            s = f"{mant}e{int(exp)}"
        return s
    mag = abs(float(value))
    scale, prefix = 1.0, ""
    if mag > 0:
        for s, p in PREFIXES:
            if mag >= s * 0.9995:
                scale, prefix = s, p
    return f"{value / scale:.6g} {prefix}{UNIT_TEXT.get(unit, unit)}"


def parse_si(text: str) -> float:
    """The number in a template value: ``180 usec`` -> 180e-6, ``2e6`` -> 2e6."""
    t = str(text).strip()
    num, rest = "", ""
    for i, ch in enumerate(t):
        if ch in "0123456789.-+eE":
            num += ch
        else:
            rest = t[i:].strip()
            break
    v = float(num)
    for s, p in PREFIXES:
        if p and rest.startswith(p) and not (p == "m" and rest.startswith("M")):
            return v * s
    return v


# ── filling the blocks ────────────────────────────────────────────────────

def _val(p):
    return float(p.value) if hasattr(p, "value") else float(p)


def _src(p):
    return (getattr(p, "source", "") or "").strip()


def groups_of(ctx, role: str) -> list[dict]:
    """The capacitors of a bank as the template wants them: one group per distinct part
    (same capacitance and ESR), with the count, the per-part values and the sources."""
    out: dict[tuple, dict] = {}
    for ref in ctx.caps(role):
        c = ctx.value(ref)
        esr, esl = ctx.cap_param(ref, "esr"), ctx.cap_param(ref, "esl")
        key = (round(_val(c), 15), round(_val(esr), 9) if esr is not None else None)
        g = out.setdefault(key, {"refs": [], "c": _val(c), "esr": _val(esr) if esr is not None else None,
                                 "esl": _val(esl) if esl is not None else None,
                                 "sources": {"c": _src(c), "esr": _src(esr) if esr is not None else "",
                                             "esl": _src(esl) if esl is not None else ""}})
        g["refs"].append(ref)
    for g in out.values():                           # C1, C2, ..., C10: numbers as numbers
        g["refs"].sort(key=lambda r: (r.rstrip("0123456789"), int(r[len(r.rstrip("0123456789")):] or 0)))
    return sorted(out.values(), key=lambda g: -g["c"])


def _parallel(values):
    vs = [v for v in values if v]
    return 1 / sum(1 / v for v in vs) if vs else None


ASSUMPTION_MARKS = ("MODELLING CHOICE", "NO DATASHEET BASIS")


def declared_assumption(source: str) -> bool:
    """A source text that says it is not one. The flow records its own modelling choices
    with their reason so they stay visible; the reason is not a datasheet, and such a
    value does not displace the template author's own assumption of the same thing."""
    s = (source or "").upper()
    return any(m in s for m in ASSUMPTION_MARKS)


def fill(ctx, current: dict | None = None) -> dict:
    """{block: {name: {"value": text, "source": str}}}: every variable of the three blocks
    the inputs can source, with its source; a variable the inputs do not source keeps the
    template's own value (``current``, as read from the sheet) and is marked so."""
    current = current or {}
    op = ctx.op
    vals: dict[str, dict] = {b: {} for b in BLOCKS}

    def put(block, name, value, unit, source):
        vals[block][name] = {"value": si(value, unit), "source": source or "unsourced"}

    # ── from the design ──
    put("VAR_DESIGN", "Vin", _val(op["vin_nom"]), "V", _src(op["vin_nom"]))
    put("VAR_DESIGN", "Vout_set", _val(op["vout"]), "V", _src(op["vout"]))
    put("VAR_DESIGN", "Fsw", _val(ctx.fsw), "Hz", _src(ctx.fsw))
    put("VAR_DESIGN", "L_phase", _val(ctx.L), "H", _src(ctx.L))
    dcr = ctx.pd("inductor", "dcr", "inductor DCR")
    put("VAR_DESIGN", "DCR", _val(dcr), "ohm", _src(dcr))
    cout = groups_of(ctx, "cout")
    poly = cout[0] if len(cout) > 1 else None          # the larger part is the bulk polymer
    cer = cout[-1]
    if poly:
        put("VAR_DESIGN", "N_poly", len(poly["refs"]), "", f"{poly['refs'][0]}..{poly['refs'][-1]} on the schematic")
        put("VAR_DESIGN", "C_poly", poly["c"], "F", poly["sources"]["c"])
        if poly["esr"] is not None:
            put("VAR_DESIGN", "ESR_poly", poly["esr"], "ohm", poly["sources"]["esr"])
        if poly["esl"] is not None:
            put("VAR_ASSUMED", "ESL_poly", poly["esl"], "H", poly["sources"]["esl"])
    put("VAR_DESIGN", "N_cer", len(cer["refs"]), "", f"{cer['refs'][0]}..{cer['refs'][-1]} on the schematic")
    put("VAR_DESIGN", "C_cer", cer["c"], "F", cer["sources"]["c"])
    if cer["esr"] is not None:
        put("VAR_DESIGN", "ESR_cer", cer["esr"], "ohm", cer["sources"]["esr"])
    if cer["esl"] is not None:
        put("VAR_DESIGN", "ESL_cer", cer["esl"], "H", cer["sources"]["esl"])
    cin = groups_of(ctx, "cin")
    bulk = cin[0] if cin and len(cin[0]["refs"]) == 1 and len(cin) > 1 else None
    hf = [g for g in cin if g["c"] <= HF_CAP_MAX_F]
    rest = [g for g in cin if g is not bulk and g not in hf]
    if bulk:
        put("VAR_DESIGN", "C_bulk", bulk["c"], "F", bulk["sources"]["c"])
        if bulk["esr"] is not None:
            put("VAR_ASSUMED", "ESR_bulk", bulk["esr"], "ohm", bulk["sources"]["esr"])
        if bulk["esl"] is not None:
            put("VAR_ASSUMED", "ESL_bulk", bulk["esl"], "H", bulk["sources"]["esl"])
    if rest:
        put("VAR_DESIGN", "C_in", sum(g["c"] * len(g["refs"]) for g in rest), "F",
            "sum of the input ceramics on the schematic: " + ", ".join(f"{len(g['refs'])} x {si(g['c'], 'F')}" for g in rest))
        esr = _parallel([g["esr"] / len(g["refs"]) for g in rest if g["esr"]])
        esl = _parallel([g["esl"] / len(g["refs"]) for g in rest if g["esl"]])
        if esr:
            put("VAR_DESIGN", "ESR_in", esr, "ohm", "the input ceramics' ESRs in parallel (" + "; ".join(
                g["sources"]["esr"][:60] for g in rest if g["sources"]["esr"]) + ")")
        if esl:
            put("VAR_DESIGN", "ESL_in", esl, "H", "the input ceramics' ESLs in parallel")
    if hf:
        put("VAR_DESIGN", "C_hf", sum(g["c"] * len(g["refs"]) for g in hf), "F",
            "the HF capacitors at the power stages' VIN: " + ", ".join(", ".join(g["refs"]) for g in hf))
    for name, key, unit in (("I_limit", "i_peak_limit", ""), ("T_off_min", "t_off_min", "s"),
                            ("T_softstart", "t_ss", "s"), ("K_int", "ki", "")):
        p = ctx.p("ic", key)
        if p is not None:
            put("VAR_DESIGN", name, _val(p), unit, _src(p))
    # ── assumed in the template, sourced since where the inputs have the datasheet ──
    for name, key, unit in (("R_on_HS", "rds_hs", "ohm"), ("R_on_LS", "rds_ls", "ohm"), ("T_dead", "t_dead", "s"),
                            ("C_sw", "c_sw", "F"), ("Tau_ramp", "tau_ramp", "s")):
        p = ctx.p("ic", key)
        if p is not None and _src(p) and not declared_assumption(_src(p)):
            put("VAR_ASSUMED", name, _val(p), unit, _src(p))
    r_src = ctx.p("source", "r")
    if r_src is not None and _src(r_src):
        put("VAR_ASSUMED", "R_source", _val(r_src), "ohm", _src(r_src))
    # ── the test block: the load step of the specification, no injection ──
    lim = {k: ctx.limit("Load transient", k, d) for k, d in
           (("step_from", 0.05), ("step_to", 0.95), ("slew", 2e6))}
    iout = _val(op["iout_max"])
    put("VAR_TEST", "V_start", _val(op["vout"]), "V", "the load step starts regulated")
    put("VAR_TEST", "I_low", _val(lim["step_from"]) * iout, "", _src(lim["step_from"]))
    put("VAR_TEST", "I_high", _val(lim["step_to"]) * iout, "", _src(lim["step_to"]))
    put("VAR_TEST", "Slew", _val(lim["slew"]), "", _src(lim["slew"]))
    put("VAR_TEST", "V_inj", 0.0, "", "no injection: the load-step test")
    # what the inputs do not source keeps the template's value, and says so
    for block in BLOCKS:
        for name, value in (current.get(block) or {}).items():
            if name not in vals[block]:
                vals[block][name] = {"value": value, "source": "the template's own value (not from the inputs)"}
    return vals


def scenarios(ctx, filled: dict) -> dict:
    """The test block per test. Each is a dict of VAR_TEST overrides on top of ``filled``."""
    iout = _val(ctx.op["iout_max"])
    vout = _val(ctx.op["vout"])
    full = filled["VAR_TEST"]["I_high"]["value"]
    light = filled["VAR_TEST"]["I_low"]["value"]
    half = si(0.5 * iout, "")
    return {
        "load_step": {},
        "light_load": {"I_low": light, "I_high": light, "V_inj": "0"},
        "full_load": {"I_low": full, "I_high": full, "V_inj": "0"},
        "loop_gain": {"I_low": half, "I_high": half, "V_inj": si(0.01 * vout, "V")},
    }


def var_request(filled: dict, overrides: dict | None = None) -> dict:
    """{block: {name: value text}} for the worker, with the test overrides applied."""
    req = {b: {n: e["value"] for n, e in filled[b].items()} for b in BLOCKS}
    for name, value in (overrides or {}).items():
        req["VAR_TEST"][name] = value
    return req


# ── reading the dataset ───────────────────────────────────────────────────

def load_npz(path: str | Path) -> dict:
    with np.load(path) as z:
        return {k: z[k] for k in z.files}


def _window(t, t0, t1):
    return (t >= t0) & (t <= t1)


def tmean(t, x, m) -> float:
    """The time average of ``x`` over the samples ``m`` selects. The transient's steps
    are not uniform -- they crowd around every switching edge -- so a mean of the samples
    weights the edges and reads the wrong level; at light load it read the source current
    as a fraction of itself and the efficiency as 228 %."""
    tt, xx = t[m], x[m]
    if len(tt) < 2 or tt[-1] <= tt[0]:
        return float(xx.mean()) if len(xx) else float("nan")
    return float(np.trapezoid(xx, tt) / (tt[-1] - tt[0]))


def plateau(t, x, t0, t1) -> dict:
    m = _window(t, t0, t1)
    if not m.any():
        return {"mean": float("nan"), "min": float("nan"), "max": float("nan"), "pp": float("nan")}
    seg = x[m]
    return {"mean": tmean(t, x, m), "min": float(seg.min()), "max": float(seg.max()),
            "pp": float(seg.max() - seg.min())}


LOAD_RETURN = "LGND"


def load_voltage(data: dict):
    """The voltage across the load: VLOAD against the load's own return (LGND) when the
    dataset has it, else VLOAD against ground. The template's return path (R_ret, L_ret)
    lifts LGND by the load current's drop -- 3.8 mV at 38 A on the sheet as sent -- which
    neither the load nor the controller's remote sense (VSP, VSN) sees; read against
    ground, the 38 A level came out 4 mV high."""
    v = data["VLOAD"]
    return v - data[LOAD_RETURN] if LOAD_RETURN in data else v


def load_voltage_name(data: dict) -> str:
    return f"VLOAD - {LOAD_RETURN}" if LOAD_RETURN in data else "VLOAD"


def step_times(vars_: dict) -> dict:
    """When the load moves. The rise starts at T_step and takes |I_high - I_low| / Slew;
    the pulse's Width is the time at the high level, the edges excluded (ADS's ItPulse,
    as SPICE's PW), so the fall starts at T_step + ramp + T_width and ends a ramp later:
    258 and 276 us for the template's 60 us, 18 us ramp and 180 us width, read off its
    inductor currents."""
    test = vars_["VAR_TEST"]
    t_step, t_width = parse_si(test["T_step"]), parse_si(test["T_width"])
    i_low, i_high, slew = parse_si(test["I_low"]), parse_si(test["I_high"]), parse_si(test["Slew"])
    ramp = abs(i_high - i_low) / slew if slew else 0.0
    return {"t_step_s": t_step, "t_width_s": t_width, "ramp_s": ramp, "i_low_a": i_low, "i_high_a": i_high,
            "slew_a_per_s": slew, "rise": [t_step, t_step + ramp],
            "fall": [t_step + ramp + t_width, t_step + 2 * ramp + t_width]}


def _settle(t, v, t_from, centre, band, t_to=None) -> float | None:
    """Seconds after ``t_from`` until v stays within ``band`` of ``centre`` for the rest
    of the window (up to ``t_to``, else the end); None when it never does."""
    m = (t >= t_from) & (t < (t_to if t_to is not None else t[-1]))
    tt, vv = t[m], v[m]
    if not len(tt):
        return None
    out = np.abs(vv - centre) > band
    if not out.any():
        return 0.0
    last = np.where(out)[0][-1]
    return float(tt[last] - t_from) if last + 1 < len(tt) else None


def load_step(data: dict, vars_: dict) -> dict:
    """The load-step test read off the voltage across the load: the regulated level
    before the step, the ripple there, the excursions on the rising and the falling edge,
    and how long each takes to settle after its ramp ends; every number in volts and
    seconds, with the windows it came from."""
    t, v = data["time"], load_voltage(data)
    vset = parse_si(vars_["VAR_DESIGN"]["Vout_set"])
    st = step_times(vars_)
    t_step, ramp = st["t_step_s"], st["ramp_s"]
    fall0, fall1 = st["fall"]
    t_end = float(t[-1])
    pre = plateau(t, v, max(0.0, t_step - 20e-6), t_step)
    up = plateau(t, v, t_step, min(fall0, t_end))
    down = plateau(t, v, fall0, t_end)
    band = SETTLE_BAND * vset
    return {
        "set_point_v": vset, "load_voltage": load_voltage_name(data),
        **{k: st[k] for k in ("i_low_a", "i_high_a", "slew_a_per_s", "ramp_s", "t_step_s", "t_width_s")},
        "t_end_s": t_end,
        "windows_s": {"before": [max(0.0, t_step - 20e-6), t_step], "high": [t_step + ramp, fall0],
                      "after": [fall1, t_end]},
        "before": {"window_s": [max(0.0, t_step - 20e-6), t_step], **pre},
        "step_up": {"window_s": [t_step, min(fall0, t_end)], **up,
                    "undershoot_v": float(vset - up["min"]),
                    "settle_s": _settle(t, v, t_step + ramp, vset, band, fall0)},
        "step_down": {"window_s": [fall0, t_end], **down,
                      "overshoot_v": float(down["max"] - vset),
                      "settle_s": _settle(t, v, fall1, vset, band)},
        "deviation_max_v": float(max(abs(up["min"] - vset), abs(up["max"] - vset),
                                     abs(down["min"] - vset), abs(down["max"] - vset))),
        "excursion_pp_v": float(max(up["max"], down["max"]) - min(up["min"], down["min"])),
        "settle_band_v": band,
    }


def stage_numbers(data: dict, vars_: dict, t0: float, t1: float) -> dict:
    """Per phase, in the window: mean and peak inductor current (CS, 1 mV = 1 A), the
    switch-node extremes, the PWM phase difference, and the balance between the phases."""
    t = data["time"]
    m = _window(t, t0, t1)
    out: dict = {"window_s": [t0, t1], "phases": {}}
    means = []
    for k in (1, 2):
        cs = data.get(f"CS{k}")
        sw = data.get(f"SW{k}")
        if cs is None:
            continue
        i = cs[m] / R_SENSE_OHM
        ph = {"i_mean_a": tmean(t, cs, m) / R_SENSE_OHM, "i_peak_a": float(i.max()), "i_valley_a": float(i.min()),
              "i_ripple_pp_a": float(i.max() - i.min())}
        if sw is not None:
            ph["sw_max_v"], ph["sw_min_v"] = float(sw[m].max()), float(sw[m].min())
        out["phases"][k] = ph
        means.append(ph["i_mean_a"])
    if len(means) == 2 and sum(means):
        avg = sum(means) / 2
        out["balance_fraction"] = float(max(abs(x - avg) for x in means) / avg)
    p1, p2 = data.get("PWM1"), data.get("PWM2")
    if p1 is not None and p2 is not None:
        e1, e2 = _rising(t[m], p1[m]), _rising(t[m], p2[m])
        if len(e1) > 2 and len(e2) > 2:
            period = float(np.median(np.diff(e1)))
            lags = [((e2[np.searchsorted(e2, x)] - x) / period) % 1.0 for x in e1[:-1]
                    if np.searchsorted(e2, x) < len(e2)]
            if lags:
                lag = float(np.median(lags))
                out["interleave"] = {"period_s": period, "lag_fraction": lag,
                                     "error_fraction": float(abs(lag - 0.5)),
                                     "fsw_hz": 1.0 / period}
    vin_i = data.get("V_IN.i")
    if vin_i is not None:
        vin = parse_si(vars_["VAR_DESIGN"]["Vin"])
        out["p_in_w"] = float(vin * abs(tmean(t, vin_i, m)))
    return out


def _rising(t, x, level: float = 0.5):
    above = x > level
    idx = np.where(~above[:-1] & above[1:])[0]
    return t[idx + 1]


def efficiency(data: dict, vars_: dict, t0: float, t1: float, i_load: float) -> dict | None:
    """P_out / P_in over the window: P_out from the voltage across the load and the load
    current the test set, P_in from the source current at the board's input, after the
    template's source resistance. The template models conduction, dead-time and capacitor
    losses and no gate or driver loss, so this is an upper bound and is marked as one."""
    vin_i = data.get("V_IN.i")
    if vin_i is None:
        return None
    t, v = data["time"], load_voltage(data)
    m = _window(t, t0, t1)
    vin = parse_si(vars_["VAR_DESIGN"]["Vin"])
    r_source = parse_si((vars_.get("VAR_ASSUMED") or {}).get("R_source", "0"))
    # the mean of the signed current, not of its magnitude: at light load the ripple the
    # input network lets through swings about a small mean, and a magnitude mean counts
    # the swing as power
    p_source = vin * abs(tmean(t, vin_i, m))
    # the template's R_source stands for the supply's cable and connector; what it
    # dissipates (R x the mean of i^2) never reaches the board and is not the converter's
    p_lost = r_source * tmean(t, vin_i ** 2, m)
    p_in = p_source - p_lost
    p_out = tmean(t, v, m) * i_load
    return {"p_in_w": p_in, "p_source_w": p_source, "p_source_loss_w": p_lost, "p_out_w": p_out,
            "efficiency": p_out / p_in if p_in else None,
            "note": "P_in at the board, after the template's source resistance; no gate, driver or "
                    "controller loss in the template: an upper bound"}


# ── the loop gain, by the template's injection ────────────────────────────

def phasor(t, x, f: float, t0: float) -> complex:
    """The complex amplitude of ``x`` at ``f`` over the whole cycles after ``t0``."""
    n = int(math.floor((float(t[-1]) - t0) * f))
    if n < 1:
        raise ValueError(f"no whole cycle of {f:g} Hz after {t0:g} s")
    t1 = t0 + n / f
    tt = np.linspace(t0, t1, max(4096, n * 400))
    xx = np.interp(tt, t, x)
    w = 2 * math.pi * f
    return complex(2.0 / (t1 - t0) * np.trapezoid(xx * np.exp(-1j * w * tt), tt))


def loop_point(data: dict, f: float, t0: float) -> dict:
    """T(f) = -VLOAD/VSP at the injected frequency: the source sits between the sheet's
    output (VLOAD) and the controller's sense input (VSP), so the ratio across it is the
    loop gain with its sign taken out (Middlebrook's voltage injection)."""
    t = data["time"]
    vl, vs = phasor(t, data["VLOAD"], f, t0), phasor(t, data["VSP"], f, t0)
    T = -vl / vs
    return {"f_hz": f, "gain_db": 20 * math.log10(abs(T)) if abs(T) > 0 else -math.inf,
            "phase_deg": math.degrees(math.atan2(T.imag, T.real)), "t0_s": t0}


def crossover(points: list[dict]) -> dict | None:
    """The frequency where the gain crosses 0 dB, interpolated between the measured
    points, and the phase margin there (180 + phase). None until the points bracket it."""
    pts = sorted(points, key=lambda p: p["f_hz"])
    for a, b in zip(pts, pts[1:]):
        if a["gain_db"] >= 0 >= b["gain_db"]:
            x = a["gain_db"] / (a["gain_db"] - b["gain_db"])
            lf = math.log(a["f_hz"]) + x * (math.log(b["f_hz"]) - math.log(a["f_hz"]))
            pa, pb = a["phase_deg"], b["phase_deg"]
            if pb - pa > 180:
                pb -= 360
            elif pa - pb > 180:
                pb += 360
            phase = pa + x * (pb - pa)
            return {"fc_hz": math.exp(lf), "phase_deg": phase, "phase_margin_deg": 180 + phase,
                    "bracket_hz": [a["f_hz"], b["f_hz"]]}
    return None


def next_frequency(points: list[dict], lo: float, hi: float) -> float | None:
    """Where to inject next: the geometric midpoint of the tightest bracket around 0 dB,
    or the end of the range the points have not reached. None when the bracket is tight."""
    pts = sorted(points, key=lambda p: p["f_hz"])
    if not pts:
        return math.sqrt(lo * hi)
    if all(p["gain_db"] > 0 for p in pts):
        return None if pts[-1]["f_hz"] >= hi else min(hi, pts[-1]["f_hz"] * 2)
    if all(p["gain_db"] < 0 for p in pts):
        return None if pts[0]["f_hz"] <= lo else max(lo, pts[0]["f_hz"] / 2)
    for a, b in zip(pts, pts[1:]):
        if a["gain_db"] >= 0 >= b["gain_db"]:
            if b["f_hz"] / a["f_hz"] <= 1.15:
                return None
            return math.sqrt(a["f_hz"] * b["f_hz"])
    return None


# ── the picture ───────────────────────────────────────────────────────────

def plot_load_step(data: dict, result: dict, path: str | Path, limits: dict | None = None, title: str = "") -> Path:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    t, v = data["time"] * 1e6, load_voltage(data)
    fig, axes = plt.subplots(3, 1, figsize=(10, 9), sharex=True)
    ax = axes[0]
    ax.plot(t, v, lw=0.8, color="#1f77b4")
    vset = result["set_point_v"]
    for key, style in (("abs_lo", "--"), ("abs_hi", "--")):
        if limits and limits.get(key) is not None:
            ax.axhline(limits[key], color="#d62728", ls=style, lw=0.8)
    ax.axhline(vset, color="#888888", lw=0.5)
    ax.set_ylabel(f"{result.get('load_voltage', load_voltage_name(data))} (V)")
    ax.set_ylim(vset - 0.06, vset + 0.06)
    ax.set_title(title or "Load step: voltage at the load")
    ax = axes[1]
    for k in (1, 2):
        if f"CS{k}" in data:
            ax.plot(t, data[f"CS{k}"] / R_SENSE_OHM, lw=0.6, label=f"phase {k}")
    ax.set_ylabel("inductor current (A)")
    ax.legend(loc="upper right", fontsize=8)
    ax = axes[2]
    for k in (1, 2):
        if f"SW{k}" in data:
            ax.plot(t, data[f"SW{k}"], lw=0.4, label=f"SW{k}")
    ax.set_ylabel("switch node (V)")
    ax.set_xlabel("time (us)")
    ax.legend(loc="upper right", fontsize=8)
    for ax in axes:
        ax.grid(True, lw=0.3)
    fig.tight_layout()
    path = Path(path)
    fig.savefig(path, dpi=130)
    plt.close(fig)
    return path


def plot_loop(points: list[dict], cross: dict | None, path: str | Path) -> Path:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    pts = sorted(points, key=lambda p: p["f_hz"])
    f = [p["f_hz"] / 1e3 for p in pts]
    fig, axes = plt.subplots(2, 1, figsize=(8, 7), sharex=True)
    axes[0].semilogx(f, [p["gain_db"] for p in pts], "o-")
    axes[0].axhline(0, color="#888888", lw=0.5)
    axes[0].set_ylabel("|T| (dB)")
    axes[1].semilogx(f, [p["phase_deg"] for p in pts], "o-", color="#d62728")
    axes[1].set_ylabel("phase of T (deg)")
    axes[1].set_xlabel("injection frequency (kHz)")
    if cross:
        for ax in axes:
            ax.axvline(cross["fc_hz"] / 1e3, color="#2ca02c", lw=0.8, ls="--")
        axes[0].set_title(f"Loop gain by injection: fc {cross['fc_hz'] / 1e3:.1f} kHz, "
                          f"phase margin {cross['phase_margin_deg']:.1f} deg")
    else:
        axes[0].set_title("Loop gain by injection")
    for ax in axes:
        ax.grid(True, which="both", lw=0.3)
    fig.tight_layout()
    path = Path(path)
    fig.savefig(path, dpi=130)
    plt.close(fig)
    return path


def plot_views(data: dict, vars_: dict, prefix: str | Path, where: str = "") -> dict:
    """The four views the template's own data display shows, as PNGs: the load voltage's
    AC part and the PWM and switch-node signals in a 10 us window at the high load, and
    the phase currents over the whole run. {title: path}."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    prefix = Path(prefix)
    t = data["time"]
    w0 = step_times(vars_)["fall"][0] - 40e-6              # late on the high plateau
    m = (t >= w0) & (t <= w0 + 10e-6)
    out = {}

    def save(name, title, draw, ylabel, xlabel="time (us)"):
        fig, ax = plt.subplots(figsize=(9, 3.6))
        draw(ax)
        ax.set_title(f"{title}{', ' + where if where else ''}")
        ax.set_ylabel(ylabel)
        ax.set_xlabel(xlabel)
        ax.grid(True, lw=0.3)
        if ax.get_legend_handles_labels()[0]:
            ax.legend(loc="upper right", fontsize=8)
        fig.tight_layout()
        path = prefix.parent / f"{prefix.name}_{name}.png"
        fig.savefig(path, dpi=130)
        plt.close(fig)
        return str(path)

    v = load_voltage(data)
    out["Output voltage ripple (AC part)"] = save(
        "ripple", f"Load voltage ({load_voltage_name(data)}), AC part, 10 us at the high load",
        lambda ax: ax.plot(t[m] * 1e6, (v[m] - v[m].mean()) * 1e3, lw=0.8), "mV")
    out["Inductor current"] = save(
        "phase_currents", "Phase currents (current-sense outputs, 1 mV = 1 A)",
        lambda ax: [ax.plot(t * 1e6, data[f"CS{k}"] / R_SENSE_OHM, lw=0.5, label=f"phase {k}") for k in (1, 2) if f"CS{k}" in data],
        "A")
    out["PWM signals"] = save(
        "pwm", "PWM signals, 10 us at the high load",
        lambda ax: [ax.plot(t[m] * 1e6, data[f"PWM{k}"][m], lw=0.8, label=f"PWM{k}") for k in (1, 2) if f"PWM{k}" in data], "V")
    out["Switch-node voltage"] = save(
        "switch_nodes", "Switch nodes, 10 us at the high load",
        lambda ax: [ax.plot(t[m] * 1e6, data[f"SW{k}"][m], lw=0.6, label=f"SW{k}") for k in (1, 2) if f"SW{k}" in data], "V")
    return out


def write_json(path: str | Path, obj) -> Path:
    path = Path(path)
    path.write_text(json.dumps(obj, indent=1, default=float), encoding="utf-8")
    return path


# ── running the tests ─────────────────────────────────────────────────────

def _limit(ctx, category, key, default):
    p = ctx.limit(category, key, default)
    return {"value": _val(p), "source": _src(p)}


def leave_filled(backend, filled: dict, runs_dir) -> dict:
    """Write the design's values and the load-step test back onto the sheet without
    running it: a set of runs ends with the sheet in the state a person expects to open
    it in -- filled from the design, set up for the test that is run first -- rather than
    with the last injection run's settings."""
    return backend.template_run(var_request(filled, {}), runs_dir / "filled", tag="filled", write_only=True)


def run_tests(backend, ctx, tests: list[str]) -> dict:
    """Fill the blocks, run each test on the template, read the numbers, draw the pictures.

    ``backend`` provides ``template_run(vars, out_dir, tag, read_only)``; everything else
    is here, so the procedure can be read without ADS. Results go to the iteration's
    results (JSON per test), figures to its figures, the values set to its inputs.
    """
    F = ctx.F
    runs_dir = F.results / "template"
    current = backend.template_run({}, runs_dir, tag="read", read_only=True)["vars"]
    filled = fill(ctx, current)
    write_json(F.inputs / "template_vars.json", filled)
    scen = scenarios(ctx, filled)
    out = {"template": backend.template(), "vars": F.inputs / "template_vars.json", "tests": {}}
    vset = _val(ctx.op["vout"])
    for test in tests:
        if test == "loop_gain":
            out["tests"][test] = loop_gain_test(backend, ctx, filled, scen, runs_dir)
            continue
        if test not in scen:
            raise ValueError(f"unknown test {test!r}: one of {sorted(scen)}")
        vars_ = var_request(filled, scen[test])
        res = backend.template_run(vars_, runs_dir / test, tag=test)
        data = load_npz(res["npz"])
        result = {"run": {k: res[k] for k in ("npz", "elapsed_s", "changed", "block") if k in res},
                  "vars": res["vars"]}
        test_vars = res["vars"]
        t_step, t_width = parse_si(test_vars["VAR_TEST"]["T_step"]), parse_si(test_vars["VAR_TEST"]["T_width"])
        i_high, i_low = parse_si(test_vars["VAR_TEST"]["I_high"]), parse_si(test_vars["VAR_TEST"]["I_low"])
        t_end = float(data["time"][-1])
        if test == "load_step":
            ls = load_step(data, test_vars)
            lim = {k: _limit(ctx, "Load transient", k, d) for k, d in
                   (("abs_lo", 0.965 * vset), ("abs_hi", 1.035 * vset), ("max_dev", 0.035 * vset), ("max_pp", 0.07 * vset))}
            ripple = _limit(ctx, "Output ripple", "max", 0.015)
            acc = {k: _limit(ctx, "Output accuracy", k, d) for k, d in (("lo", 0.99 * vset), ("hi", 1.01 * vset))}
            ls["meets"] = {
                "R11/R13 window": bool(ls["step_up"]["min"] >= lim["abs_lo"]["value"] and ls["step_down"]["max"] <= lim["abs_hi"]["value"]),
                "R13 deviation": bool(ls["deviation_max_v"] <= lim["max_dev"]["value"]),
                "R13 peak-to-peak": bool(ls["excursion_pp_v"] <= lim["max_pp"]["value"]),
                "R10 ripple before the step": bool(ls["before"]["pp"] <= ripple["value"]),
                "R06 level before the step": bool(acc["lo"]["value"] <= ls["before"]["mean"] <= acc["hi"]["value"]),
            }
            ls["limits"] = {"load_transient": lim, "ripple": ripple, "accuracy": acc}
            result["load_step"] = ls
            # the steady plateaus on either side of the step
            hi0, hi1 = ls["windows_s"]["high"]
            result["at_high_load"] = stage_numbers(data, test_vars, 0.5 * (hi0 + hi1), hi1)
            result["at_low_load"] = stage_numbers(data, test_vars, max(0.0, t_step - 20e-6), t_step)
            result["efficiency_at_high_load"] = efficiency(data, test_vars, 0.5 * (hi0 + hi1), hi1, i_high)
            fig = plot_load_step(data, ls, F.figures / "template_load_step.png",
                                 {"abs_lo": lim["abs_lo"]["value"], "abs_hi": lim["abs_hi"]["value"]},
                                 f"Load step {i_low:g} A -> {i_high:g} A -> {i_low:g} A on the template")
            result["figure"] = str(fig)
        else:
            win = (0.5 * t_end, t_end)
            result["steady"] = plateau(data["time"], load_voltage(data), *win)
            result["stage"] = stage_numbers(data, test_vars, *win)
            result["efficiency"] = efficiency(data, test_vars, *win, i_high)
            fig = plot_load_step(data, {"set_point_v": vset}, F.figures / f"template_{test}.png",
                                 None, f"{test.replace('_', ' ')} at {i_high:g} A on the template")
            result["figure"] = str(fig)
        write_json(F.results / f"template_{test}.json", result)
        out["tests"][test] = result
    out["sheet_left"] = leave_filled(backend, filled, runs_dir).get("vars")
    return out


def loop_gain_test(backend, ctx, filled: dict, scen: dict, runs_dir: Path,
                   lo: float = 5e3, hi: float = 300e3, max_runs: int = 8, run=None) -> dict:
    """The loop gain by the template's own injection: one frequency per run, starting at
    the template's F_inj and bisecting the 0 dB bracket, until it is tight or the runs
    run out. The phase margin is read where the gain crosses 0 dB. ``run(vars, out_dir,
    tag)`` makes a run; the backend's template_run by default."""
    F = ctx.F
    run = run or (lambda vars_, out_dir, tag: backend.template_run(vars_, out_dir, tag=tag))
    points: list[dict] = []
    f = parse_si(filled["VAR_TEST"].get("F_inj", {}).get("value", "60 kHz"))
    for _ in range(max_runs):
        vars_ = var_request(filled, {**scen["loop_gain"], "F_inj": si(f, "Hz")})
        tag = f"loop_{int(round(f))}"
        res = run(vars_, runs_dir / tag, tag)
        data = load_npz(res["npz"])
        t0 = 0.5 * float(data["time"][-1])
        points.append(loop_point(data, f, t0) | {"npz": res["npz"], "elapsed_s": res.get("elapsed_s")})
        nxt = next_frequency(points, lo, hi)
        if nxt is None:
            break
        f = nxt
    cross = crossover(points)
    pm = _limit(ctx, "Loop stability", "pm", 45.0)
    result = {"points": sorted(points, key=lambda p: p["f_hz"]), "crossover": cross,
              "limit_pm_deg": pm, "injection": scen["loop_gain"],
              "meets": {"R14 phase margin": bool(cross and cross["phase_margin_deg"] >= pm["value"])},
              "note": "measured on the template's generic controller, not the MP2888A; "
                      "the injection is V_INJECT in series with the sense path, T = -VLOAD/VSP"}
    result["figure"] = str(plot_loop(points, cross, F.figures / "template_loop_gain.png"))
    write_json(F.results / "template_loop_gain.json", result)
    return result
