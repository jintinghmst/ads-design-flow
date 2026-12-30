"""The simulation template: values written the way the template writes them, the test
block per scenario, and the readers that take every number from its dataset -- the load
step, the plateaus, the phases, and the loop gain by injection -- checked on waveforms
built to known answers."""
import math

import numpy as np
import pytest

from adsflow.core import template as tp
from adsflow.core.report import Param


def test_values_are_written_as_the_template_writes_them_and_read_back():
    assert tp.si(0.00115, "ohm") == "1.15 mOhm"
    assert tp.si(1.6e-7, "H") == "160 nH"
    assert tp.si(2e-3, "s") == "2 msec" and tp.si(5.5e-8, "s") == "55 nsec"
    assert tp.si(4e5, "Hz") == "400 kHz" and tp.si(12.0, "V") == "12 V" and tp.si(2.2e-5, "F") == "22 uF"
    assert tp.si(36, "") == "36" and tp.si(2e6, "") == "2e6" and tp.si(12600, "") == "12600"
    assert tp.si(1e-6, "") == "1e-6" and tp.si(-0.5, "") == "-0.5"
    for text, value in (("180 usec", 180e-6), ("2e6", 2e6), ("1.15 mOhm", 1.15e-3), ("0.708 nH", 0.708e-9),
                        ("60 kHz", 60e3), ("1.0 V", 1.0), ("12 V", 12.0), ("36", 36.0), ("9 mOhm", 9e-3)):
        assert abs(tp.parse_si(text) - value) <= 1e-9 * max(1.0, abs(value)), text
    for v, u in ((0.00115, "ohm"), (1.6e-7, "H"), (2e-3, "s"), (4e5, "Hz"), (7.079e-10, "H")):
        assert abs(tp.parse_si(tp.si(v, u)) - v) <= 1e-6 * v


def _vars(**test):
    base = {"V_start": "1.0 V", "I_low": "2", "I_high": "38", "Slew": "2e6", "T_step": "60 usec",
            "T_width": "180 usec", "V_inj": "0", "F_inj": "60 kHz", "V_trim0": "-0.0166*V_start"}
    base.update(test)
    return {"VAR_DESIGN": {"Vout_set": "1.0 V", "Vin": "12 V"}, "VAR_ASSUMED": {}, "VAR_TEST": base}


def test_the_load_step_is_read_across_the_load_with_the_pulse_timing_of_ads():
    # ADS's pulse: the rise starts at T_step and takes (I_high - I_low) / Slew = 18 us; its
    # Width is the time at the high level, so the fall starts at 60 + 18 + 180 = 258 us
    t = np.linspace(0, 460e-6, 46001)
    v = np.full_like(t, 1.002) + 0.002 * np.sin(2 * np.pi * 800e3 * t)      # 4 mVpp ripple about 1.002 V
    up = (t >= 60e-6) & (t < 258e-6)
    v[up] -= 0.025 * np.exp(-(t[up] - 60e-6) / 40e-6)                     # 25 mV dip, recovering
    down = t >= 258e-6
    v[down] += 0.020 * np.exp(-(t[down] - 258e-6) / 20e-6)                 # 20 mV bump
    load = np.where((t >= 78e-6) & (t < 258e-6), 38.0, 2.0)
    lgnd = 1e-4 * load                                                      # the return path's drop: 3.8 mV at 38 A
    data = {"time": t, "VLOAD": v + lgnd, "LGND": lgnd}
    r = tp.load_step(data, _vars())
    assert r["load_voltage"] == "VLOAD - LGND"
    assert r["windows_s"]["high"] == pytest.approx([78e-6, 258e-6])
    assert r["windows_s"]["after"] == pytest.approx([276e-6, 460e-6])
    assert abs(r["before"]["mean"] - 1.002) < 1e-3 and abs(r["before"]["pp"] - 0.004) < 5e-4
    assert abs(r["step_up"]["undershoot_v"] - 0.025) < 0.003
    assert abs(r["step_down"]["overshoot_v"] - 0.022) < 0.004
    assert 0.02 < r["deviation_max_v"] < 0.03 and 0.04 < r["excursion_pp_v"] < 0.06
    assert r["ramp_s"] == pytest.approx(18e-6)
    assert r["step_up"]["settle_s"] is not None and 0 < r["step_up"]["settle_s"] < 60e-6
    # against ground the 38 A level reads the return path's 3.8 mV high; across the load it does not
    across = tp.plateau(t, tp.load_voltage(data), 200e-6, 257e-6)["mean"]
    assert abs(across - 1.002) < 1e-3
    assert tp.plateau(t, data["VLOAD"], 200e-6, 257e-6)["mean"] - across == pytest.approx(0.0038, abs=1e-5)
    # a dataset without the return node: VLOAD alone, and said so
    assert tp.load_step({"time": t, "VLOAD": v}, _vars())["load_voltage"] == "VLOAD"


