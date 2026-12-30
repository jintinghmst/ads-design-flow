"""The standard buck verification with every number taken from the simulation template.

When the project names a template (adsflow.json "template"; see core/template.py), the
suite's slots are answered from runs of that sheet and from nothing else: the load step
at each input corner, a steady run at half load, the loop gain by the sheet's own
injection. The slot list keeps the standard ids, names and order, so a report built from
the template reads like one built from the flow's own model, but each slot's method says
where its number came from, and the slots the template cannot answer say why: a start-up
needs a longer run than its Tran gives, a line step needs a source the sheet does not
have, a short cannot be asked of a current-source load, the input branch currents are
not saved. Those read INCOMPLETE with the reason, as the flow's rule for a check that
cannot run requires; nothing is estimated in their place.

The values the sheet was run with travel with every check as its sources: the sourced
ones as sources, the template's own (assumed) ones as assumptions, which caps a check at
INCOMPLETE until they are sourced -- the same rule the rest of the suite lives by.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

from .. import buck as bk
from .. import figures
from .. import template as tp
from ..report import Param, check, val
from .base import Slot
from .buck import OPTIONAL, SUPPLEMENTARY_SPEC

METHOD = ("the simulation template's transient (a hand-drawn sheet with a generic constant-on-time controller); "
          "the load voltage is VLOAD - LGND, across the load")
OWN = "the template's own value"


class TemplateRuns:
    """The runs one verification needs, each made once and shared by every check: the
    load step at each input corner, a steady run at half load, the loop gain. Every
    number of every check comes from these, and the values they were run with are kept."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.backend = ctx.backend
        self.runs_dir = ctx.F.results / "template"
        first = self.backend.template_run({}, self.runs_dir, tag="read", read_only=True)
        self.filled = tp.fill(ctx, first["vars"])
        self.vars_path = ctx.F.inputs / "template_vars.json"
        tp.write_json(self.vars_path, self.filled)
        self.scen = tp.scenarios(ctx, self.filled)
        self.structure = first.get("structure")
        self.vset = val(ctx.op["vout"])
        self._steps: dict[float, dict] = {}
        self._half: dict | None = None
        self._loop: dict | None = None
        # The values as provenance: a sourced value is a source, the template's own an
        # assumption. The test block is not an input -- a step's timing or an injection
        # frequency is a choice of what to ask, not a claim about the design -- so only
        # the design and assumed blocks count.
        self.inputs: dict[str, Param] = {}
        for block in ("VAR_DESIGN", "VAR_ASSUMED"):
            for name, e in self.filled[block].items():
                src = e["source"] if e["source"] not in ("unsourced", "") and not e["source"].startswith(OWN) else ""
                try:
                    v = tp.parse_si(e["value"])
                except (ValueError, TypeError):
                    v = 0.0
                self.inputs[name] = Param(v, "", src, name)       # the names are unique across the blocks

    @property
    def sheet(self) -> str:
        t = self.backend.template() or {}
        return f"{t.get('library')}:{t.get('cell')}"

    def _call(self, vars_: dict, out_dir, tag: str) -> dict:
        """One run of the template, or the saved one: a run is kept with the values it was
        made with and the sheet's structure fingerprint, and is reused while both match,
        so a report re-run after a change elsewhere does not simulate the same case twice."""
        out_dir = Path(out_dir)
        memo = out_dir / "request.json"
        if memo.is_file() and (out_dir / f"{tag}.npz").is_file():
            try:
                prev = json.loads(memo.read_text(encoding="utf-8"))
                if prev.get("vars") == vars_ and prev.get("structure") == self.structure and self.structure:
                    return prev["result"] | {"reused": True}
            except (ValueError, KeyError):
                pass
        res = self.backend.template_run(vars_, out_dir, tag=tag)
        self.structure = res.get("structure") or self.structure
        memo.write_text(json.dumps({"vars": vars_, "structure": res.get("structure"), "result": res}, indent=1),
                        encoding="utf-8")
        return res

    def _run(self, overrides: dict, vin: float | None, tag: str) -> dict:
        vars_ = tp.var_request(self.filled, overrides)
        if vin is not None:
            vars_["VAR_DESIGN"]["Vin"] = tp.si(vin, "V")
        return self._call(vars_, self.runs_dir / tag, tag)

    def step(self, vin: float) -> dict:
        """The load step at ``vin``: the dataset, the values, and every reading off it."""
        if vin not in self._steps:
            tag = "step_vin" + f"{vin:g}".replace(".", "p")
            res = self._run({}, vin, tag)
            data = tp.load_npz(res["npz"])
            v = res["vars"]
            t_step, t_width = tp.parse_si(v["VAR_TEST"]["T_step"]), tp.parse_si(v["VAR_TEST"]["T_width"])
            i_low, i_high = tp.parse_si(v["VAR_TEST"]["I_low"]), tp.parse_si(v["VAR_TEST"]["I_high"])
            ls = tp.load_step(data, v)
            # the plateaus, stopping short of the transitions on either side: the second
            # half of the high level (which runs from the end of the rise to the start of
            # the fall) and the 20 us before the step
            hi0, hi1 = ls["windows_s"]["high"]
            hi_w = (0.5 * (hi0 + hi1), hi1 - 1e-6)
            lo_w = (max(0.0, t_step - 20e-6), t_step - 0.5e-6)
            vl = tp.load_voltage(data)
            self._steps[vin] = {
                "vin": vin, "data": data, "vars": v, "run": {k: res[k] for k in ("npz", "elapsed_s", "changed") if k in res},
                "i_low": i_low, "i_high": i_high, "t_step": t_step, "t_width": t_width, "fall_s": hi1,
                "load_step": ls,
                "high": tp.stage_numbers(data, v, *hi_w), "low": tp.stage_numbers(data, v, *lo_w),
                "level_high": tp.plateau(data["time"], vl, *hi_w),
                "level_low": tp.plateau(data["time"], vl, *lo_w),
                "vic_max": float(data["VIC"].max()) if "VIC" in data else None,
                "eff_high": tp.efficiency(data, v, *hi_w, i_high),
                "eff_low": tp.efficiency(data, v, *lo_w, i_low),
            }
        return self._steps[vin]

    def half(self) -> dict:
        """A steady run at half the rated load, nominal input: the efficiency's middle point."""
        if self._half is None:
            half = tp.si(0.5 * val(self.ctx.op["iout_max"]), "")
            res = self._run({"I_low": half, "I_high": half, "V_inj": "0"}, None, "half_load")
            data = tp.load_npz(res["npz"])
            v = res["vars"]
            t_end = float(data["time"][-1])
            w = (0.5 * t_end, t_end)
            self._half = {"data": data, "vars": v, "i": tp.parse_si(half), "level": tp.plateau(data["time"], tp.load_voltage(data), *w),
                          "stage": tp.stage_numbers(data, v, *w), "eff": tp.efficiency(data, v, *w, tp.parse_si(half))}
        return self._half

    def loop(self) -> dict:
        if self._loop is None:
            self._loop = tp.loop_gain_test(self.backend, self.ctx, self.filled, self.scen, self.runs_dir,
                                           run=self._call)
        return self._loop


