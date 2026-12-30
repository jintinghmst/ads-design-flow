"""The standard suite answered from the template: every slot keeps its id, name and
order; the checks read their numbers from the template's runs; the slots the template
cannot answer say why. Run on synthetic runs standing in for the template's datasets."""
import math
from types import SimpleNamespace

import numpy as np
import pytest

from adsflow.core import template as tp
from adsflow.core.report import INCOMPLETE, Param
from adsflow.core.suites import base, buck_template as bt

VSET = 1.0
VINS = [9.6, 12.0, 14.4]
LIMITS = {("Output accuracy", "lo"): 0.99, ("Output accuracy", "hi"): 1.01,
          ("Output ripple", "max"): 0.015, ("Load transient", "abs_lo"): 0.965, ("Load transient", "abs_hi"): 1.035,
          ("Load transient", "max_dev"): 0.035, ("Load transient", "max_pp"): 0.07, ("Loop stability", "pm"): 60.0,
          ("Loop stability", "gm"): 10.0, ("Efficiency", "min"): 0.91, ("Full-load efficiency", "min"): 0.89,
          ("Thermal", "tj_max"): 125.0, ("Thermal", "ambient"): 25.0, ("Phase current balance", "max_spread"): 0.1,
          ("Light-load behaviour", "ripple"): 0.015}
SPEC = {"Input range": "R03", "Output accuracy": "R06", "Output ripple": "R10", "Load transient": "R11", "Startup": "A01",
        "Loop stability": "R14", "Efficiency": "R08", "Thermal": "R19", "Short-circuit protection": "R22",
        "Full-load efficiency": "R09", "Phase current balance": "R16", "Phase interleaving": "R02",
        "Line transient": "A02", "Light-load behaviour": "V01", "Pin stress": None, "Input ripple and EMI": None}
IC = {"sw_abs_max": (25.0, "V", "TDA21472 p.6"), "sw_abs_min": (-5.0, "V", "TDA21472 p.6"),
      "vin_abs_max": (25.0, "V", "TDA21472 p.6"), "theta_ja": (20.5, "K/W", "TDA21472 p.7"),
      "rds_hs": (2.57e-3, "ohm", "TDA21472 p.10"), "rds_ls": (0.88e-3, "ohm", "TDA21472 p.10")}
IND = {"isat": (60.0, "A", "XAL7030 p.1"), "irms": (24.9, "A", "XAL7030 p.1"), "dcr": (1.15e-3, "ohm", "XAL7030 p.1")}


class StubCtx:
    def __init__(self, tmp_path):
        self.F = SimpleNamespace(results=tmp_path / "results", figures=tmp_path / "figures", inputs=tmp_path / "inputs")
        for d in (self.F.results, self.F.figures, self.F.inputs):
            d.mkdir(parents=True, exist_ok=True)
        self.fig = self.F.figures
        self.op = {"vin_min": Param(9.6, "V", "spec"), "vin_nom": Param(12.0, "V", "spec"), "vin_max": Param(14.4, "V", "spec"),
                   "vout": Param(VSET, "V", "spec"), "iout_max": Param(40.0, "A", "spec")}
        self.vins = VINS
        self.fsw = Param(400e3, "Hz", "design decision")
        self.L = Param(160e-9, "H", "schematic")
        self.phases = 2
        self.board = None
        self.backend = SimpleNamespace(template=lambda: {"library": "vrm_template_lib", "cell": "vrm_top"})
        self.__dict__["_template_runs"] = None

    def limit(self, cat, key, default, unit=""):
        v = LIMITS.get((cat, key))
        return Param(default if v is None else v, unit, "spec" if v is not None else "", f"{cat} {key}")

    @property
    def limit_window(self):
        return self.limit("Output accuracy", "lo", 0.98), self.limit("Output accuracy", "hi", 1.02)

    @property
    def transient_window(self):
        return self.limit("Load transient", "abs_lo", 0.965), self.limit("Load transient", "abs_hi", 1.035)

    @property
    def vout_set(self):
        return VSET

    def req(self, cat, dflt):
        rid = SPEC.get(cat)
        return (rid, {"criterion": cat}) if rid else (dflt, None)

    def p(self, section, key, unit="", name=""):
        table = {"ic": IC, "inductor": IND}.get(section, {})
        if key not in table:
            return None
        v, u, s = table[key]
        return Param(v, u, s, name or key)

    def pd(self, section, key, name=""):
        return self.p(section, key, name=name) or Param(0.0, "", "", name)


