"""How each simulator-neutral element (``core.circuit``) is placed as an ADS component.

CONFIRMED rows come from Keysight's ADS Python API examples (ADS 2025 Update 2 docs, build
620: ex_create_schematic, ex_create_sim_and_plot, ex_lpf). UNVERIFIED rows are the usual ADS
component names and parameters, not yet checked against an installation: the worker checks
every parameter name against the placed component and fails with the names it does have, and
``adsflow-doctor`` prints them, so a wrong row is corrected on the ADS machine, not guessed.
Every row's status is mirrored in docs/ads-verification.md.

Each entry: (library, cell, {neutral field: ADS parameter}, verified)
"""
from __future__ import annotations

CONFIRMED, UNVERIFIED = True, False

COMPONENTS = {
    "R": ("ads_rflib", "R", {"ohm": "R"}, CONFIRMED),
    "L": ("ads_rflib", "L", {"henry": "L", "ic_a": "InitCond"}, CONFIRMED),
    "C": ("ads_rflib", "C", {"farad": "C", "ic_v": "InitCond"}, CONFIRMED),
    "GROUND": ("ads_rflib", "GROUND", {}, CONFIRMED),
    "VDC": ("ads_sources", "V_DC", {"volt": "Vdc"}, CONFIRMED),
    "VPulse": ("ads_sources", "VtPulse", {"low": "Vlow", "high": "Vhigh", "delay": "Delay", "rise": "Rise",
                                          "fall": "Fall", "width": "Width", "period": "Period"}, CONFIRMED),
    "Diode": ("ads_rflib", "Diode", {"model": "Model"}, CONFIRMED),
    "DiodeModel": ("ads_rflib", "Diode_Model", {"i_s": "Is", "n": "N", "r_s": "Rs"}, CONFIRMED),
    # the gate-controlled switch as a 2-port symbolically defined device: port 1 = n1-n2 (the
    # current through the switch), port 2 = the control voltage. ADS holds the port equations in
    # one repeated parameter "SDD" whose value is a list of [port, weight, equation] triples
    # (the GUI shows them as I[1,0], I[2,0]); there is no parameter called "I[1,0]".
    "Switch": ("ads_datacmps", "SDD2P", {"equation": "SDD"}, CONFIRMED),
    # Two pins, in then out -- not (+in, -in, out). Vlow/Vhigh are INPUT thresholds, and the
    # output is 0 or 1 regardless of what they are set to.
    "Comparator": ("ads_behavioral", "Comparator", {"lo": "Vlow", "hi": "Vhigh"}, CONFIRMED),
    "Integrator": ("ads_behavioral", "IntegratorSML",
                   {"gain_ac": "GainAC", "gain_dc": "GainDC", "r_ref": "Rref"}, CONFIRMED),
    "Delay": ("ads_behavioral", "TimeDelay", {"delay": "Delay", "z_ref": "ZRef"}, CONFIRMED),
    # one parameter carrying the whole waveform, the way VtPulse carries V_Tran
    "IPWL": ("ads_sources", "ItPWL", {"expr": "I_Tran"}, CONFIRMED),
    "Limiter": ("ads_behavioral", "LimiterSML",
                {"gain": "Gain", "v_max": "Vmax", "v_min": "Vmin", "r_out": "Rout"}, CONFIRMED),
    # Tran's enum parameters are INT-valued forms, and the string setter takes neither the form
    # name ("IntegGear") nor a plain label ("Gear") -- only the integer, or for the booleans the
    # word "yes". Confirmed on ADS 2026 by reading ModelParam.definition.formset: IntegForm holds
    # [IntegTrapezoidal, IntegGear], in that order, so 0 is trapezoidal and 1 is Gear.
    "Tran": ("ads_simulation", "Tran",
             {"stop": "StopTime", "step": "MaxTimeStep", "min_step": "MinTimeStep",
              "use_ic": "UseInitCond", "method": "IntegMethod", "max_order": "MaxGearOrder"},
             CONFIRMED),
}

# value units ADS accepts in parameter strings (confirmed: "3.0 kOhm", "1.0 uF", "2 nH", "10 pF")
UNITS = {"ohm": "Ohm", "henry": "H", "farad": "F", "volt": "V", "ic_a": "A", "ic_v": "V",
         "low": "V", "high": "V", "delay": "s", "rise": "s", "fall": "s", "width": "s", "period": "s",
         "stop": "s", "step": "s", "i_s": "A", "r_s": "Ohm",
         # comparator thresholds are volts; the integrator's and delay's reference
         # impedances are ohms; the integrator's gains are dimensionless
         "lo": "V", "hi": "V", "r_ref": "Ohm", "z_ref": "Ohm",
         "v_min": "V", "v_max": "V", "r_out": "Ohm"}


def unverified() -> list[str]:
    return [k for k, (_, _, _, ok) in COMPONENTS.items() if not ok]
