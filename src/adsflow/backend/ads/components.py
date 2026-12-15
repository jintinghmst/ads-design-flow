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
    "L": ("ads_rflib", "L", {"henry": "L", "ic_a": "InitCond"}, UNVERIFIED),        # L confirmed; InitCond not
    "C": ("ads_rflib", "C", {"farad": "C", "ic_v": "InitCond"}, UNVERIFIED),        # C confirmed; InitCond not
    "GROUND": ("ads_rflib", "GROUND", {}, CONFIRMED),
    "VDC": ("ads_sources", "V_DC", {"volt": "Vdc"}, UNVERIFIED),
    "VPulse": ("ads_sources", "VtPulse", {"low": "Vlow", "high": "Vhigh", "delay": "Delay", "rise": "Rise",
                                          "fall": "Fall", "width": "Width", "period": "Period"}, UNVERIFIED),
    "Diode": ("ads_nonlinear", "Diode", {"model": "Model"}, UNVERIFIED),
    "DiodeModel": ("ads_nonlinear", "Diode_Model", {"i_s": "Is", "n": "N", "r_s": "Rs"}, UNVERIFIED),
    # the gate-controlled switch as a 2-port symbolically defined device: port 1 = n1-n2 (current
    # through), port 2 = control voltage; I[1,0] is the port-1 current equation
    "Switch": ("ads_datacmps", "SDD2P", {"equation": "I[1,0]"}, UNVERIFIED),
    "Tran": ("ads_simulation", "Tran", {"stop": "StopTime", "step": "MaxTimeStep"}, UNVERIFIED),
}

# value units ADS accepts in parameter strings (confirmed: "3.0 kOhm", "1.0 uF", "2 nH", "10 pF")
UNITS = {"ohm": "Ohm", "henry": "H", "farad": "F", "volt": "V", "ic_a": "A", "ic_v": "V",
         "low": "V", "high": "V", "delay": "s", "rise": "s", "fall": "s", "width": "s", "period": "s",
         "stop": "s", "step": "s", "i_s": "A", "r_s": "Ohm"}


def unverified() -> list[str]:
    return [k for k, (_, _, _, ok) in COMPONENTS.items() if not ok]