def runs(ctx) -> TemplateRuns:
    r = ctx.__dict__.get("_template_runs")
    if r is None:
        r = TemplateRuns(ctx)
        ctx.__dict__["_template_runs"] = r
    return r


def note(ctx) -> str:
    R = runs(ctx)
    n = len(R.inputs)
    sourced = sum(1 for p in R.inputs.values() if p.sourced)
    return (f"every number from the simulation template {R.sheet} ({METHOD}), its VAR blocks filled from "
            f"the inputs: {sourced} of {n} values sourced, the rest the template's own (sim/inputs/template_vars.json)")


def _c(name, requirement, result, ok, inputs, **kw):
    return check(name, requirement, result, ok, METHOD, inputs, **kw)


def _vins(ctx):
    return ctx.vins


# ── the checks ────────────────────────────────────────────────────────────

def t_input_range(ctx):
    R = runs(ctx)
    lo, hi = ctx.limit_window
    band = min(R.vset - val(lo), val(hi) - R.vset)
    rows = [(v, R.step(v)["level_low"]["mean"], R.step(v)["level_high"]["mean"]) for v in _vins(ctx)]
    worst = max(max(abs(a - R.vset), abs(b - R.vset)) for _, a, b in rows)
    shown = "; ".join(f"{v:g} V: {a:.4f} V at {R.step(v)['i_low']:g} A, {b:.4f} V at {R.step(v)['i_high']:g} A" for v, a, b in rows)
    c = _c("Regulation over the input range", f"within {val(lo):.3f}-{val(hi):.3f} V at every input",
           shown, worst <= band, R.inputs | {"window low": lo, "window high": hi}, value=worst, limit=band)
    fig = figures.metric_vs_x(ctx.fig / "t_input_range.png", [v for v, _, _ in rows],
                              [{"title": "Level at the load", "ylabel": "V",
                                "series": {f"{R.step(rows[0][0])['i_low']:g} A": [a for _, a, _ in rows],
                                           f"{R.step(rows[0][0])['i_high']:g} A": [b for _, _, b in rows]},
                                "limit": val(hi), "limit_label": f"limit {val(hi):.3f} V",
                                "ymin": val(lo) - 0.5 * band, "ymax": val(hi) + 0.5 * band}],
                              xlabel="input voltage (V)", title="Regulated level vs input voltage, from the template")
    return [c], {"Output voltage vs input voltage": fig}


