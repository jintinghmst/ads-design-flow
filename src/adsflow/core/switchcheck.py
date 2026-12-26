"""The power-stage switch model on its own, measured against the part's datasheet.

The switch model is the foundation every switching result rests on, and until now it was
only ever exercised inside the whole converter, where an error in it is indistinguishable
from an error anywhere else. This module runs ONE phase, into a current sink, at the
datasheet's own operating conditions, and compares what comes back with the curve the
manufacturer publishes.

What the model is: an ideal switch per side, with the parasitics that decide the loss and
the switch-node shape -- on-resistance both sides, a body diode on BOTH sides, switch-node
capacitance, a finite gate edge, dead time, and the inductance of the loop from the input
capacitors to the VIN pin. Nothing here claims it is a transistor model; the test is whether
it reproduces the measured loss and a physically sensible switch node, which is all the
converter results need from it.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from . import buck as bk
from . import circuit as ck


@dataclass
class StageConditions:
    """One operating point, usually taken from the datasheet's own test conditions."""
    vin: float
    vout: float
    iout: float               # per phase
    fsw: float
    l_h: float
    label: str = ""


@dataclass
class StageModel:
    """The parasitics under test. Defaults are deliberately absent, not guessed."""
    rds_hs: float
    rds_ls: float
    c_sw: float
    edge_s: float
    dead_time_s: float
    l_hot_h: float = 0.0
    r_hot_ohm: float = 1e-3
    vf_body: float = 0.0          # 0 keeps the model's own diode equation
    c_vin_pin_f: float = 100e-12  # the IC's own VIN-pin capacitance, which l_hot_h rings against
    # The bench's own output bank. Big enough to hold the node stiff, small enough that its
    # time constant into the load is a few cycles: at 1 mF into 90 milliohms it is fifty-four,
    # so a run that looked generous at forty-eight cycles was still settling throughout, and
    # the power crossing the terminals included the bank discharging.
    cout_f: float = 100e-6
    cin_f: float = 220e-6
    cin_esr: float = 2e-3
    source_r_ohm: float = 0.02
    source_l_h: float = 500e-9


def ring_hz(m: StageModel) -> float:
    """The fastest thing the stage rings at, which is what the time step has to resolve.

    There are two tanks and they are decades apart. The switch node rings the commutation
    inductance against the MOSFET output capacitance -- nanohenries against a nanofarad,
    a couple of hundred megahertz. The IC's VIN pin rings the same inductance against its
    own pin capacitance -- nanohenries against a hundred picofarads, around half a gigahertz.
    Sizing the step from the slower of the two leaves the faster one sampled a handful of
    times per period, and an under-resolved high-Q tank does not merely ring inaccurately,
    it gains energy: this bench put 263 V on a 12 V pin that way, where the loop's own
    stored energy only ever justified about three volts of overshoot.
    """
    tanks = [m.c_sw]
    if m.l_hot_h > 0:
        tanks.append(m.c_vin_pin_f)
    return max(1 / (2 * math.pi * math.sqrt(max(m.l_hot_h, 1e-12) * c)) for c in tanks)