def test_the_phases_are_read_from_the_sense_outputs_and_the_pwm_edges():
    t = np.linspace(0, 100e-6, 100001)
    fsw = 400e3
    cs1 = 1e-3 * (19.0 + 4.0 * ((t * fsw) % 1.0 - 0.5))                     # 19 A mean, 4 A ripple
    cs2 = 1e-3 * (21.0 + 4.0 * (((t * fsw) + 0.5) % 1.0 - 0.5))              # 21 A, half a period later
    pwm1 = ((t * fsw) % 1.0 < 0.1).astype(float)
    pwm2 = (((t * fsw) + 0.5) % 1.0 < 0.1).astype(float)
    sw1 = 12.0 * pwm1 + 1.5 * pwm1                                           # 13.5 V peak on the node
    data = {"time": t, "CS1": cs1, "CS2": cs2, "PWM1": pwm1, "PWM2": pwm2, "SW1": sw1, "SW2": 12.0 * pwm2,
            "V_IN.i": np.full_like(t, -3.4)}
    s = tp.stage_numbers(data, _vars(), 20e-6, 100e-6)
    assert abs(s["phases"][1]["i_mean_a"] - 19.0) < 0.05 and abs(s["phases"][2]["i_mean_a"] - 21.0) < 0.05
    assert abs(s["phases"][1]["i_peak_a"] - 21.0) < 0.05 and abs(s["phases"][1]["i_ripple_pp_a"] - 4.0) < 0.05
    assert abs(s["balance_fraction"] - 0.05) < 0.003
    assert abs(s["interleave"]["lag_fraction"] - 0.5) < 0.01 and abs(s["interleave"]["fsw_hz"] - fsw) < 1e3
    assert s["phases"][1]["sw_max_v"] == pytest.approx(13.5)
    assert abs(s["p_in_w"] - 12 * 3.4) < 1e-6
    e = tp.efficiency({**data, "VLOAD": np.full_like(t, 1.0)}, _vars(), 20e-6, 100e-6, 38.0)
    assert abs(e["efficiency"] - 38.0 / (12 * 3.4)) < 1e-9
    # what the template's source resistance dissipates never reaches the board
    v2 = {**_vars(), "VAR_ASSUMED": {"R_source": "20 mOhm"}}
    e2 = tp.efficiency({**data, "VLOAD": np.full_like(t, 1.0)}, v2, 20e-6, 100e-6, 38.0)
    assert e2["p_source_loss_w"] == pytest.approx(0.02 * 3.4 ** 2) and e2["p_source_w"] == pytest.approx(12 * 3.4)
    assert e2["p_in_w"] == pytest.approx(12 * 3.4 - 0.02 * 3.4 ** 2) and e2["efficiency"] > e["efficiency"]
    # across the load: the return node's lift is not output power
    e3 = tp.efficiency({**data, "VLOAD": np.full_like(t, 1.0038), "LGND": np.full_like(t, 0.0038)}, _vars(), 20e-6, 100e-6, 38.0)
    assert e3["p_out_w"] == pytest.approx(38.0)