def t_accuracy(ctx):
    R = runs(ctx)
    lo, hi = ctx.limit_window
    levels = [x for v in _vins(ctx) for x in (R.step(v)["level_low"]["mean"], R.step(v)["level_high"]["mean"])]
    worst = max(abs(x - R.vset) for x in levels)
    band = min(R.vset - val(lo), val(hi) - R.vset)
    c = _c("Output accuracy", f"{val(lo):.3f}-{val(hi):.3f} V at the load",
           f"levels {min(levels):.4f}-{max(levels):.4f} V across the load over the input corners at both loads "
           f"(worst {worst * 1e3:.1f} mV from {R.vset:g} V)",
           worst <= band, R.inputs | {"window low": lo, "window high": hi}, value=worst, limit=band, layout=True,
           to_complete="the remote-sense path's drops are added after layout")
    fig = figures.window(ctx.fig / "t_accuracy.png", R.vset, min(levels), max(levels), val(lo), val(hi),
                         title="Output window at the load, from the template")
    return [c], {"Output voltage window at the load": fig}


def t_ripple(ctx):
    R = runs(ctx)
    lim = ctx.limit("Output ripple", "max", 0.015, "V")
    rows = [(v, i, R.step(v)[k]["pp"]) for v in _vins(ctx) for i, k in ((R.step(v)["i_low"], "level_low"), (R.step(v)["i_high"], "level_high"))]
    v_w, i_w, worst = max(rows, key=lambda r: r[2])
    c = _c("Output ripple", f"<= {val(lim) * 1e3:.0f} mVpp", f"worst {worst * 1e3:.1f} mVpp at {v_w:g} V, {i_w:g} A",
           worst <= val(lim), R.inputs | {"ripple limit": lim}, value=worst, limit=val(lim))
    nom = R.step(val(ctx.op["vin_nom"]))
    views = tp.plot_views(nom["data"], nom["vars"], ctx.fig / "t_ripple", f"Vin {nom['vin']:g} V")
    return [c], views


def t_load_transient(ctx):
    R = runs(ctx)
    lo, hi = ctx.transient_window
    max_dev = ctx.limit("Load transient", "max_dev", 0.035 * R.vset, "V")
    max_pp = ctx.limit("Load transient", "max_pp", 0.07 * R.vset, "V")
    subs = []
    for v in _vins(ctx):
        s = R.step(v)
        ls = s["load_step"]
        subs.append(_c(f"deviation at {v:g} V", f"<= {val(max_dev) * 1e3:.0f} mV and within {val(lo):.3f}-{val(hi):.3f} V",
                       f"dips to {ls['step_up']['min']:.4f} V and rises to {ls['step_down']['max']:.4f} V "
                       f"({s['i_low']:g} -> {s['i_high']:g} -> {s['i_low']:g} A at {ls['slew_a_per_s']:.2g} A/s)",
                       ls["deviation_max_v"] <= val(max_dev) and ls["step_up"]["min"] >= val(lo) and ls["step_down"]["max"] <= val(hi),
                       R.inputs | {"deviation limit": max_dev, "window low": lo, "window high": hi},
                       value=ls["deviation_max_v"], limit=val(max_dev)))
        subs.append(_c(f"peak-to-peak at {v:g} V", f"<= {val(max_pp) * 1e3:.0f} mVpp across both transitions",
                       f"{ls['excursion_pp_v'] * 1e3:.1f} mVpp; settles within {tp.SETTLE_BAND:.0%} in "
                       f"{(ls['step_up']['settle_s'] or 0) * 1e6:.0f} us up, {(ls['step_down']['settle_s'] or 0) * 1e6:.0f} us down",
                       ls["excursion_pp_v"] <= val(max_pp), R.inputs | {"peak-to-peak limit": max_pp},
                       value=ls["excursion_pp_v"], limit=val(max_pp)))
    nom = R.step(val(ctx.op["vin_nom"]))
    fig = tp.plot_load_step(nom["data"], nom["load_step"], ctx.fig / "t_load_step.png",
                            {"abs_lo": val(lo), "abs_hi": val(hi)},
                            f"Load step {nom['i_low']:g} -> {nom['i_high']:g} -> {nom['i_low']:g} A at Vin {nom['vin']:g} V, from the template")
    return subs, {"Load step response": str(fig)}


