"""A cycle-averaged model of the converter, as a quick check on the switching one.

GENERIC MODEL, NOT MP2888A -- the same caveat as everywhere else. This follows the
adaptive-on-time formulation of Huang, Sun, Kim, Xu, Jin, Wu, Yang, Qiu, Fan and Hwang,
"Averaged Behavior Model of Current-Mode Buck Converters for Transient Power Noise
Analysis" (IEEE Trans. EMC 65(3), 2023): on-time fixed by Ton = Vout/(Vin*f_nom), a
Type II compensator on the voltage loop, and a current loop that sets the switching
PERIOD rather than the duty. Their equation numbers are cited where used.

What it is for, and what it is not. It carries no switching and no ripple, so it cannot
answer anything about switch-node stress, dead time or beat-frequency current sharing --
those need the switching sheet. What it does cheaply is the thing the switching sheet is
expensive at: loop gain, and the shape of a load-step response, in seconds rather than
tens of minutes. Where the two disagree, the switching model is the authority on anything
involving a switching edge and this one is the authority on nothing; a disagreement is a
reason to look, not a result.

NONE of the paper's parameter values are used. Theirs describe a 3.8 V phone rail; ours
are read from the design where it records them and marked ASSUMED where it does not, with
the range each could take. :mod:`adsflow.core.provenance` holds that accounting.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np


@dataclass
class AvgParams:
    """Every value, with where it came from in the comment beside it."""
    # --- from the design, sourced ---
    vin: float = 12.0                     # design: operating.vin_nom
    vref: float = 1.0                     # MP2888A datasheet Rev 1.1 p.17 (VID DAC)
    f_nom: float = 400e3                  # design decision, recorded with its PMBus code
    l_h: float = 1.6e-7                   # XAL7030-161ME datasheet p.1
    r_l: float = 1.15e-3                  # XAL7030-161ME datasheet p.1 (DCR typ)
    ron_h: float = 2.57e-3                # TDA21472 datasheet 2.0 p.10 Figure 7
    ron_l: float = 0.88e-3                # TDA21472 datasheet 2.0 p.10 Figure 7
    c_out: float = 1.408e-3               # design: the cout bank, derated
    r_esr: float = 1.224e-4               # design: parallel ESR of that bank
    phases: int = 2                       # design: design.phases
    t_on_min: float = 3.5e-8              # design: MFR_PWM_LIMIT (37h) MIN_ON_TIME
    t_off_min: float = 5.5e-8             # design: MFR_PWM_LIMIT (37h) MIN_OFF_TIME

    # --- ASSUMED: the MP2888A's internals are not published. Ranges in provenance.py ---
    k_dc: float = 200.0                   # ASSUMED error-amplifier DC gain
    f_p0: float = 400.0                   # ASSUMED dominant pole, Hz
    f_p1: float = 800e3                   # ASSUMED high-frequency pole: 2 x f_nom
    f_z1: float = 16e3                    # ASSUMED compensation zero
    t_d: float = 180e-9                   # ASSUMED control delay
    r_i: float = 0.1                      # ASSUMED current-sense gain, V/A
    s_ramp: float = 1.2e5                 # ASSUMED slope-compensation ramp, V/s

    assumed: tuple = field(default=("k_dc", "f_p0", "f_p1", "f_z1", "t_d", "r_i", "s_ramp"))

    def t_on(self, vin: float, vout: float) -> float:
        """Huang et al. eq (1), with the part's own minimum on-time applied."""
        return max(vout / (vin * self.f_nom), self.t_on_min)


