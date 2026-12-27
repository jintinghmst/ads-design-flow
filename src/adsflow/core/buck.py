"""Synchronous buck converter checks.

Two levels of evidence:

1. Closed-form design equations (duty cycle, inductor ripple, output ripple,
   input RMS current, set-point from the feedback divider).
2. A switched, open-loop transient (gate-controlled switches with the datasheet
   on-resistances, inductor DCR, capacitor ESR/ESL, input source impedance) run to
   steady state at the operating point by the backend's simulator (ADS Transient). It
   independently confirms ripple and component currents, including the effect of losses.

The testbench is a simulator-neutral ``circuit.Circuit``; ``simulate`` is the backend's
transient run, returning node voltages by node name plus ``time``.

Neither level models the controller's loop. Load-step response and stability
need the vendor's controller model; without it those checks are INCOMPLETE.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace

import numpy as np

from . import circuit as ck

# Integration settings tried in order: a high-Q hot loop or a light-load corner can defeat a
# simulator's step control at one setting, and the same circuit integrated another way is an
# equally valid solution. (method, max_order, reltol)
SOLVER_LADDER = (("gear", None, 1e-4), ("gear", 2, 1e-4), ("trap", None, 1e-4),
                 ("gear", None, 1e-3), ("trap", None, 1e-3))


# ── Closed-form ────────────────────────────────────────────────────────────

def duty(vin: float, vout: float) -> float:
    return vout / vin


def inductor_ripple_pp(vin: float, vout: float, l_h: float, fsw: float) -> float:
    """Peak-to-peak inductor ripple in CCM: (Vin - Vout) * D / (L * fsw)."""
    return (vin - vout) * duty(vin, vout) / (l_h * fsw)


def inductor_ripple_pp_loaded(vin: float, vout: float, l_h: float, fsw: float, i_leg: float,
                              r_hs: float = 0.0, r_ls: float = 0.0, r_dcr: float = 0.0) -> float:
    """Peak-to-peak inductor ripple with the conduction drops that set the real duty.

    ``inductor_ripple_pp`` assumes an ideal switch: D = Vout/Vin. The drops across the
    high side, the low side and the winding make the converter hold a larger duty to
    balance volt-seconds, which stretches the on-time and widens the triangle. At a few
    hundred mV of output and tens of amps per leg those drops are a tenth of the
    off-state volt-seconds, so the ideal form understates the ripple by about as much --
    enough that comparing a switched transient against it looks like a modelling error
    when nothing is wrong. ``i_leg`` is ONE leg's average current.

    Volt-second balance with D(Vin - Vout - I(R_hs + R_dcr)) = (1 - D)(Vout + I(R_ls + R_dcr))
    gives the duty below, the same form the loss budget already uses.
    """
    v_off = vout + i_leg * (r_ls + r_dcr)              # across L while the low side conducts
    v_on = vin - vout - i_leg * (r_hs + r_dcr)         # across L while the high side conducts
    denom = vin + i_leg * (r_ls - r_hs)
    if denom <= 0 or v_on <= 0:                        # no CCM solution; fall back to ideal
        return inductor_ripple_pp(vin, vout, l_h, fsw)
    d = min(max(v_off / denom, 0.0), 1.0)
    return v_on * d / (l_h * fsw)


def output_ripple_pp(i_ripple_pp: float, fsw: float, c_f: float, esr_ohm: float) -> dict:
    """Output ripple: capacitive term dI/(8 fsw C) and ESR term dI*ESR.

    The two are ~90° apart, so the true peak-to-peak lies between their root-
    sum-square and their sum; the sum is returned as the conservative bound.
    """
    v_c = i_ripple_pp / (8 * fsw * c_f)
    v_esr = i_ripple_pp * esr_ohm
    return {"capacitive": v_c, "esr": v_esr, "bound": v_c + v_esr,
            "rss": math.hypot(v_c, v_esr)}


def input_rms_current(iout: float, d: float, i_ripple_pp: float = 0.0) -> float:
    """Input-capacitor RMS current, including the inductor ripple term."""
    return math.sqrt(iout**2 * d * (1 - d) + d * i_ripple_pp**2 / 12)


def divider_vout(vref: float, r_top: float, r_bot: float) -> float:
    return vref * (1 + r_top / r_bot)


def divider_vout_range(vref_min, vref_max, r_top, r_bot, tol_top_pct, tol_bot_pct):
    lo = divider_vout(vref_min, r_top * (1 - tol_top_pct / 100), r_bot * (1 + tol_bot_pct / 100))
    hi = divider_vout(vref_max, r_top * (1 + tol_top_pct / 100), r_bot * (1 - tol_bot_pct / 100))
    return lo, hi


def interp_loglog(x, xs, ys):
    """Log-log interpolation in a monotonic table (e.g. RT -> fsw)."""
    order = np.argsort(xs)
    return float(np.exp(np.interp(np.log(x), np.log(np.asarray(xs)[order]),
                                  np.log(np.asarray(ys)[order]))))


# ── Switched testbench ──────────────────────────────────────────────────────

@dataclass
class CapBank:
    """``count`` identical parallel capacitors."""
    c_each_f: float
    count: int
    esr_each_ohm: float
    esl_each_h: float = 0.5e-9
    l_mount_h: float = 0.0        # pads, vias and plane connection of one capacitor (layout)

    @property
    def c_total(self) -> float:
        return self.c_each_f * self.count


@dataclass
class BuckTestbench:
    vin: float
    vout_target: float
    iout: float
    fsw: float
    l_h: float
    l_dcr_ohm: float
    cout: list[CapBank]
    cin: list[CapBank]
    rds_hs_ohm: float
    rds_ls_ohm: float
    # Interleaved phases sharing one input bank, one output bank and one duty. ``iout`` is the
    # TOTAL load; each leg carries iout/phases. One phase keeps the original node names, so a
    # single-phase bench is bit-for-bit what it was.
    phases: int = 1
    source_r_ohm: float = 0.05
    source_l_h: float = 100e-9
    dead_time_s: float = 10e-9
    # Switch-node capacitance (MOSFET Coss). Physically present, and needed for
    # the ideal-switch model to converge through each edge.
    c_sw_f: float = 300e-12
    cycles: int = 400
    measure_cycles: int = 20
    edge_s: float = 5e-9          # gate edge time; sets the switching speed
    tmax_s: float | None = None   # max timestep (set for edge-resolved runs)
    # Layout parasitics, normally from layout_parasitics(); 0 = not modelled.
    l_hot_h: float = 0.0          # input hot loop: Cin -> high side -> low side -> Cin
    r_hot_ohm: float = 0.0        # copper resistance of that loop
    c_vin_pin_f: float = 100e-12  # capacitance at the IC VIN pin (used with l_hot_h)
    r_sw_path_ohm: float = 0.0    # SW pin -> inductor copper
    r_out_path_ohm: float = 0.0   # output capacitors -> load point copper
    l_sw_path_h: float = 0.0      # SW pin -> inductor, series inductance
    l_out_path_h: float = 0.0     # output capacitors -> load point, series inductance
    r_gnd_path_ohm: float = 0.0   # load ground -> IC ground copper
    l_gnd_path_h: float = 0.0
    # Bootstrap (0 = not modelled): C_boot from VBST to SW, charged from the
    # internal drive supply v_drv through the bootstrap diode.
    c_boot_f: float = 0.0
    v_drv: float = 5.0
    # Hot-loop resistance at the ringing frequency (skin effect, capacitor ESR
    # there); used by run_edge in place of r_hot_ohm when given.
    r_hot_ac_ohm: float | None = None
    notes: list[str] = field(default_factory=list)

    def _banks(self, name: str, node: str, banks: list[CapBank], v0: float) -> list:
        els = []
        for i, b in enumerate(banks):
            # n identical caps in parallel = one cap of n*C with ESR/n and ESL/n.
            c, esr, esl = b.c_total, b.esr_each_ohm / b.count, (b.esl_each_h + b.l_mount_h) / b.count
            low = name.lower()
            # Order within the branch: C, then ESL, then ESR to ground. In series these are the
            # same capacitor whichever way round they go, but with the ESL last the bank's
            # internal nodes reach ground only through an inductor, whose companion conductance
            # is dt/L, while the capacitor above them contributes C/dt. The two move apart as
            # the step control refines dt at a switching edge, and past a few million to one the
            # solve stops meaning anything: the bank and the whole input node with it ran away
            # to tens of megavolts, at one fixed phase of every cycle. With the ESR last the
            # bank is tied to ground by a resistor at every step, whatever dt does.
            els += [ck.C(f"C{name}{i}", node, f"{low}{i}a", c, ic_v=v0),
                    ck.L(f"L{name}{i}", f"{low}{i}a", f"{low}{i}b", esl),
                    ck.R(f"R{name}{i}", f"{low}{i}b", "0", esr)]
        return els

    @property
    def n_phases(self) -> int:
        return max(1, int(self.phases))

    def suffix(self, k: int) -> str:
        """Phase k's node suffix; empty for a single phase so old names survive."""
        return "" if self.n_phases == 1 else str(k + 1)

    def circuit(self, d: float, solver=SOLVER_LADDER[0]) -> ck.Circuit:
        """The open-loop switched buck at duty ``d``. Nodes the run reads: src, s1, vin, vic,
        sw, lx, vout, vload, lgnd, in<i>a/b (input capacitors) and vbst (bootstrap)."""
        t = 1 / self.fsw
        e = self.edge_s
        # Dead time separates CONDUCTION, not gate-edge starts. A switch whose gate is ramping
        # is still carrying current, so timing the low side from the end of the high side's
        # flat top let the two overlap for the whole of the high side's fall: both devices
        # part-on across the full rail, 929 A of shoot-through at the peak, every cycle, in a
        # model that was otherwise producing a clean switch node and the right ripple. It cost
        # about 20 W, which is why this stage appeared to lose five times what its datasheet
        # claims. The flat tops below are chosen so that the high side CONDUCTS over
        # [0, d*t + e] -- midpoint to midpoint that is a duty of exactly d -- the low side
        # conducts from dead_time after that, and a further dead_time closes the period.
        on = d * t - e                                  # high-side flat top
        off = (1 - d) * t - 3 * e - 2 * self.dead_time_s   # low-side flat top
        if on <= 0 or off <= 0:
            # A duty this far out cannot be switched at this frequency: the gate pulses would
            # have no width, or a negative one. Simulators report that as a parser error on the
            # pulse expression, which says nothing about where the duty came from, so it is
            # caught here with the numbers that produced it.
            raise ValueError(
                f"duty {d:.4g} cannot be switched at {self.fsw / 1e3:.0f} kHz with "
                f"{self.dead_time_s * 1e9:.0f} ns dead time and {e * 1e9:.0f} ns edges: "
                f"high-side flat top {on * 1e9:.1f} ns, low-side flat top {off * 1e9:.1f} ns; "
                f"both must be positive (duty must lie between {e / t:.4g} and "
                f"{1 - (3 * e + 2 * self.dead_time_s) / t:.4g})")
        tstop = self.cycles * t
        rload = self.vout_target / self.iout
        cir = ck.Circuit("switched open-loop synchronous buck (generated by adsflow.core.buck)")
        cir.add(ck.VDC("VIN", "src", "0", self.vin),
                ck.R("RSRC", "src", "s1", self.source_r_ohm),
                ck.L("LSRC", "s1", "vin", self.source_l_h))
        cir.add(*self._banks("IN", "vin", self.cin, self.vin))      # Cin starts charged to Vin
        # Hot loop: copper between the input capacitors and the IC's VIN pin, lumped into the VIN leg.
        if self.l_hot_h > 0:
            cir.add(ck.L("LHOT", "vin", "vh", max(self.l_hot_h, 1e-15)),
                    ck.R("RHOT", "vh", "vic", max(self.r_hot_ohm, 1e-6)),
                    ck.C("CVIC", "vic", "0", self.c_vin_pin_f))
        else:
            cir.add(ck.R("RHOT", "vin", "vic", max(self.r_hot_ohm, 1e-6)))
        n = self.n_phases
        if self.c_boot_f > 0:
            cir.add(ck.VDC("VDRV", "vdrv", "0", self.v_drv))
            cir.models.append(ck.DiodeModel("DBST", 1e-9, 1.2, 1.0))
        for k in range(n):
            # One leg per phase, fired T/n apart. That interleaving is what cancels output
            # ripple and input RMS current, and it is the whole reason a converter is built
            # this way: a single-phase model cannot show it at all.
            q = self.suffix(k)
            sw, swp, swl, lx, gh, gl = f"sw{q}", f"swp{q}", f"swl{q}", f"lx{q}", f"gh{q}", f"gl{q}"
            shift = (k * t / n) % t
            cir.add(
                # gate drives: HS on for `on`, LS on for `off`, dead time between
                ck.VPulse(f"VGH{q}", gh, "0", 0, 5, shift, e, e, on, t),
                # the low side waits for the high side to stop conducting, then the dead time
                ck.VPulse(f"VGL{q}", gl, "0", 0, 5,
                          (shift + on + 2 * e + self.dead_time_s) % t, e, e, off, t),
                # switches as gate-controlled conductances, ramping over the gate edge
                ck.Switch(f"SHS{q}", "vic", sw, gh, self.rds_hs_ohm),
                ck.Switch(f"SLS{q}", sw, "0", gl, self.rds_ls_ohm),
                # Body diodes on BOTH switches. With positive inductor current the dead time
                # is carried by the low side's, and the switch node sits a diode below ground.
                # With the current REVERSED -- light load, or the recovery from a load dump --
                # it is carried by the high side's and the node flies up to Vin instead. Model
                # only the low side and that excursion disappears, taking with it the dead-time
                # loss, the reverse-recovery path and the real shape of the switch node.
                ck.Diode(f"DLS{q}", "0", sw, "DBODY"),
                ck.Diode(f"DHS{q}", sw, "vic", "DBODY"),
                ck.C(f"CSW{q}", sw, "0", self.c_sw_f),
                ck.R(f"RSWP{q}", sw, swp, max(self.r_sw_path_ohm, 1e-6)),
                ck.L(f"LSWP{q}", swp, swl, self.l_sw_path_h) if self.l_sw_path_h > 0
                else ck.VDC(f"VSWP{q}", swp, swl, 0.0),
                ck.L(f"L{k + 1}", swl, lx, self.l_h, ic_a=self.iout / n),
                ck.R(f"RDCR{q}", lx, "vout", self.l_dcr_ohm))
            if self.c_boot_f > 0:
                cir.add(ck.Diode(f"DBOOT{q}", "vdrv", f"vbst{q}", "DBST"),
                        ck.C(f"CBOOT{q}", f"vbst{q}", sw, self.c_boot_f, ic_v=self.v_drv - 0.4),
                        ck.R(f"RBLEED{q}", f"vbst{q}", sw, 1e6))
        cir.models.append(ck.DiodeModel("DBODY", 1e-12, 1.05, 0.01))
        cir.add(*self._banks("OUT", "vout", self.cout, self.vout_target))
        cir.add(ck.R("ROUTP", "vout", "vop", max(self.r_out_path_ohm, 1e-6)),
                ck.L("LOUTP", "vop", "vload", self.l_out_path_h) if self.l_out_path_h > 0
                else ck.VDC("VOUTP", "vop", "vload", 0.0),
                # the load's ground returns to the IC ground through the board's copper
                ck.R("RLOAD", "vload", "lgnd", rload),
                ck.R("RGNDP", "lgnd", "lgp", max(self.r_gnd_path_ohm, 1e-6)),
                ck.L("LGNDP", "lgp", "0", self.l_gnd_path_h) if self.l_gnd_path_h > 0
                else ck.VDC("VGNDP", "lgp", "0", 0.0))
        method, order, reltol = solver
        # A circuit has timescales, and the solver has to be told about the shortest one it
        # must resolve. The gate edge is it: cross one in a single step and the switch goes
        # from fully off to fully on discontinuously, which is not a hard problem for the
        # solver, it is an impossible one. That is exactly what happened when the edge was
        # corrected from an unsourced 10 ns to the datasheet's 3.94 ns against a 6.25 ns
        # step -- every switched check in the suite failed at once. Nothing had enforced
        # the relationship before; the wrong input had merely kept it satisfied by accident.
        tmax = min(self.tmax_s or t / 400, self.edge_s / 3)
        cir.tran = ck.Tran(t / 400, tstop, tmax, True, method, order, reltol)
        cir.check()
        return cir

    def _phase_lags(self, res, w, tw, vin_avg: float) -> list[float]:
        """Each leg's switch-node rising edge as a fraction of a switching period after
        leg 1's. [] when fewer than two edges resolve, or when a leg never rises."""
        if self.n_phases < 2:
            return []
        # Schmitt rather than a single mid-level: the switch node rings after each edge, and
        # a bare "crossed the midpoint" test counts the ringing as extra rises. With real
        # capacitor ESR raising the ring's Q, that put leg 2 at 359.8 deg of a 180 deg
        # interleave -- a measurement artefact reported as a design failure. Arm below 25 %
        # of Vin, fire above 75 %, so only a genuine turn-on counts.
        lo_th, hi_th = 0.25 * vin_avg, 0.75 * vin_avg

        # ...and the rise has to STAY high. At light load the inductor current goes
        # negative, so during dead time it charges the switch node all the way up to Vin:
        # a real excursion, not ringing, and a second "rise" every cycle. The high-side
        # turn-on holds the node up for the on-time (D*T, 8 % of a period here) where a
        # dead-time fly-up lasts the dead time (~1.4 %), so requiring the node to stay
        # above the threshold for 3 % of a period keeps one and drops the other.
        dwell = 0.03 / self.fsw

        def rises(k):
            v = res[f"sw{self.suffix(k)}"][w]
            out, armed = [], True
            for i in range(1, len(v)):
                if armed and v[i] > hi_th:
                    held = tw[(tw >= tw[i]) & (tw <= tw[i] + dwell)]
                    idx = np.searchsorted(tw, held)
                    if len(idx) and np.all(v[idx] > lo_th):
                        out.append(tw[i])
                        armed = False
                elif not armed and v[i] < lo_th:
                    armed = True
            return np.array(out)

        ref = rises(0)
        if len(ref) < 2:
            return []
        period = float(np.mean(np.diff(ref)))
        out = []
        for k in range(self.n_phases):
            edges = [x for x in rises(k) if x > ref[0]]
            if not edges:
                return []
            # against the last leg-1 edge at or before each of this leg's
            d = [(x - ref[np.searchsorted(ref, x, side="right") - 1]) / period for x in edges]
            out.append(float(np.mean(d) % 1.0))
        return out

    def run(self, d: float, simulate, snap: bool = False) -> dict:
        """Steady state at duty ``d`` over the last ``measure_cycles``. ``eff`` is P_load / P_source
        from the switched model (conduction, body-diode and edge losses only). With ``snap`` the
        result also holds ``snap``: rows (t, V at the IC VIN pin, V_load, I_L, V_SW, I_Cin) of the
        measured window, the input ``figures.ripple_figures`` draws."""
        for options in SOLVER_LADDER:
            try:
                res = simulate(self.circuit(d, options))
                break
            except ck.SimulationUnavailable:
                raise
            except Exception:
                if options == SOLVER_LADDER[-1]:
                    raise
        t = res["time"]
        t_end = t[-1]
        w = t >= t_end - self.measure_cycles / self.fsw
        vout, vin = res["vout"][w], res["vin"][w]
        # inductor current per phase = current through its RDCR = (V(lx) - V(vout)) / DCR
        legs = [(res[f"lx{self.suffix(k)}"][w] - res["vout"][w]) / self.l_dcr_ohm
                for k in range(self.n_phases)]
        il = legs[0]              # saturation and ripple are per-phase questions
        il_total = sum(legs)
        # input capacitor current: source current minus switch current is not
        # directly a vector; take it from the Cin ESR resistors.
        # the ESR now returns to ground, so its own node voltage gives the bank current
        icin = sum(res[f"in{i}b"][w] / (b.esr_each_ohm / b.count)
                   for i, b in enumerate(self.cin))
        tw = t[w]
        vload = res["vload"][w] - res["lgnd"][w]      # across the load
        def rms(x):
            return math.sqrt(np.trapezoid(x**2, tw) / (tw[-1] - tw[0]))

        def avg(x):
            return float(np.trapezoid(x, tw) / (tw[-1] - tw[0]))
        p_src = avg(res["src"][w] * (res["src"][w] - res["s1"][w]) / self.source_r_ohm)
        p_load = avg(vload ** 2 / (self.vout_target / self.iout))
        sw0 = res[f"sw{self.suffix(0)}"][w]
        extra = {"snap": np.vstack([tw - tw[0], res["vic"][w], vload, il, sw0, icin])} if snap else {}
        leg_avg = [float(np.trapezoid(x, tw) / (tw[-1] - tw[0])) for x in legs]
        spread = ((max(leg_avg) - min(leg_avg)) / abs(sum(leg_avg) / len(leg_avg))
                  if len(leg_avg) > 1 and sum(leg_avg) else 0.0)
        lags = self._phase_lags(res, w, tw, float(vin.mean()))

        # Ripple and drift, measured cycle by cycle. Peak-to-peak across the whole window is
        # the ripple only once the converter has settled; while anything is still moving it
        # returns the drift instead, and says nothing about having done so -- it read 45 A on
        # a 17 A ripple, which is the sort of number that looks like a saturating inductor.
        # The drift figures are what "has it reached steady state" means, as a number.
        cyc = np.floor((tw - tw[0]) * self.fsw).astype(int)
        def per_cycle(x):
            parts = [x[cyc == j] for j in range(int(cyc.max()) + 1)]
            parts = [q for q in parts if q.size > 4]
            if not parts:
                return float("nan"), float("nan")
            means = np.array([q.mean() for q in parts])
            scale = abs(means.mean()) or 1.0
            return (float(np.median([q.max() - q.min() for q in parts])),
                    float(abs(means[-1] - means[0]) / scale))
        il_pp_cycle, il_drift = per_cycle(il)
        vout_pp_cycle, vout_drift = per_cycle(vout)

        return extra | {
            "il_pp_cycle": il_pp_cycle,
            "vout_pp_cycle": vout_pp_cycle,
            # fractional change in the cycle mean from the first measured cycle to the last
            "il_drift": il_drift,
            "vout_drift": vout_drift,
            "settled": bool(il_drift < 0.02 and vout_drift < 0.02),
            "duty": d,
            "solver": options,
            "vout_avg": float(np.trapezoid(vout, tw) / (tw[-1] - tw[0])),
            "vout_pp": float(vout.max() - vout.min()),
            "vin_pp": float(vin.max() - vin.min()),
            "il_avg": float(np.trapezoid(il, tw) / (tw[-1] - tw[0])),
            "il_pp": float(il.max() - il.min()),
            "il_peak": float(il.max()),
            "icin_rms": rms(icin),
            "vload_avg": float(np.trapezoid(vload, tw) / (tw[-1] - tw[0])),
            "vload_pp": float(vload.max() - vload.min()),
            "vsw_max": float(max(res[f"sw{self.suffix(k)}"][w].max() for k in range(self.n_phases))),
            # the IC's VIN pin, which is what its absolute maximum is written against and
            # what the hot-loop inductance acts on
            "vic_max": float(res["vic"][w].max()),
            "vic_min": float(res["vic"][w].min()),
            # the whole point of interleaving: total ripple into the output bank, and how
            # evenly the phases share, which is a requirement in its own right
            "phases": self.n_phases,
            "il_total_avg": float(np.trapezoid(il_total, tw) / (tw[-1] - tw[0])),
            "il_total_pp": float(il_total.max() - il_total.min()),
            "il_phase_avg": leg_avg,
            "il_spread": spread,
            # read back out of the waveform rather than assumed from how the gates were
            # written: leg k's switch-node rise as a fraction of a period after leg 1's
            "phase_lag_frac": lags,
            "p_in_w": p_src,
            "p_out_w": p_load,
            "eff": p_load / p_src if p_src > 0 else float("nan"),
        }

    def ring_frequency_cf(self) -> float | None:
        """Closed-form switch-node ringing frequency with the high side on:
        the hot-loop inductance against the switch-node and VIN-pin capacitance."""
        if self.l_hot_h <= 0:
            return None
        return 1 / (2 * math.pi * math.sqrt(self.l_hot_h * (self.c_sw_f + self.c_vin_pin_f)))

    def run_edge(self, d: float, simulate, cycles: int = 6, points_per_ring: int = 40) -> dict:
        """Edge-resolved run: a few cycles from steady state with a timestep
        fine enough to resolve hot-loop ringing. Returns the switch-node peak
        and the measured ringing frequency after the last rising edge."""
        f_cf = self.ring_frequency_cf()
        tmax = (1 / f_cf / points_per_ring) if f_cf else self.edge_s / 20
        r_edge = self.r_hot_ac_ohm if self.r_hot_ac_ohm is not None else self.r_hot_ohm
        # A smaller maximum step is an equally valid solution of the same circuit, so retry
        # with one before giving up.
        for shrink in (1.0, 0.7, 0.45):
            tb = replace(self, cycles=cycles, tmax_s=tmax * shrink, measure_cycles=2, r_hot_ohm=r_edge)
            try:
                res = simulate(tb.circuit(d))
                break
            except ck.SimulationUnavailable:
                raise
            except Exception:
                if shrink == 0.45:
                    raise
        # the edge-resolved run looks at one phase: every leg switches identically,
        # only shifted in time
        t, v = res["time"], res[f"sw{self.suffix(0)}"]
        T = 1 / self.fsw
        t0 = (cycles - 1) * T
        last = t >= t0
        out = {"vsw_max": float(v[last].max()), "vsw_min": float(v[last].min()),
               "ring_hz": None, "ring_hz_cf": f_cf, "tmax_s": tmax,
               "waves": {"t": t[last], "sw": v[last], "vic": res["vic"][last]}}
        if self.c_boot_f > 0:
            out["waves"]["vbst"] = res[f"vbst{self.suffix(0)}"][last]
        # ringing after the high-side turn-on edge of the last cycle
        win = (t >= t0 + 2 * self.edge_s) & (t <= t0 + min(0.8 * d * T, 2e-7))
        if win.sum() > 20:
            tw, vw = t[win], v[win] - np.median(v[win])
            idx = np.where(np.diff(np.sign(vw)) != 0)[0]
            if len(idx) >= 4:
                tc = tw[idx] - vw[idx] * (tw[idx + 1] - tw[idx]) / (vw[idx + 1] - vw[idx])
                out["ring_hz"] = float((len(tc) - 1) / (2 * (tc[-1] - tc[0])))
        return out

    def run_at_setpoint(self, simulate, iterations: int = 3, snap: bool = False) -> dict:
        """Adjust duty so the average output equals ``vout_target`` (open loop),
        mimicking what the regulator's loop does in steady state."""
        t = 1 / self.fsw
        # the duties `circuit` can actually switch, with a little room inside them: the gate
        # pulses need a positive flat top on both sides once the edges and both dead times
        # have been taken out of the period
        lo = max(1e-4, 1.5 * self.edge_s / t)
        hi = min(0.98, 1 - 1.5 * (3 * self.edge_s + 2 * self.dead_time_s) / t)
        d = min(max(self.vout_target / self.vin, lo), hi)
        r = self.run(d, simulate)
        for k in range(iterations):
            vout = r["vout_avg"]
            if not math.isfinite(vout) or vout <= 1e-6 * max(self.vout_target, 1e-9):
                # Correcting the duty by vout_target/vout_avg assumes the converter produced
                # something. When it produced nothing the correction is unbounded, and the next
                # run asks for a duty of thousands. Stop on the run that is already wrong rather
                # than on the impossible one that follows it.
                raise ValueError(
                    f"the switched model produced {vout:.4g} V at duty {d:.4g} with "
                    f"{self.vin:g} V in, where {self.vout_target:g} V was expected: the duty "
                    f"cannot be corrected from a result this far from the target. Check the "
                    f"switch resistances, the dead time and the load.")
            d = min(max(d * self.vout_target / vout, lo), hi)
            r = self.run(d, simulate, snap=snap and k == iterations - 1)
        return r


# ── Layout extraction ──────────────────────────────────────────────────────