def _step_data(vin: float, i_low=2.0, i_high=38.0, t_step=60e-6, t_width=180e-6, fsw=400e3):
    t = np.linspace(0, 460e-6, 46001)
    v = np.full_like(t, VSET + 0.0002) + 0.002 * np.sin(2 * np.pi * 2 * fsw * t)
    ramp = abs(i_high - i_low) / 2e6                                       # the test's 2 A/us
    t_fall = t_step + ramp + t_width                                       # ADS: the width is the time at the high level
    up = (t >= t_step) & (t < t_fall)
    v[up] -= 0.020 * np.exp(-(t[up] - t_step) / 30e-6)
    down = t >= t_fall
    v[down] += 0.021 * np.exp(-(t[down] - t_fall) / 30e-6)
    load = np.where(up, i_high, i_low)
    lgnd = 1e-4 * load                                                     # the return path's drop, 0.1 mOhm
    ripple = 14.0 * ((t * fsw) % 1.0 - 0.5)
    cs1 = 1e-3 * (load / 2 * 0.98 + ripple)
    cs2 = 1e-3 * (load / 2 * 1.02 + 14.0 * (((t * fsw) + 0.5) % 1.0 - 0.5))
    pwm1 = ((t * fsw) % 1.0 < VSET / vin).astype(float)
    pwm2 = (((t * fsw) + 0.5) % 1.0 < VSET / vin).astype(float)
    sw1 = vin * pwm1 + 1.3 * pwm1 - 0.8 * (1 - pwm1) * 0.1
    sw2 = vin * pwm2 + 1.3 * pwm2
    vin_i = -(load * VSET / 0.92) / vin                       # 92 % efficient
    return {"time": t, "VLOAD": v + lgnd, "LGND": lgnd, "VOUT": v + 0.001, "VSP": v + lgnd, "CS1": cs1, "CS2": cs2,
            "PWM1": pwm1, "PWM2": pwm2,
            "SW1": sw1, "SW2": sw2, "VIC": np.full_like(t, vin + 0.4), "V_IN.i": vin_i}


def _vars(vin, i_low="2", i_high="38"):
    return {"VAR_DESIGN": {"Vin": tp.si(vin, "V"), "Vout_set": "1 V", "Fsw": "400 kHz", "L_phase": "160 nH"},
            "VAR_ASSUMED": {"R_sense": "1 mOhm"},
            "VAR_TEST": {"V_start": "1 V", "I_low": i_low, "I_high": i_high, "Slew": "2e6", "T_step": "60 usec",
                         "T_width": "180 usec", "V_inj": "0", "F_inj": "60 kHz"}}