def t_startup(ctx):
    return [_c("Startup", "monotonic rise, soft start, overshoot within limit", "not run", None, {},
               to_complete="the template's Tran stops at 460 us and the soft start takes 2 ms; held until its "
                           "author lengthens the run (a T_stop variable or StopTime 2.5 ms)")], {}


def t_stability(ctx):
    R = runs(ctx)
    lg = R.loop()
    pm_min = ctx.limit("Loop stability", "pm", 45.0, "deg")
    gm_min = ctx.limit("Loop stability", "gm", 10.0, "dB")
    cross = lg.get("crossover")
    subs = []
    inj = lg.get("injection") or {}
    where = f"at {inj.get('I_high', '?')} A, {inj.get('V_inj', '?')} injected"
    if cross:
        subs.append(_c("phase margin", f">= {val(pm_min):.0f} deg",
                       f"{cross['phase_margin_deg']:.1f} deg at the {cross['fc_hz'] / 1e3:.1f} kHz crossover ({where}, "
                       f"{len(lg['points'])} injection runs)", cross["phase_margin_deg"] >= val(pm_min),
                       R.inputs | {"phase margin limit": pm_min}, value=cross["phase_margin_deg"], limit=val(pm_min), sense="min"))
    else:
        subs.append(_c("phase margin", f">= {val(pm_min):.0f} deg", "no 0 dB crossing between the injected frequencies",
                       None, R.inputs | {"phase margin limit": pm_min},
                       to_complete="widen the injection sweep (core/template.loop_gain_test lo/hi)"))
    subs.append(_c("gain margin", f">= {val(gm_min):.0f} dB", "not measured", None,
                   R.inputs | {"gain margin limit": gm_min},
                   to_complete="the injection runs stop at the 0 dB bracket; the -180 deg point needs runs to higher frequencies"))
    return subs, {"Loop gain": lg.get("figure", "")}


def _eff_points(ctx):
    R = runs(ctx)
    vin = val(ctx.op["vin_nom"])
    s, h = R.step(vin), R.half()
    pts = [(s["i_low"], s["eff_low"]), (h["i"], h["eff"]), (s["i_high"], s["eff_high"])]
    return [(i, e["efficiency"]) for i, e in pts if e and e.get("efficiency") is not None]


def t_efficiency(ctx):
    R = runs(ctx)
    lim = ctx.limit("Efficiency", "min", 0.85)
    pts = _eff_points(ctx)
    best_i, best = max(pts, key=lambda p: p[1])
    c = _c("Peak efficiency", f">= {val(lim):.1%} at its best load",
           f"{best:.1%} at {best_i:g} A, Vin {val(ctx.op['vin_nom']):g} V (" + ", ".join(f"{i:g} A: {e:.1%}" for i, e in pts) + ")",
           best >= val(lim), R.inputs | {"efficiency limit": lim},
           missing_model="gate, driver and bias losses, which the template does not model: an upper bound",
           value=best, limit=val(lim), sense="min")
    fig = figures.bars(ctx.fig / "t_efficiency.png", [f"{i:g} A" for i, _ in pts], [e * 100 for _, e in pts],
                       title=f"Efficiency from the template at Vin {val(ctx.op['vin_nom']):g} V (conduction, dead-time and capacitor losses)",
                       xlabel="efficiency (%)", limit=val(lim) * 100, limit_label=f"limit {val(lim):.0%}")
    return [c], {"Efficiency vs load current": fig}


def t_full_load(ctx):
    R = runs(ctx)
    lim = ctx.limit("Full-load efficiency", "min", 0.85)
    s = R.step(val(ctx.op["vin_nom"]))
    e = s["eff_high"]
    eta = e["efficiency"] if e else None
    c = _c("Full-load efficiency", f">= {val(lim):.1%} at {s['i_high']:g} A",
           f"{eta:.1%} (P_in {e['p_in_w']:.2f} W at the board, after {e.get('p_source_loss_w', 0.0):.2f} W in the "
           f"template's source resistance; P_out {e['p_out_w']:.2f} W across the load)" if eta is not None else "no input current saved",
           None if eta is None else eta >= val(lim), R.inputs | {"efficiency limit": lim},
           missing_model="gate, driver and bias losses, which the template does not model: an upper bound",
           value=eta, limit=val(lim), sense="min")
    return [c], {}