def test_the_loop_gain_is_the_ratio_across_the_injection_source():
    # a loop T = 10 / (1 + j f/20k) ... measured as -VLOAD/VSP at the injected frequency
    f = 60e3
    T = 10 / (1 + 1j * f / 20e3)
    t = np.linspace(0, 460e-6, 92001)
    vinj = 0.01
    vsp_c = vinj / (1 + T)                          # the sense side
    vload_c = -T * vsp_c                            # the output side
    vsp = 1.0 + (vsp_c * np.exp(1j * 2 * np.pi * f * t)).real + 0.001 * np.sin(2 * np.pi * 800e3 * t)
    vload = 1.0 + (vload_c * np.exp(1j * 2 * np.pi * f * t)).real + 0.001 * np.sin(2 * np.pi * 800e3 * t)
    p = tp.loop_point({"time": t, "VLOAD": vload, "VSP": vsp}, f, 230e-6)
    assert abs(p["gain_db"] - 20 * math.log10(abs(T))) < 0.1
    assert abs(p["phase_deg"] - math.degrees(math.atan2(T.imag, T.real))) < 1.0
    with pytest.raises(ValueError):
        tp.phasor(t, vload, 1e3, 459e-6)


def test_the_crossover_is_found_between_the_measured_points():
    pts = [{"f_hz": 20e3, "gain_db": 12.0, "phase_deg": -95.0}, {"f_hz": 40e3, "gain_db": 4.0, "phase_deg": -105.0},
           {"f_hz": 80e3, "gain_db": -4.0, "phase_deg": -120.0}, {"f_hz": 160e3, "gain_db": -14.0, "phase_deg": -150.0}]
    c = tp.crossover(pts)
    assert abs(c["fc_hz"] - math.sqrt(40e3 * 80e3)) < 1.0 and abs(c["phase_margin_deg"] - 67.5) < 1e-9
    assert c["bracket_hz"] == [40e3, 80e3]
    assert tp.crossover(pts[:2]) is None
    # bisection: the geometric midpoint of the bracket, until it is tight
    assert abs(tp.next_frequency(pts, 5e3, 300e3) - math.sqrt(40e3 * 80e3)) < 1.0
    tight = pts[:2] + [{"f_hz": 44e3, "gain_db": 0.5, "phase_deg": -107.0}, {"f_hz": 48e3, "gain_db": -0.5, "phase_deg": -108.0}] + pts[2:]
    assert tp.next_frequency(tight, 5e3, 300e3) is None
    assert tp.next_frequency([], 5e3, 300e3) == pytest.approx(math.sqrt(5e3 * 300e3))
    assert tp.next_frequency(pts[:2], 5e3, 300e3) == 80e3, "all above 0 dB: go up"
    assert tp.next_frequency(pts[2:], 5e3, 300e3) == 40e3, "all below 0 dB: go down"


def test_the_test_block_follows_the_scenario_and_only_values_change():
    filled = {"VAR_DESIGN": {"Vin": {"value": "12 V", "source": "x"}},
              "VAR_ASSUMED": {"R_on_HS": {"value": "2.57 mOhm", "source": "y"}},
              "VAR_TEST": {"I_low": {"value": "2", "source": ""}, "I_high": {"value": "38", "source": ""},
                           "V_inj": {"value": "0", "source": ""}}}
    req = tp.var_request(filled, {"V_inj": "10 mV", "F_inj": "45 kHz"})
    assert req["VAR_TEST"] == {"I_low": "2", "I_high": "38", "V_inj": "10 mV", "F_inj": "45 kHz"}
    assert req["VAR_DESIGN"] == {"Vin": "12 V"} and req["VAR_ASSUMED"] == {"R_on_HS": "2.57 mOhm"}


