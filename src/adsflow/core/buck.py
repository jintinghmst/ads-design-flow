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
            els += [ck.C(f"C{name}{i}", node, f"{low}{i}a", c, ic_v=v0),
                    ck.R(f"R{name}{i}", f"{low}{i}a", f"{low}{i}b", esr),
                    ck.L(f"L{name}{i}", f"{low}{i}b", "0", esl)]
        return els

    def circuit(self, d: float, solver=SOLVER_LADDER[0]) -> ck.Circuit:
        """The open-loop switched buck at duty ``d``. Nodes the run reads: src, s1, vin, vic,
        sw, lx, vout, vload, lgnd, in<i>a/b (input capacitors) and vbst (bootstrap)."""
        t = 1 / self.fsw
        on = d * t - self.dead_time_s
        off = (1 - d) * t - 2 * self.dead_time_s
        if on <= 0 or off <= 0:
            # A duty this far out cannot be switched at this frequency: the gate pulses would
            # have no width, or a negative one. Simulators report that as a parser error on the
            # pulse expression, which says nothing about where the duty came from, so it is
            # caught here with the numbers that produced it.
            raise ValueError(
                f"duty {d:.4g} cannot be switched at {self.fsw / 1e3:.0f} kHz with "
                f"{self.dead_time_s * 1e9:.0f} ns dead time: high-side on-time {on * 1e9:.1f} ns, "
                f"low-side on-time {off * 1e9:.1f} ns; both must be positive "
                f"(duty must lie between {self.dead_time_s / t:.4g} and "
                f"{1 - 2 * self.dead_time_s / t:.4g})")
        tstop = self.cycles * t
        rload = self.vout_target / self.iout
        e = self.edge_s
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
        cir.add(
            # gate drives: HS on for `on`, LS on for `off`, dead time between
            ck.VPulse("VGH", "gh", "0", 0, 5, 0, e, e, on, t),
            ck.VPulse("VGL", "gl", "0", 0, 5, on + self.dead_time_s, e, e, off, t),
            # switches as gate-controlled conductances, ramping over the gate edge
            ck.Switch("SHS", "vic", "sw", "gh", self.rds_hs_ohm),
            ck.Switch("SLS", "sw", "0", "gl", self.rds_ls_ohm),
            # body diode of the low-side FET carries current during dead time
            ck.Diode("DLS", "0", "sw", "DBODY"),
            ck.C("CSW", "sw", "0", self.c_sw_f),
            ck.R("RSWP", "sw", "swp", max(self.r_sw_path_ohm, 1e-6)),
            ck.L("LSWP", "swp", "swl", self.l_sw_path_h) if self.l_sw_path_h > 0
            else ck.VDC("VSWP", "swp", "swl", 0.0),
            ck.L("L1", "swl", "lx", self.l_h, ic_a=self.iout),
            ck.R("RDCR", "lx", "vout", self.l_dcr_ohm))
        cir.models.append(ck.DiodeModel("DBODY", 1e-12, 1.05, 0.01))
        if self.c_boot_f > 0:
            cir.add(ck.VDC("VDRV", "vdrv", "0", self.v_drv), ck.Diode("DBOOT", "vdrv", "vbst", "DBST"),
                    ck.C("CBOOT", "vbst", "sw", self.c_boot_f, ic_v=self.v_drv - 0.4),
                    ck.R("RBLEED", "vbst", "sw", 1e6))
            cir.models.append(ck.DiodeModel("DBST", 1e-9, 1.2, 1.0))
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
        cir.tran = ck.Tran(t / 400, tstop, self.tmax_s, True, method, order, reltol)
        cir.check()
        return cir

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
        il = None
        # inductor current = current through RDCR = (V(lx) - V(vout)) / DCR
        il = (res["lx"][w] - res["vout"][w]) / self.l_dcr_ohm
        # input capacitor current: source current minus switch current is not
        # directly a vector; take it from the Cin ESR resistors.
        icin = sum((res[f"in{i}a"][w] - res[f"in{i}b"][w]) / (b.esr_each_ohm / b.count)
                   for i, b in enumerate(self.cin))
        tw = t[w]
        vload = res["vload"][w] - res["lgnd"][w]      # across the load
        def rms(x):
            return math.sqrt(np.trapezoid(x**2, tw) / (tw[-1] - tw[0]))

        def avg(x):
            return float(np.trapezoid(x, tw) / (tw[-1] - tw[0]))
        p_src = avg(res["src"][w] * (res["src"][w] - res["s1"][w]) / self.source_r_ohm)
        p_load = avg(vload ** 2 / (self.vout_target / self.iout))
        extra = {"snap": np.vstack([tw - tw[0], res["vic"][w], vload, il, res["sw"][w], icin])} if snap else {}
        return extra | {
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
            "vsw_max": float(res["sw"][w].max()),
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
        t, v = res["time"], res["sw"]
        T = 1 / self.fsw
        t0 = (cycles - 1) * T
        last = t >= t0
        out = {"vsw_max": float(v[last].max()), "vsw_min": float(v[last].min()),
               "ring_hz": None, "ring_hz_cf": f_cf, "tmax_s": tmax,
               "waves": {"t": t[last], "sw": v[last], "vic": res["vic"][last]}}
        if self.c_boot_f > 0:
            out["waves"]["vbst"] = res["vbst"][last]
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
        lo = max(1e-4, 1.5 * self.dead_time_s / t)
        hi = min(0.98, 1 - 3 * self.dead_time_s / t)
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