def t_thermal(ctx):
    R = runs(ctx)
    tj_max = ctx.limit("Thermal", "tj_max", 125.0, "°C")
    amb = ctx.limit("Thermal", "ambient", 25.0, "°C")
    theta = ctx.p("ic", "theta_ja", "K/W", "theta_JA")
    s = R.step(val(ctx.op["vin_max"]))
    e = s["eff_high"]
    if not e or theta is None:
        return [_c("Thermal", f"Tj <= {val(tj_max):g} C", "no loss figure or no theta_JA", None, R.inputs,
                   to_complete="the power stage's theta_JA (ic.theta_ja) and a run with the input current saved")], {}
    p_loss = e["p_in_w"] - e["p_out_w"]
    p_stage = p_loss / max(1, ctx.phases)
    tj = val(amb) + val(theta) * p_stage
    c = _c("Power-stage junction temperature", f"<= {val(tj_max):g} C",
           f"{tj:.0f} C: {p_loss:.2f} W total loss at Vin {s['vin']:g} V, {s['i_high']:g} A, all of it laid on the "
           f"{ctx.phases} stages ({p_stage:.2f} W each) at theta_JA {val(theta):g} K/W above {val(amb):g} C",
           tj <= val(tj_max), R.inputs | {"theta_JA": theta, "ambient": amb, "Tj limit": tj_max},
           missing_model="theta_JA is the datasheet test board's, and the template's losses omit gate and driver loss",
           value=tj, limit=val(tj_max))
    fig = figures.bars(ctx.fig / "t_thermal.png", ["P_in", "P_out", "loss"], [e["p_in_w"], e["p_out_w"], p_loss],
                       title=f"Power at Vin {s['vin']:g} V, {s['i_high']:g} A, from the template", xlabel="W")
    return [c], {"Losses at Vin max, full load": fig}


def t_short(ctx):
    return [_c("Short-circuit protection", "peak current within the inductor's rating; recovers", "not run", None, {},
               to_complete="the template's load is a current source, so an output short cannot be asked of it; "
                           "the per-phase current limit (I_limit) is in the sheet, a short's recovery is not")], {}


def t_balance(ctx):
    R = runs(ctx)
    tol = ctx.limit("Phase current balance", "max_spread", 0.05)
    if ctx.phases == 1:
        return [_c("Phase current balance", "n/a", "the design is single-phase", None, {})], {}
    rows = []
    for v in _vins(ctx):
        ph = R.step(v)["high"]["phases"]
        means = [ph[k]["i_mean_a"] for k in sorted(ph)]
        avg = sum(means) / len(means)
        rows.append((v, (max(means) - min(means)) / avg if avg else 0.0, means))
    v_w, spread, legs = max(rows, key=lambda r: r[1])
    c = _c("Phase current balance", f"spread <= {val(tol):.0%} of the mean leg current",
           f"worst {spread:.2%} at {v_w:g} V, {R.step(v_w)['i_high']:g} A (legs " + ", ".join(f"{x:.2f} A" for x in legs) + ")",
           spread <= val(tol), R.inputs | {"balance limit": tol}, value=spread, limit=val(tol))
    fig = figures.bars(ctx.fig / "t_balance.png", [f"{v:g} V" for v, _, _ in rows], [s * 100 for _, s, _ in rows],
                       title="Phase current spread at full load, from the template", xlabel="spread (% of the mean)",
                       limit=val(tol) * 100, limit_label=f"limit {val(tol):.0%}")
    return [c], {"Phase current balance": fig}


def t_interleave(ctx):
    R = runs(ctx)
    if ctx.phases == 1:
        return [_c("Phase interleaving", "n/a", "the design is single-phase", None, {})], {}
    tol = val(ctx.limit("Phase interleaving", "max_error", 0.05))
    rows = [(v, R.step(v)["high"].get("interleave")) for v in _vins(ctx)]
    rows = [(v, r) for v, r in rows if r]
    if not rows:
        return [_c("Phase interleaving", f"{360 / ctx.phases:.0f} deg between legs", "no PWM edges resolved", None, R.inputs)], {}
    v_w, r = max(rows, key=lambda x: x[1]["error_fraction"])
    e = r["error_fraction"]
    c = _c("Phase interleaving", f"{360 / ctx.phases:.0f} deg between legs (within {tol * 360:.0f} deg)",
           f"worst {e * 360:.1f} deg from nominal at {v_w:g} V (leg 2 at {r['lag_fraction'] * 360:.1f} deg, "
           f"{r['fsw_hz'] / 1e3:.0f} kHz per phase)", e <= tol, R.inputs, value=e, limit=tol,
           to_complete="this is the template's generic controller's timing, not the MP2888A's")
    return [c], {}