class _FillCtx:
    """The least a context needs for fill(): two banks, an IC with one datasheet value and
    one modelling choice, the specification's load step."""

    def __init__(self):
        self.op = {"vin_nom": Param(12.0, "V", "spec"), "vout": Param(1.0, "V", "spec"), "iout_max": Param(40.0, "A", "spec")}
        self.fsw = Param(400e3, "Hz", "design decision")
        self.L = Param(160e-9, "H", "schematic")
        self._caps = {"cout": ["C1", "C2", "C25"], "cin": ["C29", "C39", "CA1"]}
        self._c = {"C1": 22e-6, "C2": 22e-6, "C25": 220e-6, "C29": 22e-6, "C39": 330e-6, "CA1": 100e-9}
        self._esr = {"C1": 3.1e-3, "C2": 3.1e-3, "C25": 9e-3, "C29": 2.1e-3, "C39": 0.16, "CA1": 0.04}
        self._ic = {"rds_hs": Param(2.57e-3, "ohm", "TDA21472 p.10"),
                    "tau_ramp": Param(3.9789e-6, "s", "MODELLING CHOICE, no datasheet basis -- recorded so it is visible"),
                    "i_peak_limit": Param(36.0, "A", "TDA21472 p.10 figure 8")}

    def caps(self, role):
        return self._caps[role]

    def value(self, ref):
        return Param(self._c[ref], "F", "schematic")

    def cap_param(self, ref, key):
        return Param(self._esr[ref], "ohm", "model") if key == "esr" else None

    def pd(self, section, key, name=""):
        return Param(1.15e-3, "ohm", "XAL7030 p.1")

    def p(self, section, key, unit="", name=""):
        return self._ic.get(key) if section == "ic" else None

    def limit(self, cat, key, default, unit=""):
        return Param(default, unit, "spec R11")


def test_the_fill_keeps_the_authors_value_where_the_flow_only_assumed_one():
    current = {"VAR_DESIGN": {"Vin": "12 V"},
               "VAR_ASSUMED": {"Tau_ramp": "3.98 usec", "R_on_HS": "2.5 mOhm", "K_ramp": "2.237 mOhm"},
               "VAR_TEST": {"Slew": "2e6", "F_inj": "60 kHz"}}
    f = tp.fill(_FillCtx(), current)
    # a datasheet value replaces the author's assumption; a modelling choice of the flow's does not
    assert f["VAR_ASSUMED"]["R_on_HS"] == {"value": "2.57 mOhm", "source": "TDA21472 p.10"}
    assert f["VAR_ASSUMED"]["Tau_ramp"]["value"] == "3.98 usec"
    assert f["VAR_ASSUMED"]["Tau_ramp"]["source"].startswith("the template's own value")
    assert f["VAR_ASSUMED"]["K_ramp"]["source"].startswith("the template's own value")
    assert tp.declared_assumption("MODELLING CHOICE, no datasheet basis") and not tp.declared_assumption("TDA21472 p.10")
    # the banks as the template wants them, and the test block as the author spells it
    assert f["VAR_DESIGN"]["N_poly"]["value"] == "1" and f["VAR_DESIGN"]["C_poly"]["value"] == "220 uF"
    assert f["VAR_DESIGN"]["N_cer"]["value"] == "2" and f["VAR_DESIGN"]["ESR_cer"]["value"] == "3.1 mOhm"
    assert f["VAR_DESIGN"]["C_bulk"]["value"] == "330 uF" and f["VAR_DESIGN"]["C_in"]["value"] == "22 uF"
    assert f["VAR_DESIGN"]["C_hf"]["value"] == "100 nF" and f["VAR_DESIGN"]["I_limit"]["value"] == "36"
    assert f["VAR_TEST"]["I_low"]["value"] == "2" and f["VAR_TEST"]["I_high"]["value"] == "38"
    assert f["VAR_TEST"]["Slew"]["value"] == "2e6" and f["VAR_TEST"]["F_inj"]["value"] == "60 kHz"