class AveragedBuck:
    """Per-cycle state: output voltage, inductor current, and the compensator."""

    def __init__(self, p: AvgParams):
        self.p = p
        self.vout = 0.0
        self.il = 0.0
        self.x1 = 0.0      # compensator states, from the two poles of eq (3)
        self.x2 = 0.0
        self.last_tsw = 1.0 / p.f_nom
        self.delay: list[float] = []

    def _compensator(self, err: float, dt: float) -> float:
        """Type II: one zero, two poles, plus a transport delay (Huang eq. 3).

        Written as two cascaded first-order states rather than a transfer function, so it
        steps in the time domain alongside the power stage.
        """
        p = self.p
        wp0, wp1, wz1 = 2 * math.pi * p.f_p0, 2 * math.pi * p.f_p1, 2 * math.pi * p.f_z1
        # Backward Euler, not forward. The high-frequency pole sits at twice the switching
        # frequency, so its time constant is a fraction of the cycle this model steps by:
        # explicit integration of it is unconditionally unstable here (wp1*dt came out at
        # 12.6, where 2 is the limit) and the output duly went to megavolts.
        self.x1 = (self.x1 + dt * wp0 * p.k_dc * err) / (1 + dt * wp0)
        shaped = self.x1 + (p.k_dc * err - self.x1) * (wp0 / wz1)   # the zero
        self.x2 = (self.x2 + dt * wp1 * shaped) / (1 + dt * wp1)
        self.delay.append(self.x2)
        n = max(1, int(round(p.t_d / dt)))
        return self.delay.pop(0) if len(self.delay) > n else self.x2

    def step(self, i_load: float) -> dict:
        """Advance one averaged switching cycle.

        Huang et al. give a closed form for the period in their eq (12). I could not make
        it dimensionally consistent with their own eq (8) -- eq (8) puts the control
        voltage within a few hundred millivolts of Ri*iL, while eq (12) requires it near
        -19 V for our operating point, and their eqs (10) and (11) do not agree with each
        other as printed. Rather than carry a transcription I cannot defend, the period is
        taken from the adaptive-on-time rule itself, which needs no algebra: the on-time
        is fixed by eq (1), the current ramps at their eqs (6) and (7), and the off-time
        ends when the falling current-sense signal meets the control voltage.
        """
        p = self.p
        err = p.vref - self.vout
        # the compensator is stepped by the cycle it is about to command, not by some
        # smaller fixed step: this is a per-cycle model and every state in it advances a
        # cycle at a time. Mixing the two put a whole cycle of inductor current into every
        # 62.5 ns and the output ran to 7 V.
        dt = self.last_tsw
        v_ea = self._compensator(err, dt)
        # Vout here is the PROGRAMMED output, not the measured one. Huang eq (1) writes
        # Vout, and reading that as the live output makes the feed-forward a positive
        # feedback path: a high output lengthens the on-time, which raises the output.
        # It ran to 10.7 V. A real adaptive on-time timer is set from the VID code.
        t_on = p.t_on(p.vin, p.vref)
        s_r = (p.vin - self.il * (p.ron_h + p.r_l) - self.vout) / p.l_h     # eq (6)
        s_f = (-self.il * (p.ron_l + p.r_l) - self.vout) / p.l_h            # eq (7)
        # In a current-mode loop the comparator SETS the valley; it does not nudge the
        # current from wherever it was. Incrementing self.il instead let it walk away a
        # few amps per cycle and the operating point went with it.
        # No floor at zero. Both switches are synchronous and the part is run in forced
        # CCM, so the valley goes negative at light load -- it must: 2 A of load spread
        # over two phases against 14 A of ripple has the current below zero for most of
        # the cycle. Clamping it made the converter unable to deliver less than 14 A.
        i_valley = v_ea / p.r_i
        rise = s_r * t_on
        t_off = min(max(rise / max(-s_f, 1.0), p.t_off_min), 40 / p.f_nom)
        t_sw = t_on + t_off
        self.il = i_valley + 0.5 * rise
        d = t_on / t_sw
        v_sw = d * (p.vin - self.il * p.ron_h) - (1 - d) * self.il * p.ron_l   # eq (13)
        i_total = self.il * p.phases
        self.vout += t_sw * (i_total - i_load) / p.c_out
        self.last_tsw = t_sw
        return {"vout": self.vout + (i_total - i_load) * p.r_esr, "il": self.il,
                "t_sw": t_sw, "duty": d, "v_ea": v_ea,
                "fsw": 1 / t_sw if t_sw else 0.0}


def load_step(p: AvgParams, i_low: float, i_high: float, slew: float,
              t_step: float = 200e-6, t_stop: float = 600e-6) -> dict:
    """Step the load and report the droop, the recovery and where it settles.

    Time advances one switching cycle per iteration, because that is the only time step
    this model has: everything in it is a per-cycle average.
    """
    m = AveragedBuck(p)
    ts, vs = [], []
    t = 0.0
    while t < t_stop:
        i = i_low if t < t_step else min(i_high, i_low + slew * (t - t_step))
        r = m.step(i)
        t += r["t_sw"]
        ts.append(t); vs.append(r["vout"])
    t_arr, v = np.asarray(ts), np.asarray(vs)
    before = (t_arr > t_step - 50e-6) & (t_arr < t_step)
    after = t_arr >= t_step
    settled = t_arr >= t_step + 300e-6
    v0 = float(v[before].mean()) if before.any() else float("nan")
    return {"t": t_arr, "vout": v, "v_before": v0,
            "v_min": float(v[after].min()) if after.any() else float("nan"),
            "droop_v": v0 - float(v[after].min()) if after.any() else float("nan"),
            "v_settled": float(v[settled].mean()) if settled.any() else float("nan"),
            "cycles": len(v)}


def loop_gain(p: AvgParams, f_hz) -> dict:
    """Open-loop gain of the voltage loop, from the same Type II form (Huang eq. 3).

    This is the cheap answer, and it is only as good as the assumed compensator: k_dc,
    the poles, the zero and the delay are all ASSUMED, because the MP2888A does not
    publish them. Treat a margin from here as a sanity check on the switching model's,
    never as a replacement for it.
    """
    f = np.asarray(f_hz, dtype=float)
    s = 2j * np.pi * f
    wp0, wp1, wz1 = (2 * np.pi * x for x in (p.f_p0, p.f_p1, p.f_z1))
    comp = p.k_dc * (1 + s / wz1) / ((1 + s / wp0) * (1 + s / wp1)) * np.exp(-s * p.t_d)
    # current-mode power stage: single pole at the output, plus the ESR zero
    w_p = 1.0 / (p.c_out * p.vref / max(p.phases * 1.0, 1e-9)) if p.c_out else 1.0
    stage = (1 + s * p.c_out * p.r_esr) / (1 + s / (2 * np.pi * 5e3))
    t_loop = comp * stage / p.r_i
    mag = 20 * np.log10(np.abs(t_loop))
    phase = np.degrees(np.unwrap(np.angle(t_loop)))
    cross = np.where(np.diff(np.sign(mag)) < 0)[0]
    fc = float(np.interp(0.0, [mag[cross[0] + 1], mag[cross[0]]],
                         [f[cross[0] + 1], f[cross[0]]])) if len(cross) else float("nan")
    pm = float(180 + np.interp(fc, f, phase)) if fc == fc else float("nan")
    return {"f": f, "mag_db": mag, "phase_deg": phase, "fc_hz": fc, "pm_deg": pm,
            "assumed": list(p.assumed),
            "caveat": "every compensator value here is ASSUMED; the MP2888A does not "
                      "publish them, so this margin is a cross-check, not evidence"}