def t_line(ctx):
    return [_c("Line transient", "deviation within limit", "not run", None, {},
               to_complete="V_IN on the template is a DC source; a line step needs a pulsed source its author adds")], {}


def t_light(ctx):
    R = runs(ctx)
    lim = ctx.limit("Light-load behaviour", "ripple", 0.015, "V")
    lo, hi = ctx.limit_window
    s = R.step(val(ctx.op["vin_nom"]))
    lvl = s["level_low"]
    c = _c("Light-load output", f"ripple <= {val(lim) * 1e3:.0f} mVpp and within the window at {s['i_low']:g} A",
           f"{lvl['pp'] * 1e3:.1f} mVpp about {lvl['mean']:.4f} V at {s['i_low']:g} A, Vin {s['vin']:g} V",
           lvl["pp"] <= val(lim) and val(lo) <= lvl["mean"] <= val(hi), R.inputs | {"ripple limit": lim},
           value=lvl["pp"], limit=val(lim))
    data = s["data"]
    t0, t1 = lvl["window_s"] if "window_s" in lvl else (max(0.0, s["t_step"] - 20e-6), s["t_step"])
    m = (data["time"] >= t0) & (data["time"] <= t1)
    vl = tp.load_voltage(data)
    fig = figures.curves(ctx.fig / "t_light_load.png",
                         [{"ylabel": "V across the load", "series": {tp.load_voltage_name(data): (data["time"][m] * 1e6, vl[m])}}],
                         title=f"Light load, {s['i_low']:g} A at Vin {s['vin']:g} V, from the template", xlabel="time (us)")
    return [c], {"Light-load output": fig}


def t_s01(ctx):
    R = runs(ctx)
    sw_max = ctx.p("ic", "sw_abs_max", "V", "SW abs max")
    sw_min = ctx.p("ic", "sw_abs_min", "V", "SW abs min")
    vin_abs = ctx.p("ic", "vin_abs_max", "V", "VIN abs max")
    peak, floor, vic = -math.inf, math.inf, -math.inf
    at = None
    for v in _vins(ctx):
        s = R.step(v)
        for win in ("high", "low"):
            for ph in s[win]["phases"].values():
                if ph.get("sw_max_v", -math.inf) > peak:
                    peak, at = ph["sw_max_v"], (v, s["i_high"] if win == "high" else s["i_low"])
                floor = min(floor, ph.get("sw_min_v", math.inf))
        if s["vic_max"] is not None:
            vic = max(vic, s["vic_max"])
    subs = []
    if sw_max is not None:
        subs.append(_c("switch-node peak", f"<= {val(sw_max):g} V", f"{peak:.2f} V at Vin {at[0]:g} V, {at[1]:g} A",
                       peak <= val(sw_max), R.inputs | {"SW abs max": sw_max}, value=peak, limit=val(sw_max), layout=True))
    if sw_min is not None:
        subs.append(_c("switch-node minimum", f">= {val(sw_min):g} V", f"{floor:.2f} V (the rating's duration is not evaluated)",
                       floor >= val(sw_min), R.inputs | {"SW abs min": sw_min}, value=floor, limit=val(sw_min), sense="min", layout=True))
    if vin_abs is not None and vic > -math.inf:
        subs.append(_c("VIN pin peak", f"<= {val(vin_abs):g} V", f"{vic:.2f} V", vic <= val(vin_abs),
                       R.inputs | {"VIN abs max": vin_abs}, value=vic, limit=val(vin_abs), layout=True))
    if not subs:
        subs.append(_c("Switch-node peak", "VIN and SW absolute maximum ratings", f"SW peak {peak:.2f} V, min {floor:.2f} V",
                       None, R.inputs, to_complete="the power stage's VIN and SW absolute maximum ratings", value=peak, layout=True))
    s = R.step(val(ctx.op["vin_max"]))
    data = s["data"]
    w0 = s.get("fall_s", s["t_step"] + s["t_width"]) - 40e-6       # late on the high plateau
    m = (data["time"] >= w0) & (data["time"] <= w0 + 10e-6)
    limits = [(val(x), f"{n} {val(x):g} V") for n, x in (("SW abs max", sw_max), ("VIN abs max", vin_abs), ("SW abs min", sw_min)) if x is not None]
    series = {f"SW{k}": (data["time"][m] * 1e6, data[f"SW{k}"][m]) for k in (1, 2) if f"SW{k}" in data}
    if "VIC" in data:
        series["VIN pin"] = (data["time"][m] * 1e6, data["VIC"][m])
    fig = figures.curves(ctx.fig / "t_s01_switch_node.png", [{"ylabel": "V", "series": series, "limits": limits}],
                         title=f"Switch nodes and VIN pin at Vin {s['vin']:g} V, {s['i_high']:g} A, from the template", xlabel="time (us)")
    return subs, {"Switch node and VIN pin": fig}


