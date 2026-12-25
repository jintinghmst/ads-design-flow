"""The runs the sheet has to do, and the gates every number has to pass first.

The requirement lists five tests -- three input voltages, start-up, a load step, the step
repeated near the loop's crossover, and an output short -- and three conditions that come
before any of them is reported: the circuit has reached steady state, halving the time
step changes the result by less than 2%, and the switch node is physically reasonable.

Those three are gates, not commentary. A number that fails one of them is not a worse
number, it is not a measurement: this module returns it with ``trustworthy`` false and the
reason attached, so a result cannot reach a report without its own verdict on whether it
means anything. The project has already published a 63 V pin stress and an 89 V one that
were both artefacts of an unresolved ring, and a 45 A ripple that was really drift.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

import numpy as np

from . import simsheet as ss
from .loadprofile import LoadProfile


@dataclass
class Case:
    """One run: what to change about the sheet, and which window to measure."""
    name: str
    vin: float = 12.0
    tstop_s: float = 600e-6
    window_s: tuple[float, float] = (500e-6, 600e-6)
    load: LoadProfile | None = None
    short_at_s: float | None = None
    note: str = ""
    # A load step is SUPPOSED to move. Demanding a flat output across one asks the circuit
    # not to do the thing being tested, and the first version of this gate rejected three
    # perfectly good transient runs for exactly that. What a transient case has to show is
    # that it was settled BEFORE the event, so the response is the circuit's and not
    # left-over start-up.
    transient: bool = False
    settle_window_s: tuple[float, float] | None = None


def standard_cases(crossover_hz: float = 57e3) -> list[Case]:
    """The five the requirement asks for, at the conditions it gives."""
    quiet = LoadProfile(i_low=20.0, i_high=20.0, connect_s=150e-6,
                        start_s=1.0, duration_s=0.0, period_s=1.0, repeats=0)
    step = LoadProfile(i_low=2.0, i_high=38.0, slew_a_per_s=2e6, connect_s=150e-6,
                       start_s=400e-6, duration_s=200e-6, period_s=500e-6, repeats=1)
    # "near the loop crossover": step it at a period of about 1/fc, so the loop is being
    # driven where its own response lives rather than well below it
    fast = LoadProfile(i_low=2.0, i_high=38.0, slew_a_per_s=2e6, connect_s=150e-6,
                       start_s=300e-6, duration_s=1 / (2 * crossover_hz),
                       period_s=1 / crossover_hz, repeats=12)
    return [
        Case("Vin 9.6 V", vin=9.6, load=quiet, note="low line, steady 20 A"),
        Case("Vin 12 V", vin=12.0, load=quiet, note="nominal, steady 20 A"),
        Case("Vin 14.4 V", vin=14.4, load=quiet, note="high line, steady 20 A"),
        Case("Start-up", vin=12.0, tstop_s=400e-6, window_s=(0.0, 400e-6), load=quiet,
             note="from a dead board; the whole run is the measurement"),
        Case("Load step 2-38 A", tstop_s=800e-6, window_s=(380e-6, 700e-6), load=step,
             transient=True, settle_window_s=(300e-6, 390e-6), note="2 A/us up and back"),
        Case(f"Repeated step near {crossover_hz / 1e3:.0f} kHz", tstop_s=700e-6,
             window_s=(300e-6, 650e-6), load=fast, transient=True,
             settle_window_s=(200e-6, 290e-6),
             note="stepped at the loop's own crossover"),
        Case("Output short", tstop_s=600e-6, window_s=(380e-6, 520e-6), load=quiet,
             short_at_s=400e-6, transient=True, settle_window_s=(300e-6, 390e-6),
             note="1 milliohm across the output"),
    ]


@dataclass
class Result:
    case: str
    vout_mean: float = float("nan")
    vout_min: float = float("nan")
    vout_max: float = float("nan")
    ripple_v: float = float("nan")
    fsw_hz: float = float("nan")
    interleave_deg: float = float("nan")
    il_spread: float = float("nan")
    sw_max: float = float("nan")
    sw_min: float = float("nan")
    vin_pin_max: float = float("nan")
    settled: bool = False
    drift: float = float("nan")
    step_change: float = float("nan")
    sw_sane: bool = False
    settled_before: float = float("nan")
    failures: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def trustworthy(self) -> bool:
        """Not "passed": this is whether the number is a measurement at all."""
        return not self.failures and not self.error


def _build(d: ss.SheetDesign, case: Case):
    dd = replace(d, vin=case.vin, load=case.load or d.load)
    sh = ss.build(dd, case.tstop_s)
    if case.short_at_s is not None:
        # a real short: a switch across the output, closed partway through the run
        sh.add("Output and Load",
               ck_pulse(case.short_at_s), ck_switch())
    return dd, sh


def ck_pulse(t_at: float):
    from . import circuit as ck
    return ck.VPulse("VSHORT", "shortcmd", "0", 0.0, 1.0, t_at, 1e-9, 1e-9, 1.0, 10.0)


def ck_switch():
    from . import circuit as ck
    return ck.Switch("SSHORT", "vload", "lgnd", "shortcmd", 1e-3, v_full=1.0, v_th=0.5)


def _measure(res, d: ss.SheetDesign, case: Case) -> dict:
    t = np.asarray(res["time"])
    g = lambda n: np.asarray(res[n])
    a, b = case.window_s
    w = (t >= a) & (t <= b)
    if w.sum() < 50:
        w = t >= t[-1] - (b - a)
    vo = g("vout")
    out = {"vout_mean": float(vo[w].mean()), "vout_min": float(vo[w].min()),
           "vout_max": float(vo[w].max()), "sw_max": float(g("sw1")[w].max()),
           "sw_min": float(g("sw1")[w].min()), "vin_pin_max": float(g("vic")[w].max())}
    tw = t[w]
    cyc = np.floor((tw - tw[0]) * d.fsw).astype(int)
    parts = [vo[w][cyc == j] for j in range(int(cyc.max()) + 1)] if len(tw) else []
    parts = [p for p in parts if p.size > 4]
    if parts:
        means = np.array([p.mean() for p in parts])
        out["ripple_v"] = float(np.median([p.max() - p.min() for p in parts]))
        out["drift"] = float(abs(means[-1] - means[0]) / (abs(means.mean()) or 1.0))
    il1 = (g("lx1") - vo) / d.l_dcr_ohm
    il2 = (g("lx2") - vo) / d.l_dcr_ohm if "lx2" in res else il1
    m1, m2 = float(il1[w].mean()), float(il2[w].mean())
    out["il_spread"] = abs(m1 - m2) / max(abs((m1 + m2) / 2), 1e-9)
    p1 = g("pwm1")[w] > 0.5
    u1 = tw[np.flatnonzero(np.diff(p1.astype(int)) > 0)]
    if len(u1) > 3:
        T = float(np.mean(np.diff(u1)))
        out["fsw_hz"] = 1.0 / T if T else float("nan")
        if "pwm2" in res:
            p2 = g("pwm2")[w] > 0.5
            u2 = tw[np.flatnonzero(np.diff(p2.astype(int)) > 0)]
            lags = [(x - u1[u1 < x][-1]) / T for x in u2 if (u1 < x).any()]
            if lags:
                out["interleave_deg"] = float(np.median(lags) * 360.0)
    return out


def run_case(d: ss.SheetDesign, case: Case, backend, out_dir, sw_abs_max: float = 25.0,
             sw_abs_min: float = -5.0, step_tol: float = 0.02) -> Result:
    """Run one case twice -- once at the sheet's step, once at half it -- and gate it."""
    r = Result(case=case.name)
    try:
        dd, sh = _build(d, case)
        note = [f"{case.name}: {case.note}", ss.LABEL.upper()]
        res = backend.transient(sh.circuit, out_dir, bench="simsheet",
                                sections=sh.section, section_order=ss.SECTION_ORDER, note=note)
        m = _measure(res, dd, case)
        for k, v in m.items():
            setattr(r, k, v)
        if case.settle_window_s:
            pre = _measure(res, dd, replace(case, window_s=case.settle_window_s))
            r.settled_before = pre.get("drift", float("nan"))
        # halve the step and see whether anything that matters moves
        sh2 = ss.build(replace(dd), case.tstop_s)
        sh2.circuit.tran.max_step = (sh.circuit.tran.max_step or 1e-9) / 2
        if case.short_at_s is not None:
            sh2.add("Output and Load", ck_pulse(case.short_at_s), ck_switch())
        res2 = backend.transient(sh2.circuit, out_dir, bench="simsheet_half",
                                 sections=sh2.section, section_order=ss.SECTION_ORDER)
        m2 = _measure(res2, dd, case)
        base = abs(m["vout_mean"]) or 1.0
        r.step_change = abs(m2["vout_mean"] - m["vout_mean"]) / base
    except Exception as e:                                   # a run that died is not a result
        r.error = f"{type(e).__name__}: {e}"
        r.failures.append("the simulation did not complete")
        return r

    r.settled = bool(r.drift == r.drift and r.drift < 0.02)
    r.sw_sane = bool(sw_abs_min <= r.sw_min and r.sw_max <= sw_abs_max)
    if case.transient:
        # settled before the event, which is what makes the response meaningful
        if case.settle_window_s and not (r.settled_before == r.settled_before
                                         and r.settled_before < 0.02):
            r.failures.append(f"not settled before the event "
                              f"(drift {r.settled_before * 100:.1f}% > 2%)")
    elif case.name != "Start-up" and not r.settled:
        r.failures.append(f"not in steady state (drift {r.drift * 100:.1f}% > 2%)")
    if not (r.step_change == r.step_change and r.step_change < step_tol):
        r.failures.append(f"halving the time step moved Vout by {r.step_change * 100:.1f}% "
                          f"(> {step_tol * 100:.0f}%)")
    if not r.sw_sane:
        r.failures.append(f"switch node {r.sw_min:+.2f} to {r.sw_max:.2f} V, outside "
                          f"{sw_abs_min:+g} to {sw_abs_max:g} V")
    return r


def run_all(d: ss.SheetDesign, backend, out_dir, cases=None) -> list[Result]:
    return [run_case(d, c, backend, out_dir) for c in (cases or standard_cases())]