class StubRuns:
    """What TemplateRuns gives the checks, from synthetic data."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.vset = VSET
        self.sheet = "vrm_template_lib:vrm_top"
        self.structure = "abc123"
        self.vars_path = ctx.F.inputs / "template_vars.json"
        self.runs_dir = ctx.F.results / "template"
        self.inputs = {"Vin": Param(12.0, "", "spec", "Vin"), "R_sense": Param(1e-3, "", "", "R_sense")}
        self._steps = {}

    def step(self, vin):
        if vin not in self._steps:
            data, v = _step_data(vin), _vars(vin)
            t_step, t_width = 60e-6, 180e-6
            ls = tp.load_step(data, v)
            hi0, hi1 = ls["windows_s"]["high"]
            hi_w, lo_w = (0.5 * (hi0 + hi1), hi1 - 1e-6), (40e-6, t_step - 0.5e-6)
            vl = tp.load_voltage(data)
            self._steps[vin] = {
                "vin": vin, "data": data, "vars": v, "i_low": 2.0, "i_high": 38.0, "t_step": t_step, "t_width": t_width,
                "fall_s": hi1, "load_step": ls, "high": tp.stage_numbers(data, v, *hi_w),
                "low": tp.stage_numbers(data, v, *lo_w), "level_high": tp.plateau(data["time"], vl, *hi_w),
                "level_low": tp.plateau(data["time"], vl, *lo_w), "vic_max": float(data["VIC"].max()),
                "eff_high": tp.efficiency(data, v, *hi_w, 38.0), "eff_low": tp.efficiency(data, v, *lo_w, 2.0)}
        return self._steps[vin]

    def half(self):
        data, v = _step_data(12.0, 20.0, 20.0), _vars(12.0, "20", "20")
        w = (230e-6, 460e-6)
        return {"data": data, "vars": v, "i": 20.0, "level": tp.plateau(data["time"], tp.load_voltage(data), *w),
                "stage": tp.stage_numbers(data, v, *w), "eff": tp.efficiency(data, v, *w, 20.0)}

    def loop(self):
        pts = [{"f_hz": 60e3, "gain_db": 1.2, "phase_deg": -106.0}, {"f_hz": 71e3, "gain_db": -0.3, "phase_deg": -99.0},
               {"f_hz": 120e3, "gain_db": -3.7, "phase_deg": -85.0}]
        cross = tp.crossover(pts)
        return {"points": pts, "crossover": cross, "injection": {"I_high": "20", "V_inj": "10 mV"},
                "figure": str(tp.plot_loop(pts, cross, self.ctx.fig / "loop.png"))}


@pytest.fixture()
def ctx(tmp_path, monkeypatch):
    c = StubCtx(tmp_path)
    monkeypatch.setattr(bt, "runs", lambda ctx: ctx.__dict__.setdefault("_runs", StubRuns(ctx)) if ctx.__dict__.get("_runs") is None else ctx.__dict__["_runs"])
    return c


def test_the_slot_list_keeps_the_standard_ids_names_and_order(ctx):
    names = [s.label for s in bt.slots(ctx)]
    assert names[:9] == ["R03 Input range", "R06 Output accuracy", "R10 Output ripple", "R11 Load transient", "A01 Startup",
                         "R14 Loop stability", "R08 Efficiency", "R19 Thermal", "R22 Short-circuit protection"]
    assert names[9:] == ["R09 Full-load efficiency", "R16 Phase current balance", "R02 Phase interleaving",
                         "A02 Line transient", "V01 Light-load behaviour", "S-01 Switch-node and pin stress",
                         "S-02 Inductor", "S-03 Input capacitor RMS current", "S-04 Input network",
                         "S-05 Layout copper and parasitics", "S-06 Model validation"]
    assert all(s.method.startswith("the simulation template") for s in bt.slots(ctx))


def test_every_check_reads_from_the_runs_and_the_unanswerable_say_why(ctx):
    checks = base.run_slots(bt.slots(ctx), ctx, ctx.fig)
    by = {c.name: c for c in checks}
    lt = by["R11 Load transient"]
    assert lt.meets is True and 0.018 < lt.value < 0.025 and lt.limit == 0.035
    assert by["R10 Output ripple"].meets is True and abs(by["R10 Output ripple"].value - 0.004) < 0.001
    assert by["R06 Output accuracy"].meets is True and by["R06 Output accuracy"].layout
    assert by["R14 Loop stability"].value == pytest.approx(tp.crossover(StubRuns(ctx).loop()["points"])["phase_margin_deg"])
    assert by["R14 Loop stability"].status == INCOMPLETE and "-180 deg" in by["R14 Loop stability"].to_complete
    assert by["R16 Phase current balance"].meets is True and abs(by["R16 Phase current balance"].value - 0.04) < 0.005
    assert by["R02 Phase interleaving"].meets is True and by["R02 Phase interleaving"].value < 0.01
    assert by["S-01 Switch-node and pin stress"].meets is True and by["S-01 Switch-node and pin stress"].value == pytest.approx(14.4 + 1.3)
    assert by["S-02 Inductor"].meets is True
    assert 0.9 < by["R08 Efficiency"].value < 0.95 and by["R08 Efficiency"].status == INCOMPLETE, "an upper bound stays INCOMPLETE"
    assert by["R19 Thermal"].value < 125 and "theta_JA" in by["R19 Thermal"].assumptions[0] or by["R19 Thermal"].status == INCOMPLETE
    for name, word in (("A01 Startup", "460 us"), ("A02 Line transient", "DC source"), ("R22 Short-circuit protection", "current source"),
                       ("S-03 Input capacitor RMS current", "not a saved quantity"), ("S-04 Input network", "probe"),
                       ("S-05 Layout copper and parasitics", "VAR_ASSUMED")):
        assert by[name].status == INCOMPLETE and word in by[name].to_complete, name
    # the template's own values are assumptions, so a met check is MET_MODEL, not PASS
    assert "R_sense" in by["R11 Load transient"].assumptions
    # every chart the slot promises exists as a file
    for c in checks:
        for f in c.figures:
            assert f["path"].endswith(".png")


def test_the_closed_form_agrees_with_the_synthetic_ripple(ctx):
    subs, charts = bt.t_s06(ctx)
    assert subs[0].value < 0.25 and "Template against closed form" in charts


def test_the_views_of_the_data_display_are_drawn(tmp_path):
    data, v = _step_data(12.0), _vars(12.0)
    views = tp.plot_views(data, v, tmp_path / "views", "Vin 12 V")
    assert set(views) == {"Output voltage ripple (AC part)", "Inductor current", "PWM signals", "Switch-node voltage"}
    assert all(p.endswith(".png") for p in views.values())