def t_s02(ctx):
    R = runs(ctx)
    isat = ctx.p("inductor", "isat", "A", "Isat")
    irms = ctx.p("inductor", "irms", "A", "Irms")
    peak, pp, mean, at = -math.inf, 0.0, 0.0, None
    for v in _vins(ctx):
        s = R.step(v)
        for ph in s["high"]["phases"].values():
            if ph["i_peak_a"] > peak:
                peak, pp, mean, at = ph["i_peak_a"], ph["i_ripple_pp_a"], ph["i_mean_a"], v
    rms = math.sqrt(mean ** 2 + pp ** 2 / 12)
    subs = []
    if isat is not None:
        subs.append(_c("peak against Isat", f"<= {val(isat):g} A", f"{peak:.2f} A at Vin {at:g} V, full load",
                       peak <= val(isat), R.inputs | {"Isat": isat}, value=peak, limit=val(isat)))
    if irms is not None:
        subs.append(_c("RMS against Irms", f"<= {val(irms):g} A", f"{rms:.2f} A (mean {mean:.2f} A, ripple {pp:.2f} App)",
                       rms <= val(irms), R.inputs | {"Irms": irms}, value=rms, limit=val(irms)))
    if not subs:
        subs.append(_c("Inductor currents", "Isat and Irms ratings", f"peak {peak:.2f} A, RMS {rms:.2f} A", None, R.inputs,
                       to_complete="the inductor's Isat and Irms ratings", value=peak))
    fig = figures.bars(ctx.fig / "t_s02_inductor.png", ["peak", "Isat", "RMS", "Irms"],
                       [peak, val(isat) if isat else 0.0, rms, val(irms) if irms else 0.0],
                       title="Inductor currents against ratings, from the template", xlabel="A (0 = rating not given)")
    return subs, {"Inductor currents against ratings": fig}


def t_s03(ctx):
    return [_c("Input capacitor RMS current", "within each capacitor's rating", "not measured", None, {},
               to_complete="the input ceramics' branch current is not a saved quantity on the template "
                           "(only V_IN.i is); its author can add SaveCurrent on the branch")], {}


def t_s04(ctx):
    return [_c("Input network", "Middlebrook margin and hot-plug", "not measured", None, {},
               to_complete="the template has no input-impedance probe; its author can add one, or the "
                           "closed-form check stays outside the template's numbers")], {}


def t_s05(ctx):
    if ctx.board is None:
        return [_c("Layout copper and parasitics", "extracted parasitics in the model", "pre-layout", None, {},
                   to_complete="after layout the extracted path and return parasitics go into VAR_ASSUMED "
                               "(R_path, L_path, R_ret, L_ret, L_hot, R_hot) and the suite is re-run", layout=True)], {}
    return [_c("Layout copper and parasitics", "extracted parasitics in the model", "not yet carried into the template", None, {},
               to_complete="write the board's extracted parasitics into VAR_ASSUMED", layout=True)], {}


def t_s06(ctx):
    R = runs(ctx)
    vin = val(ctx.op["vin_nom"])
    s = R.step(vin)
    i_leg = s["i_high"] / max(1, ctx.phases)
    rds_hs, rds_ls = ctx.p("ic", "rds_hs"), ctx.p("ic", "rds_ls")
    # The closed form takes the frequency the sheet actually switched at, read from its
    # PWM edges. The template's generic controller sets the on-time as Vout/(Vin x Fsw)
    # and lets the off-time follow regulation, so with the conduction drops it runs above
    # the nominal Fsw (458 kHz for 400 kHz here); compared at the nominal frequency the
    # two methods disagreed by 12 % about the same waveform.
    il = s["high"].get("interleave") or {}
    f_meas = il.get("fsw_hz")
    f_used = Param(f_meas, "Hz", "the template's PWM edges", "measured fSW") if f_meas else ctx.fsw
    dil = bk.inductor_ripple_pp_loaded(vin, R.vset, val(ctx.L), val(f_used), i_leg,
                                       r_hs=val(rds_hs) if rds_hs else 0.0, r_ls=val(rds_ls) if rds_ls else 0.0,
                                       r_dcr=val(ctx.pd("inductor", "dcr", "inductor DCR")))
    ph = s["high"]["phases"][min(s["high"]["phases"])]
    rows = [("inductor ripple", ph["i_ripple_pp_a"], dil), ("inductor peak", ph["i_peak_a"], i_leg + dil / 2)]
    errs = [abs(a - b) / b for _, a, b in rows]
    worst = max(errs)
    freq_note = (f" at the template's measured {f_meas / 1e3:.0f} kHz (its on-time law runs above the nominal "
                 f"{val(ctx.fsw) / 1e3:.0f} kHz)" if f_meas else "")
    c = _c("Template against closed form", "agree within 10 %",
           "; ".join(f"{n}: template {a:.3f} A, closed form {b:.3f} A ({e:.1%})" for (n, a, b), e in zip(rows, errs))
           + freq_note,
           worst <= 0.10, {"L": ctx.L, "fSW": f_used, "Vin": ctx.op["vin_nom"], "RDS(on) high side": rds_hs,
                           "RDS(on) low side": rds_ls}, value=worst, limit=0.10)
    fig = figures.bars(ctx.fig / "t_s06_validation.png", [n for n, _, _ in rows], [e * 100 for e in errs],
                       title=f"Template vs closed form at Vin {vin:g} V, {s['i_high']:g} A", xlabel="disagreement (%)",
                       limit=10.0, limit_label="10 %")
    return [c], {"Template against closed form": fig}