def _bench(m: StageModel, c: StageConditions, cycles: int = 64,
           points_per_ring: int = 40) -> bk.BuckTestbench:
    """One phase of the standard testbench at ``c``: same code path the converter uses, so
    a fault found here is a fault there.

    ``cycles`` is small because the capacitor and inductor initial conditions start the bench
    at its operating point rather than from a dead board; ``steady_state`` checks that claim
    instead of trusting it. The short run is what makes a step fine enough to resolve the
    commutation ring affordable."""
    return bk.BuckTestbench(
        vin=c.vin, vout_target=c.vout, iout=c.iout, fsw=c.fsw,
        l_h=c.l_h, l_dcr_ohm=1e-4,
        # Named, not positional: CapBank's second field is the COUNT, and giving it the ESR
        # built a 440 nF input bank behind 500 ohms, which starved the stage without failing.
        cout=[bk.CapBank(c_each_f=m.cout_f, count=1, esr_each_ohm=1e-3, esl_each_h=0.0)],
        # esl_each_h=0 deliberately: the capacitor's own ESL is part of the commutation loop,
        # and l_hot_h is that loop. Modelled in both places it is counted twice, and the bank's
        # internal nodes then reach ground only through an inductor, which is what sent this
        # bench's input node to tens of megavolts.
        cin=[bk.CapBank(c_each_f=m.cin_f, count=1, esr_each_ohm=m.cin_esr, esl_each_h=0.0)],
        rds_hs_ohm=m.rds_hs, rds_ls_ohm=m.rds_ls, phases=1,
        source_r_ohm=m.source_r_ohm, source_l_h=m.source_l_h,
        dead_time_s=m.dead_time_s, c_sw_f=m.c_sw, edge_s=m.edge_s,
        l_hot_h=m.l_hot_h, r_hot_ohm=m.r_hot_ohm, c_vin_pin_f=m.c_vin_pin_f,
        tmax_s=1 / (ring_hz(m) * points_per_ring),
        cycles=cycles, measure_cycles=max(4, cycles // 4))


def stage_loss(m: StageModel, c: StageConditions, simulate, cycles: int = 64,
               points_per_ring: int = 40, iterations: int = 4) -> dict:
    """Power dissipated in the stage at one point, measured at the stage's own terminals.

    Two things have to be right for this number to mean what the datasheet means.

    The first is where the boundary is drawn. Taking the whole bench -- what the supply
    delivers less what the load receives -- charges the stage with the source resistance,
    the input capacitor's ESR and the bench inductor's copper, which together are the same
    order as the figure being checked. What the datasheet reports is the loss inside the
    package, so what is measured here is the power crossing the VIN pin less the power
    leaving the switch node, and everything outside those two terminals is somebody else's.

    The second is that the stage is actually at the operating point named. The datasheet's
    curve is taken on a regulated output, so the duty is corrected until the average output
    equals ``c.vout``; an open-loop duty of Vout/Vin sits lower than that once the stage has
    losses, at a different current, on a different part of the curve.
    """
    tb = _bench(m, c, cycles=cycles, points_per_ring=points_per_ring)
    d = bk.duty(c.vin, c.vout)
    for _ in range(iterations):
        # its own cell: the switch model is tested apart from the converter, as it should be
        res = simulate(tb.circuit(d, bk.SOLVER_LADDER[0]), bench='switchcheck')
        meas = _measure(tb, m, res)
        if not math.isfinite(meas["vout_avg"]) or meas["vout_avg"] <= 1e-6:
            raise ValueError(f"the stage produced {meas['vout_avg']:.4g} V at duty {d:.4g}")
        d = min(max(d * c.vout / meas["vout_avg"], 1e-3), 0.95)
    return {"label": c.label or f"{c.iout:g} A", "iout": c.iout, "duty": d} | meas


def _measure(tb: bk.BuckTestbench, m: StageModel, res) -> dict:
    """Stage terminals, over the settled part of the run."""
    t = np.asarray(res["time"])
    w = t >= t[-1] - tb.measure_cycles / tb.fsw
    tw = t[w]
    avg = lambda x: float(np.trapezoid(x, tw) / (tw[-1] - tw[0]))
    g = lambda n: np.asarray(res[n])[w]

    vic, sw, vout = g("vic"), g("sw"), g("vout")
    il = (g("lx") - vout) / tb.l_dcr_ohm                  # through the inductor's own DCR
    # current into the VIN pin, through the hot-loop resistance that feeds it. The pin
    # capacitance hangs off this node, but a capacitor carries no power over a whole cycle,
    # so the cycle average of V(pin) x I(pin) is the power entering the stage either way.
    upstream = g("vh") if tb.l_hot_h > 0 else g("vin")
    i_in = (upstream - vic) / max(tb.r_hot_ohm, 1e-6)
    p_in, p_out = avg(vic * i_in), avg(sw * il)

    cyc = np.floor((tw - tw[0]) * tb.fsw).astype(int)
    def per_cycle(x):
        parts = [x[cyc == j] for j in range(int(cyc.max()) + 1)]
        parts = [q for q in parts if q.size > 4]
        if not parts:
            return float("nan"), float("nan")
        means = np.array([q.mean() for q in parts])
        return (float(np.median([q.max() - q.min() for q in parts])),
                float(abs(means[-1] - means[0]) / (abs(means.mean()) or 1.0)))
    il_pp, il_drift = per_cycle(il)
    _, vout_drift = per_cycle(vout)

    return {"p_stage_w": p_in - p_out, "p_pin_w": p_in, "p_sw_w": p_out,
            "vout_avg": avg(vout), "il_avg": avg(il), "il_pp": il_pp,
            "il_rms": float(np.sqrt(avg(il ** 2))),
            "vsw_max": float(sw.max()), "vsw_min": float(sw.min()),
            "vin_pin_max": float(vic.max()), "vin_pin_min": float(vic.min()),
            "il_drift": il_drift, "vout_drift": vout_drift,
            "settled": bool(il_drift < 0.02 and vout_drift < 0.02)}


def against_datasheet(m: StageModel, points: list, simulate, tol: float = 0.10,
                      **run) -> dict:
    """Compare modelled stage loss with the manufacturer's published curve.

    ``points``: [(StageConditions, watts_from_the_datasheet), ...].

    The model carries no gate drive. Its switches are ideal conductances commanded by ideal
    sources, so nothing in it burns the charge that moves a real gate, while Infineon's
    Figure 7 is headed "Power Stage Loss" at VCC = VDRV = 5 V and therefore contains it.
    That difference is a constant -- it depends on the switching frequency and the drive
    rail, not on the load -- so it is reported as one: ``drive_w`` is the offset that best
    fits the curve, and ``agrees`` is about what is left after it.

    Fitting one constant to the same curve being checked proves nothing about that constant,
    and this does not pretend otherwise: ``drive_w`` is an extraction, not a prediction, and
    it is named in the result so it travels with the number. What the comparison does test,
    and what the converter's results actually rest on, is the shape -- whether the modelled
    loss rises with current the way the measured loss does, across the whole range.

    And the fit WILL quietly absorb a wrong input, which is worth knowing before trusting
    it. This model was first validated with a 10 ns gate edge that no document supported;
    the datasheet gives 3.94 ns. Re-running at the sourced figure moved the simulated loss
    down by about 0.15 W at full load and the fitted drive constant up by 0.08 W to meet
    it, leaving the agreement intact -- 8.8% worst against 6.4%, and the constant no less
    constant than before (0.19 W of spread against 0.21 W). The shape survived an input
    error of two and a half times because a free constant was there to take it up. Treat
    agreement here as evidence about the current dependence only, never about the inputs.
    """
    rows = [stage_loss(m, c, simulate, **run) | {"datasheet_w": w} for c, w in points]
    gap = [r["datasheet_w"] - r["p_stage_w"] for r in rows]
    drive = sum(gap) / len(gap) if gap else 0.0
    for r in rows:
        r["p_total_w"] = r["p_stage_w"] + drive
        r["error"] = (abs(r["p_total_w"] - r["datasheet_w"]) / r["datasheet_w"]
                      if r["datasheet_w"] else float("nan"))
        r["agrees"] = bool(r["error"] == r["error"] and r["error"] <= tol)
    unsettled = [r["label"] for r in rows if not r["settled"]]
    return {"points": rows, "drive_w": drive, "tolerance": tol,
            "worst_error": max((r["error"] for r in rows), default=float("nan")),
            "drive_spread_w": (max(gap) - min(gap)) if gap else 0.0,
            "unsettled": unsettled,
            "agrees": bool(rows) and all(r["agrees"] for r in rows) and not unsettled,
            "method": "one phase at the datasheet's stated conditions, duty corrected until "
                      "the output averages the stated voltage; loss = power crossing the VIN "
                      "pin less power leaving the switch node, so nothing outside the stage "
                      "is counted; measured over whole cycles after the run has settled",
            "not_covered": [
                "gate drive and quiescent power: absent from the model, carried here as the "
                "fitted constant drive_w, which is taken FROM this curve and so is not "
                "independent evidence about it",
                "transistor-level behaviour: no channel charge, Miller plateau or reverse "
                "recovery; the gate edge is a linear conductance ramp",
                "temperature: RDS(on) is used at the value supplied, with no self-heating, "
                "while the datasheet curve is at 25 degC",
                "the reference is read off a printed curve, so it carries the reading error "
                "of a graph, not of a table",
            ]}


def switch_node_is_sane(row: dict, vin: float, abs_max: float, abs_min: float) -> dict:
    """A physical sanity test on the switch node, separate from any requirement.

    A switch node that never exceeds the rail, or that swings far beyond the part's absolute
    maximum, both mean the model is wrong rather than the design being good or bad.
    """
    vmax = row["vsw_max"]
    checks = {
        "rises_above_the_rail": bool(vmax > vin * 0.95),
        "within_absolute_maximum": bool(vmax <= abs_max),
        "overshoot_v": float(vmax - vin),
    }
    checks["sane"] = checks["rises_above_the_rail"] and checks["within_absolute_maximum"]
    return checks