# ── the slots ─────────────────────────────────────────────────────────────

def slots(ctx) -> list[Slot]:
    """The standard list, answered from the template: the same ids, names and order as
    buck.slots, the methods and charts the template's."""
    def rid(cat, dflt):
        return ctx.req(cat, dflt)[0]

    out = [
        Slot(rid("Input range", "R-01"), "Input range", METHOD, ["Output voltage vs input voltage"], t_input_range,
             "regulates over the input range"),
        Slot(rid("Output accuracy", "R-02"), "Output accuracy", METHOD, ["Output voltage window at the load"], t_accuracy,
             "within the output window", layout=True),
        Slot(rid("Output ripple", "R-03"), "Output ripple", METHOD,
             ["Output voltage ripple (AC part)", "Inductor current", "Switch-node voltage", "PWM signals"], t_ripple, "ripple limit"),
        Slot(rid("Load transient", "R-04"), "Load transient", METHOD, ["Load step response"], t_load_transient,
             "deviation and settling"),
        Slot(rid("Startup", "R-05"), "Startup", METHOD, [], t_startup, "overshoot, inrush, monotonic"),
        Slot(rid("Loop stability", "R-06"), "Loop stability", METHOD + ", loop gain by its injection source",
             ["Loop gain"], t_stability, "phase and gain margin"),
        Slot(rid("Efficiency", "R-07"), "Efficiency", METHOD, ["Efficiency vs load current"], t_efficiency,
             "peak efficiency limit"),
        Slot(rid("Thermal", "R-08"), "Thermal", METHOD + ", theta_JA", ["Losses at Vin max, full load"], t_thermal,
             "temperature limits"),
        Slot(rid("Short-circuit protection", "R-09"), "Short-circuit protection", METHOD, [], t_short,
             "peak current within Isat; recovers"),
    ]
    for cat, name, fn, charts, crit in (
            ("Full-load efficiency", "Full-load efficiency", t_full_load, [], "efficiency at the rated load"),
            ("Phase current balance", "Phase current balance", t_balance, ["Phase current balance"],
             "each leg within the stated spread"),
            ("Phase interleaving", "Phase interleaving", t_interleave, [], "legs 1/n of a period apart")):
        r_, rec = ctx.req(cat, None)
        if rec is not None:
            out.append(Slot(r_, name, METHOD, charts, fn, crit))
    for cat, short in OPTIONAL:
        r_, rec = ctx.req(cat, None)
        if rec is not None:
            fn, chart = (t_line, []) if short == "Line transient" else (t_light, ["Light-load output"])
            out.append(Slot(r_, cat, METHOD, chart, fn, rec.get("criterion", "")))
    sup = [("S-01", "Switch-node and pin stress", ["Switch node and VIN pin"], t_s01, True),
           ("S-02", "Inductor", ["Inductor currents against ratings"], t_s02, False),
           ("S-03", "Input capacitor RMS current", [], t_s03, False),
           ("S-04", "Input network", [], t_s04, False),
           ("S-05", "Layout copper and parasitics", [], t_s05, True),
           ("S-06", "Model validation", ["Template against closed form"], t_s06, False)]
    for sid, name, charts, fn, lay in sup:
        cat = SUPPLEMENTARY_SPEC.get(sid)
        out.append(Slot(rid(cat, sid) if cat else sid, name, METHOD, charts, fn, layout=lay))
    return out
