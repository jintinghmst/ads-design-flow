"""Closed-loop switched simulation of a synchronous buck with its controller.

The power stage is integrated as a switched state-space model (fixed step,
RK4): source and cable (R, L), input and output capacitor banks (C with DC-bias
curve, ESR, ESL plus mounting inductance), inductor (L(I) curve, DCR), high- and
low-side switches with on-resistance, body diodes and discontinuous conduction,
the board's lumped copper parasitics (``parasitics.Lumped.apply_plant``: SW-path
resistance, output path and ground return R and L to the load), and the feedback
divider with an optional series injection source.

Series inductances in the output network are lumped and solved algebraically,
v = L di/dt with di/dt taken from the inductor's and the load's current slopes, so
they add no state: the output capacitors' ESL and mounting inductance put the
ESL step into the ripple, and the output-path inductance adds L di/dt to a load step. The
controller is evaluated every step from the same measurements a real IC sees.

Controllers (``COT``, ``VoltageMode``, ``PeakCurrentMode``) are behavioural
models parameterised from datasheet values. Datasheets rarely publish every
internal value (ripple-injection gain, compensation), so a controller carries
``validated_by``: a result from an unvalidated controller is evidence of
behaviour, not proof, and checks built from it stay INCOMPLETE until the model
has been matched to a vendor waveform or a bench measurement.

What it answers: regulation across line and load (item 3), loop gain and phase
margin by injection (4), load steps (5), start-up and shut-down (6), light-load
pulse skipping (7), input steps, dips, brown-out and hot-plug (8), overload,
short circuit, hiccup and recovery (18), and source/cable interaction (19).
Multiphase: a controller carries ``phases``. The plant's inductor, DCR and
switch resistances describe **one** leg, and the simulation integrates one
inductor current per leg into a shared output and a shared input node.
Fixed-frequency controllers interleave their legs by ``k/(n fsw)``; ``COT`` has no
clock to interleave, so it rotates the pulse request between legs instead, which
is what multiphase constant-on-time parts do. Per-leg waveforms are in
``Waves.il_n`` and ``Waves.vsw_n``. ``Waves.il`` stays leg 0's current, because
saturation, ripple and the valley limit are per-leg questions; ``Waves.il_total``
is what the output node sees.

What it does not: switching-edge ringing (use ``buck.BuckTestbench.run_edge``)
and anything faster than the step ``dt``.
"""
from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field

import numpy as np


# ── power stage ────────────────────────────────────────────────────────────

@dataclass
class Bank:
    """``count`` identical parallel capacitors. ``c_vs_v``: [(V, C/C_nom)]. ``esl_h``: the
    part's ESL (datasheet); ``l_mount_h``: its pads, vias and plane connection (layout)."""
    c_f: float
    esr_ohm: float
    count: int = 1
    c_vs_v: list[tuple[float, float]] | None = None
    esl_h: float = 0.0
    l_mount_h: float = 0.0

    def c_at(self, v: float) -> float:
        if self.c_vs_v:
            xs, ys = zip(*sorted(self.c_vs_v))
            return self.c_f * self.count * float(np.interp(abs(v), xs, ys))
        return self.c_f * self.count

    @property
    def g(self) -> float:
        return self.count / self.esr_ohm


@dataclass
class Plant:
    l_h: float
    dcr_ohm: float
    cin: list[Bank]
    cout: list[Bank]
    rds_hs: float
    rds_ls: float
    r_top: float
    r_bot: float
    vf_body: float = 0.7
    r_body: float = 0.02
    src_r_ohm: float = 0.05
    src_l_h: float = 1e-6
    r_out_path: float = 0.0         # output caps to the load point (VOUT copper)
    sense_at_load: bool = True       # divider tap at the load (else at the caps)
    r_sw_path: float = 0.0          # SW pin to the inductor (copper)
    l_out_path: float = 0.0         # output caps to the load point, series inductance
    r_gnd_path: float = 0.0         # load ground back to the IC / divider ground (copper)
    l_gnd_path: float = 0.0
    l_vs_i: list[tuple[float, float]] | None = None   # (A, L/L_nom)

    def l_at(self, i: float) -> float:
        if self.l_vs_i:
            xs, ys = zip(*sorted(self.l_vs_i))
            return self.l_h * float(np.interp(abs(i), xs, ys))
        return self.l_h


# ── sources and loads ──────────────────────────────────────────────────────

def constant(v):
    return lambda t: v


def ramp(v0, v1, t0, t1):
    def f(t):
        if t <= t0:
            return v0
        if t >= t1:
            return v1
        return v0 + (v1 - v0) * (t - t0) / (t1 - t0)
    return f


def piecewise(points):
    """[(t, value), ...] linear between points, held outside."""
    ts, vs = zip(*points)
    return lambda t: float(np.interp(t, ts, vs))


@dataclass
class Load:
    """Norton load: current = i(t) + v * g(t). ``von``: an electronic load in
    CC mode draws nothing below this voltage."""
    i: callable = constant(0.0)
    g: callable = constant(0.0)
    von: float = 0.0

    @staticmethod
    def current(i_fn, von=0.0):
        return Load(i_fn if callable(i_fn) else constant(i_fn), constant(0.0), von)

    @staticmethod
    def resistor(r_fn):
        rf = r_fn if callable(r_fn) else constant(r_fn)
        return Load(constant(0.0), lambda t: 1.0 / rf(t))

    @staticmethod
    def step(i0, i1, t0, slew_a_per_s, von=0.0):
        t1 = t0 + abs(i1 - i0) / slew_a_per_s
        return Load(ramp(i0, i1, t0, t1), constant(0.0), von)


# ── controllers ────────────────────────────────────────────────────────────

@dataclass
class Meas:
    t: float
    vin: float       # at the IC's VIN pin (input-cap node)
    vout: float      # output-cap node
    vload: float
    vfb: float
    il: float        # leg 0's inductor current, not the total
    en: bool
    il_n: tuple[float, ...] = ()     # every leg's inductor current
    il_total: float = 0.0            # their sum: what the output node is fed

    def __post_init__(self):
        if not self.il_n:
            self.il_n, self.il_total = (self.il,), self.il


@dataclass
class Common:
    """Supervisory behaviour shared by all controllers (datasheet values)."""
    vref: float
    t_ss: float = 1e-3               # soft-start ramp time
    uvlo_on: float = 0.0             # VIN rising threshold
    uvlo_off: float = 0.0            # VIN falling threshold
    pulse_skip: bool = True          # zero-cross: low side off at I_L = 0 (DCM)
    prebias_safe: bool = True        # no low-side turn-on before the first high-side pulse
    uvp_frac: float | None = None    # output under-voltage protection (fraction of vref)
    uvp_delay: float = 0.0
    hiccup_off: float | None = None  # off time before restart after UVP
    ovp_frac: float | None = None    # high side held off above this fraction of vref
    ocp_total: float | None = None   # A, total output over-current fault (NOT the per-phase clamp)
    ocp_delay: float = 0.0           # s, blanking time before the fault is declared
    ocp_average_tau: float = 20e-6   # s, averaging the fault threshold is compared against
    discharge_r: float | None = None # output discharge when disabled (ohm), if the IC has one
    validated_by: str = ""           # vendor waveform or bench data the model was matched to


EPS = 1e-12      # s, tolerance when comparing a time against a scheduled event


class _Base:
    """Controllers set ``next_t``: the absolute time of their next scheduled
    transition (end of an on-time or dead time, a PWM edge). The simulation
    shortens its step to land on it, so switching instants are exact rather
    than quantised to the step.

    Gates are per leg: ``hs_n[k]``/``ls_n[k]``. ``hs``/``ls`` read leg 0, which is
    the whole story when ``phases`` is 1."""

    def __init__(self, common: Common, phases: int = 1):
        self.c = common
        self.n = max(1, int(phases))
        self.next_t = math.inf
        self.t_last = None
        self.state = "off"            # off | ss | run | hiccup
        self.t_state = 0.0
        self.vref_now = 0.0
        self.hs_n = [False] * self.n
        self.ls_n = [False] * self.n
        self.pulsed_n = [False] * self.n    # pre-bias safety is per leg
        self.t_uv = None
        self.t_oc = None
        self.i_avg = 0.0
        self.t_ocp_last = None
        self.events: list[tuple[float, str]] = []

    @property
    def hs(self) -> bool:
        return self.hs_n[0]

    @property
    def ls(self) -> bool:
        return self.ls_n[0]

    @property
    def pulsed(self) -> bool:
        return any(self.pulsed_n)

    @pulsed.setter
    def pulsed(self, v):
        self.pulsed_n = [bool(v)] * self.n

    def _gates_off(self):
        self.hs_n = [False] * self.n
        self.ls_n = [False] * self.n

    def _supervise(self, m: Meas):
        c = self.c
        ok_in = m.vin >= (c.uvlo_off if self.state in ("ss", "run") else c.uvlo_on)
        if not m.en or not ok_in:
            if self.state != "off":
                self.events.append((m.t, "disabled" if not m.en else "UVLO"))
            self.state, self.t_state, self.vref_now, self.pulsed = "off", m.t, 0.0, False
            return False
        if self.state == "hiccup":
            if m.t - self.t_state >= (c.hiccup_off or 0.0):
                self.events.append((m.t, "restart"))
                self.state, self.t_state, self.pulsed = "ss", m.t, False
            else:
                return False
        if self.state == "off":
            self.events.append((m.t, "start"))
            self.state, self.t_state = "ss", m.t
        if self.state == "ss":
            frac = (m.t - self.t_state) / c.t_ss if c.t_ss > 0 else 1.0
            self.vref_now = c.vref * min(frac, 1.0)
            if frac >= 1.0:
                self.state = "run"
        else:
            self.vref_now = c.vref
        if c.uvp_frac is not None and self.state == "run":
            if m.vfb < c.uvp_frac * c.vref:
                self.t_uv = m.t if self.t_uv is None else self.t_uv
                if m.t - self.t_uv >= c.uvp_delay:
                    self.events.append((m.t, "UVP hiccup" if c.hiccup_off is not None else "UVP latch"))
                    self.state, self.t_state, self.t_uv, self.vref_now = "hiccup", m.t, None, 0.0
                    if c.hiccup_off is None:
                        self.c = copy.copy(c)
                        self.c.hiccup_off = math.inf
                    return False
            else:
                self.t_uv = None
        # Total over-current. A per-phase valley or peak clamp is not this: a clamp throttles
        # pulses and keeps regulating, so a converter that can source a hundred amps into a
        # short simply does, holding the output up, and no under-voltage ever appears either.
        # The fault that stops it is a separate, slower one on the AVERAGE output current.
        # Without it a dead short reports no protection operating at all, which is what a
        # short-circuit check exists to catch.
        if c.ocp_total is not None and self.state == "run":
            el = 0.0 if self.t_ocp_last is None else m.t - self.t_ocp_last
            self.t_ocp_last = m.t
            tau = max(c.ocp_average_tau, 1e-9)
            self.i_avg += (m.il_total - self.i_avg) * min(el / tau, 1.0)
            if self.i_avg > c.ocp_total:
                self.t_oc = m.t if self.t_oc is None else self.t_oc
                if m.t - self.t_oc >= c.ocp_delay:
                    self.events.append((m.t, "OCP hiccup" if c.hiccup_off is not None else "OCP latch"))
                    self.state, self.t_state, self.t_oc, self.vref_now = "hiccup", m.t, None, 0.0
                    if c.hiccup_off is None:
                        self.c = copy.copy(c)
                        self.c.hiccup_off = math.inf
                    return False
            else:
                self.t_oc = None
        return True

    def _ls_allowed(self, il: float, k: int = 0) -> bool:
        if self.c.prebias_safe and not self.pulsed_n[k]:
            return False
        return not (self.c.pulse_skip and il <= 0.0)


class COT(_Base):
    """Constant on-time with ripple injection (D-CAP-style).

    A pulse starts when V_FB + ramp falls below the reference, the off-time has
    reached ``t_off_min`` and the inductor current is below the valley limit.
    On-time adapts to keep the frequency near ``fsw``:
    t_on = (Vout_set + r_comp * I_L,avg) / (Vin fsw). ``r_comp`` models the
    loss compensation of adaptive on-time timers, which stretch the on-time as
    conduction drops grow with load (0 = pure Vout/Vin timer).
    The ramp emulates inductor ripple: k_ramp * (I_L - lowpass(I_L)).
    ``ki`` adds an integrator on V_FB error (D-CAP3-style DC correction).

    With ``phases`` > 1 there is one comparator and one pulse request per trigger,
    routed to the next leg in rotation: a multiphase constant-on-time controller
    hands successive pulses to successive phases rather than firing them together,
    and that is what spreads them over the period. Each leg then runs its own
    on-time, dead-time and minimum-off-time timers. The ramp is formed from the
    total inductor current, as the single comparator sees it; the valley limit and
    the zero-cross test are per leg.
    """

    def __init__(self, common: Common, *, fsw: float, vout_set: float, t_off_min: float,
                 i_valley_limit: float, k_ramp: float, tau_ramp: float, t_on_min: float = 0.0,
                 t_dead: float = 10e-9, ki: float = 0.0, r_comp: float = 0.0, phases: int = 1,
                 ki_clamp: float | None = None):
        super().__init__(common, phases)
        self.fsw, self.vout_set, self.t_off_min, self.t_on_min = fsw, vout_set, t_off_min, t_on_min
        self.i_valley, self.k_ramp, self.tau_ramp, self.t_dead, self.ki = (
            i_valley_limit, k_ramp, tau_ramp, t_dead, ki)
        # How far the DC loop may move the reference. A trim loop has finite authority: it
        # exists to cancel the volt or two of percent that ripple mode sits off by, not to
        # wind up without bound. Unclamped, a fault that holds the output down for
        # milliseconds integrates to VOLTS, and the stored charge lands on the load the
        # moment the fault clears -- which reads as a plausible recovery waveform rather
        # than as the modelling artefact it is. Default: 5 % of the reference.
        self.ki_clamp = ki_clamp
        self.r_comp = r_comp
        self.legs = [{"il_lp": 0.0, "t_on_start": -1.0, "t_off_start": -1.0,
                      "t_phase": 0.0, "phase": "idle"} for _ in range(self.n)]
        self.next_leg = 0
        self.integ = 0.0
        self.valley_limited = 0

    # leg 0's timer state, and a way to prime every leg at once (used to start a
    # simulation already running rather than from zero)
    @property
    def phase(self) -> str:
        return self.legs[0]["phase"]

    @phase.setter
    def phase(self, v: str):
        for lg in self.legs:
            lg["phase"] = v

    @property
    def il_lp(self) -> float:
        return self.legs[0]["il_lp"]

    @il_lp.setter
    def il_lp(self, v: float):
        for lg in self.legs:
            lg["il_lp"] = v

    def _t_on(self, lg, m: Meas) -> float:
        return max((self.vout_set + self.r_comp * max(lg["il_lp"], 0.0))
                   / (max(m.vin, 0.1) * self.fsw), self.t_on_min)

    def update(self, m: Meas, dt: float):
        el = 0.0 if self.t_last is None else m.t - self.t_last
        self.t_last = m.t
        for k, lg in enumerate(self.legs):
            lg["il_lp"] += (m.il_n[k] - lg["il_lp"]) * min(el / self.tau_ramp, 1.0)
        self.next_t = math.inf
        if not self._supervise(m):
            self._gates_off()
            for k, lg in enumerate(self.legs):
                lg["phase"], lg["il_lp"] = "idle", m.il_n[k]
            self.integ = 0.0
            return
        ramp = self.k_ramp * (m.il_total - sum(lg["il_lp"] for lg in self.legs))
        if self.ki:
            lim = self.ki_clamp if self.ki_clamp is not None else 0.05 * self.c.vref
            self.integ = min(max(self.integ + self.ki * (self.vref_now - m.vfb) * el, -lim), lim)
        ref = self.vref_now + self.integ
        ovp = self.c.ovp_frac is not None and m.vfb > self.c.ovp_frac * self.c.vref
        # each leg advances its own on / dead / off timers
        for k, lg in enumerate(self.legs):
            ph = lg["phase"]
            if ph == "hs":
                if m.t - lg["t_on_start"] >= self._t_on(lg, m) - EPS or ovp:
                    lg["t_off_start"], lg["t_phase"], ph = m.t, m.t, "dead_ls"
            elif ph == "dead_ls" and m.t - lg["t_phase"] >= self.t_dead - EPS:
                ph = "ls" if self._ls_allowed(m.il_n[k], k) else "idle"
            elif ph == "dead_hs" and m.t - lg["t_phase"] >= self.t_dead - EPS:
                ph, self.pulsed_n[k], lg["t_on_start"] = "hs", True, m.t
            if ph == "ls" and not self._ls_allowed(m.il_n[k], k):
                ph = "idle"
            lg["phase"] = ph
        # One trigger, one pulse. Rotation alone shares nothing: every leg runs the same
        # on-time, so nothing restores an imbalance once it appears and the sharing mode
        # drifts until one leg carries most of the load. A multiphase controller closes
        # that loop from its per-phase current sense, so the pulse is offered to the leg
        # carrying the least current first; in balance that is the leg whose turn it is
        # anyway, so the rotation -- and with it the interleaving -- falls out of it.
        if not ovp and m.vfb + ramp < ref:
            order = sorted(range(self.n), key=lambda k: (m.il_n[k], (k - self.next_leg) % self.n))
            for k in order:
                lg = self.legs[k]
                if lg["phase"] not in ("ls", "idle"):
                    continue
                if lg["t_off_start"] >= 0 and m.t - lg["t_off_start"] < self.t_off_min - EPS:
                    continue
                if m.il_n[k] > self.i_valley:
                    self.valley_limited += 1
                    continue
                if lg["phase"] == "ls":
                    lg["phase"], lg["t_phase"] = "dead_hs", m.t
                else:
                    lg["phase"], self.pulsed_n[k], lg["t_on_start"] = "hs", True, m.t
                self.next_leg = (k + 1) % self.n
                break
        for k, lg in enumerate(self.legs):
            ph = lg["phase"]
            self.hs_n[k], self.ls_n[k] = ph == "hs", ph == "ls"
            if ph == "hs":
                self.next_t = min(self.next_t, lg["t_on_start"] + self._t_on(lg, m))
            elif ph in ("dead_ls", "dead_hs"):
                self.next_t = min(self.next_t, lg["t_phase"] + self.t_dead)
            elif lg["t_off_start"] >= 0 and m.t - lg["t_off_start"] < self.t_off_min:
                self.next_t = min(self.next_t, lg["t_off_start"] + self.t_off_min)


class _Compensator:
    """Continuous transfer function Gc(s) = num/den (descending powers of s),
    discretised by the bilinear transform at the simulation step."""

    def __init__(self, num, den, dt):
        from scipy.signal import cont2discrete, tf2ss
        a, b, c, d = tf2ss(num, den)
        ad, bd, cd, dd, _ = cont2discrete((a, b, c, d), dt, method="bilinear")
        self.ad, self.bd, self.cd, self.dd = ad, bd.ravel(), cd.ravel(), float(np.squeeze(dd))
        self.x = np.zeros(ad.shape[0])

    def step(self, e: float) -> float:
        y = float(self.cd @ self.x) + self.dd * e
        self.x = self.ad @ self.x + self.bd * e
        return y

    def reset(self):
        self.x[:] = 0.0


def type3(gain, wz1, wz2, wp1, wp2):
    """Type-III compensator Gc = gain (1+s/wz1)(1+s/wz2) / (s (1+s/wp1)(1+s/wp2))
    as (num, den)."""
    num = np.polymul([1 / wz1, 1], [1 / wz2, 1]) * gain
    den = np.polymul([1, 0], np.polymul([1 / wp1, 1], [1 / wp2, 1]))
    return num, den


def type2(gain, wz, wp):
    return np.array([gain / wz, gain]), np.polymul([1, 0], [1 / wp, 1])


class _PWM(_Base):
    """Fixed-frequency base. One voltage loop -- one compensator, one ``vc`` --
    drives every leg, and the legs' cycles are spread over the period, leg k
    starting k/(n fsw) after leg 0."""

    def __init__(self, common, fsw, num, den, t_dead, d_max, phases=1):
        super().__init__(common, phases)
        self.fsw, self.num, self.den, self.t_dead, self.d_max = fsw, num, den, t_dead, d_max
        self.comp = None
        self.t_comp = None
        self.dt_comp = None
        self.vc = 0.0
        self._reset_cycles(0.0)

    def _reset_cycles(self, t):
        """Leg k is k/n of the way into its cycle at ``t``, so leg 0's next cycle starts
        at t + 1/fsw and leg k's at t + (1 - k/n)/fsw: the legs fire 1/(n fsw) apart.
        Offsetting backwards rather than forwards means every leg is live from ``t``."""
        self.t_cycle = [t - k / (self.n * self.fsw) for k in range(self.n)]

    def _cycle(self, m, dt):
        """Per leg: (phase in 0..1, True on the step a new cycle begins). ``None``
        instead of a list when the controller is not switching at all."""
        if self.comp is None:
            self.comp, self.dt_comp = _Compensator(self.num, self.den, dt), dt
        self.next_t = math.inf
        if not self._supervise(m):
            self._gates_off()
            self.comp.reset()
            self._reset_cycles(m.t)
            self.t_comp = m.t
            return None
        # the compensator runs on its own regular clock (it was discretised at
        # dt), whatever extra steps the event scheduling inserts
        if self.t_comp is None:
            self.t_comp = m.t
        while m.t - self.t_comp >= self.dt_comp - EPS:
            self.vc = self.comp.step(self.vref_now - m.vfb)
            self.t_comp += self.dt_comp
        out = []
        for k in range(self.n):
            phase = (m.t - self.t_cycle[k]) * self.fsw
            if phase >= 1.0 - EPS * self.fsw:
                self.t_cycle[k] += max(math.floor(phase + EPS * self.fsw), 1) / self.fsw
                out.append((0.0, True))
            else:
                out.append((phase, False))
        return out

    def _schedule(self, m, edges):
        """``edges[k]``: leg k's within-cycle phases (0..1). The next step lands on the
        earliest of them, on the earliest cycle start, or on a leg's first cycle."""
        t_next = math.inf
        for k in range(self.n):
            t_next = min(t_next, self.t_cycle[k] + 1 / self.fsw)
            for e in edges[k]:
                te = self.t_cycle[k] + e / self.fsw
                if te > m.t + EPS:
                    t_next = min(t_next, te)
        self.next_t = t_next


class VoltageMode(_PWM):
    """Fixed-frequency voltage-mode PWM: duty = Vc / V_ramp (optionally with
    input feed-forward, V_ramp proportional to Vin), cycle-by-cycle peak
    current limit. Every leg is given the same duty, so the legs share only as
    well as their DC resistances match -- the known weakness of multiphase
    voltage mode, and here the legs are identical, so it will look better than a
    real board does."""

    def __init__(self, common: Common, *, fsw: float, comp: tuple, v_ramp: float,
                 i_peak_limit: float = math.inf, feedforward_vin: float | None = None,
                 t_dead: float = 10e-9, d_max: float = 0.95, phases: int = 1):
        super().__init__(common, fsw, comp[0], comp[1], t_dead, d_max, phases)
        self.v_ramp, self.i_peak, self.ff = v_ramp, i_peak_limit, feedforward_vin
        self.off_at = [None] * self.n

    def update(self, m: Meas, dt: float):
        r = self._cycle(m, dt)
        if r is None:
            return
        vr = self.v_ramp * (m.vin / self.ff if self.ff else 1.0)
        tol = EPS * self.fsw
        # analog trailing-edge PWM: the high side turns off when the ramp
        # crosses the compensator output (or at the peak-current limit) and
        # stays off for the rest of the cycle
        duty_now = min(max(self.vc / vr, 0.0), self.d_max)
        edges = []
        for k, (phase, new) in enumerate(r):
            if new:
                self.off_at[k] = None              # trailing edge not reached yet this cycle
            if self.off_at[k] is None and (phase >= duty_now - tol or m.il_n[k] >= self.i_peak):
                self.off_at[k] = phase
            on = self.off_at[k] is None
            if on and not self.hs_n[k]:
                self.pulsed_n[k] = True
            self.hs_n[k] = on
            off = self.off_at[k] if self.off_at[k] is not None else duty_now
            self.ls_n[k] = ((not on) and phase >= off + self.t_dead * self.fsw - tol
                            and phase < 1 - self.t_dead * self.fsw - tol
                            and self._ls_allowed(m.il_n[k], k))
            edges.append([duty_now, off + self.t_dead * self.fsw, 1 - self.t_dead * self.fsw])
        self._schedule(m, edges)


class PeakCurrentMode(_PWM):
    """Fixed-frequency peak current mode: the high side turns on each cycle and
    off when R_i * I_L + slope compensation reaches the compensator output.

    Multiphase shares current the way the real part does: one current command
    ``vc`` for every leg, each leg ending its pulse on its own sensed current, so
    legs that differ still end at the same peak.
    """

    def __init__(self, common: Common, *, fsw: float, comp: tuple, r_i: float, slope_v_per_s: float,
                 i_peak_limit: float = math.inf, t_dead: float = 10e-9, d_max: float = 0.95,
                 phases: int = 1):
        super().__init__(common, fsw, comp[0], comp[1], t_dead, d_max, phases)
        self.r_i, self.slope, self.i_peak = r_i, slope_v_per_s, i_peak_limit
        self.tripped = [False] * self.n

    def update(self, m: Meas, dt: float):
        r = self._cycle(m, dt)
        if r is None:
            return
        edges = []
        for k, (phase, new) in enumerate(r):
            if new:
                self.tripped[k] = False
            t_in = phase / self.fsw
            if self.hs_n[k] and (self.r_i * m.il_n[k] + self.slope * t_in >= self.vc
                                 or m.il_n[k] >= self.i_peak or phase >= self.d_max):
                self.tripped[k] = True
            on = not self.tripped[k] and phase < self.d_max
            if on and not self.hs_n[k]:
                self.pulsed_n[k] = True
            self.hs_n[k] = on
            self.ls_n[k] = (not on) and self._ls_allowed(m.il_n[k], k)
            edges.append([self.d_max])
        self._schedule(m, edges)


# ── simulation ─────────────────────────────────────────────────────────────

@dataclass
class Waves:
    t: np.ndarray
    vin: np.ndarray
    vout: np.ndarray
    vload: np.ndarray
    vfb: np.ndarray
    il: np.ndarray          # leg 0
    isrc: np.ndarray
    iload: np.ndarray
    vsw: np.ndarray         # leg 0
    hs_on_times: np.ndarray
    events: list
    dt: float
    il_n: np.ndarray | None = None      # (phases, samples)
    vsw_n: np.ndarray | None = None

    def __post_init__(self):
        if self.il_n is None:
            self.il_n = self.il[None, :]
        if self.vsw_n is None:
            self.vsw_n = self.vsw[None, :]

    @property
    def phases(self) -> int:
        return int(self.il_n.shape[0])

    @property
    def il_total(self) -> np.ndarray:
        return self.il_n.sum(axis=0)

    def window(self, t0, t1=None):
        t1 = self.t[-1] if t1 is None else t1
        return (self.t >= t0) & (self.t <= t1)


class Sim:
    """Switched simulation. ``vin``: source voltage function of time; ``en``:
    enable function of time (bool); ``inject``: series voltage between the
    sense point and the divider top, function of time.

    The phase count comes from the controller (``ctrl.n``) unless ``phases`` says
    otherwise. ``plant`` describes one leg: each leg gets its own inductor, DCR,
    switches and SW-path copper, and they share the input and output banks."""

    def __init__(self, plant: Plant, ctrl, *, vin, load: Load, en=None, inject=None,
                 dt: float | None = None, fsw_hint: float = 500e3, v0_out: float = 0.0,
                 v0_in: float | None = None, phases: int | None = None):
        self.p, self.c, self.load = plant, ctrl, load
        self.n = max(1, int(phases if phases is not None else getattr(ctrl, "n", 1)))
        self.vin_fn = vin if callable(vin) else constant(vin)
        self.en_fn = en or (lambda t: True)
        self.inj_fn = inject or (lambda t: 0.0)
        taus = [b.esr_ohm / b.count * b.c_at(0) for b in plant.cin + plant.cout]
        self.dt = dt or min(1 / fsw_hint / 300, 0.4 * min(taus))
        vi = self.vin_fn(0.0) if v0_in is None else v0_in
        self.t = 0.0
        # state: il per leg, isrc, vcin..., vcout...
        self.x = [0.0] * self.n + [0.0] + [vi] * len(plant.cin) + [v0_out] * len(plant.cout)
        self.idle = [True] * self.n    # that leg's inductor current clamped at zero (DCM)
        self.hs_times: list[float] = []
        # output capacitors' series inductance (ESL + mounting) in parallel; zero when
        # any bank has none, since that bank then shorts the others at the edge
        lc = [(b.esl_h + b.l_mount_h) / b.count for b in plant.cout]
        self.l_cout = 1 / sum(1 / l for l in lc) if lc and min(lc) > 0 else 0.0

    def _di_load(self, t: float) -> float:
        h = 1e-9
        return (self.load.i(t + h) - self.load.i(t - h)) / (2 * h)

    def snapshot(self):
        return copy.deepcopy(self)

    # node voltages from states and switch state
    def _nodes(self, x, t, hs_n, ls_n):
        p, n = self.p, self.n
        il_n, isrc = x[:n], x[n]
        il_tot = sum(il_n)
        nin = len(p.cin)
        vci, vco = x[n + 1:n + 1 + nin], x[n + 1 + nin:]
        load_i, load_g = self.load.i(t), self.load.g(t)
        # source: inductive (state) or, with no inductance, a Norton source
        gin = sum(b.g for b in p.cin)
        # every leg whose SW node sits at the VIN rail draws from the input node: its
        # high side is on, or its body diode is carrying reverse current
        i_draw = sum(il_n[k] for k in range(n)
                     if hs_n[k] or (not ls_n[k] and il_n[k] < 0 and not self.idle[k]))
        if p.src_l_h > 0:
            vin = (isrc - i_draw + sum(b.g * v for b, v in zip(p.cin, vci))) / gin
        else:
            gs = 1 / p.src_r_ohm
            vin = (self.vin_fn(t) * gs - i_draw + sum(b.g * v for b, v in zip(p.cin, vci))) / (gin + gs)
        gout = sum(b.g for b in p.cout)
        gl = load_g / (1 + load_g * (p.r_out_path + p.r_gnd_path)) if load_g else 0.0
        gl += 1 / (p.r_top + p.r_bot)              # the feedback divider loads the output too
        vout = (il_tot - load_i + sum(b.g * v for b, v in zip(p.cout, vco))) / (gout + gl)
        if load_i > 0 and vout < self.load.von:
            # a current-sinking load cannot pull its terminals below von (>= 0 V)
            load_i = 0.0
            vout = (il_tot + sum(b.g * v for b, v in zip(p.cout, vco))) / (gout + gl)
        if self.c.c.discharge_r and self.c.state == "off":
            gd = 1 / self.c.c.discharge_r
            vout = (il_tot - load_i + sum(b.g * v for b, v in zip(p.cout, vco))) / (gout + gl + gd)
            load_i += vout * gd                       # the discharge path, counted as load
        iload = load_i + vout * gl
        vsw_n = []
        for k in range(n):
            il = il_n[k]
            if hs_n[k]:
                vsw_n.append(vin - il * p.rds_hs)
            elif ls_n[k]:
                vsw_n.append(-il * p.rds_ls)
            elif self.idle[k]:
                vsw_n.append(vout)
            elif il > 0:
                vsw_n.append(-p.vf_body - il * p.r_body)
            else:
                vsw_n.append(vin + p.vf_body - il * p.r_body)
        # Lumped series inductance: the capacitor bank's node (ESR side) is ``vbank``; the
        # output pins sit L_cout * di_cap/dt above it, di_cap/dt = sum_k di_k/dt - di_load/dt.
        # Each leg's di/dt is itself a function of that vout, so solve for it:
        #   vout (1 + L_c S) = vbank + L_c (A - di_load)
        # with S = sum 1/L_k and A = sum (vsw_k - i_k R)/L_k over the conducting legs only.
        vbank, di_load = vout, self._di_load(t)
        if self.l_cout > 0:
            s_inv_l = a_term = 0.0
            for k in range(n):
                if hs_n[k] or ls_n[k] or not self.idle[k]:
                    lk = p.l_at(il_n[k])
                    s_inv_l += 1 / lk
                    a_term += (vsw_n[k] - il_n[k] * (p.dcr_ohm + p.r_sw_path)) / lk
            vout = (vbank + self.l_cout * (a_term - di_load)) / (1 + self.l_cout * s_inv_l)
        vsense = vout - iload * p.r_out_path - p.l_out_path * di_load      # load VOUT pad, vs IC ground
        vload = vsense - iload * p.r_gnd_path - p.l_gnd_path * di_load    # across the load
        return vin, vout, vload, vsw_n, iload, vci, vco, vbank, vsense

    def _deriv(self, x, t, hs_n, ls_n):
        p, n = self.p, self.n
        vin, vout, vload, vsw_n, iload, vci, vco, vbank, _ = self._nodes(x, t, hs_n, ls_n)
        d = [0.0 if (self.idle[k] and not hs_n[k] and not ls_n[k])
             else (vsw_n[k] - x[k] * (p.dcr_ohm + p.r_sw_path) - vout) / p.l_at(x[k])
             for k in range(n)]
        d.append((self.vin_fn(t) - x[n] * p.src_r_ohm - vin) / p.src_l_h if p.src_l_h > 0 else 0.0)
        d += [b.g * (vin - v) / b.c_at(v) for b, v in zip(p.cin, vci)]
        d += [b.g * (vbank - v) / b.c_at(v) for b, v in zip(p.cout, vco)]
        return d

    def _meas(self):
        hs_n, ls_n = self.c.hs_n, self.c.ls_n
        vin, vout, vload, vsw_n, iload, _, _, _, vsense = self._nodes(self.x, self.t, hs_n, ls_n)
        sense = vsense if self.p.sense_at_load else vout
        vfb = (sense + self.inj_fn(self.t)) * self.p.r_bot / (self.p.r_top + self.p.r_bot)
        il_n = tuple(self.x[:self.n])
        m = Meas(self.t, vin, vout, vload, vfb, il_n[0], bool(self.en_fn(self.t)),
                 il_n=il_n, il_total=float(sum(il_n)))
        return m, vsw_n, iload

    def run(self, t_end: float, record_every: int = 1) -> Waves:
        rec = {k: [] for k in ("t", "vin", "vout", "vload", "vfb", "il", "isrc", "iload", "vsw")}
        legs: list[list[float]] = []
        sws: list[list[float]] = []
        dt, n, nph = self.dt, 0, self.n
        hs_prev = self.c.hs_n[0]
        while self.t < t_end - dt / 2:
            m, vsw_n, iload = self._meas()
            self.c.update(m, dt)
            hs_n, ls_n = list(self.c.hs_n), list(self.c.ls_n)
            if hs_n[0] and not hs_prev:
                self.hs_times.append(self.t)
            hs_prev = hs_n[0]
            for k in range(nph):
                if hs_n[k] or ls_n[k]:
                    self.idle[k] = False
                elif not self.idle[k] and abs(self.x[k]) < 1e-12:
                    self.idle[k] = True
            if n % record_every == 0:
                for key, v in (("t", self.t), ("vin", m.vin), ("vout", m.vout), ("vload", m.vload),
                               ("vfb", m.vfb), ("il", self.x[0]), ("isrc", self.x[nph]),
                               ("iload", iload), ("vsw", vsw_n[0])):
                    rec[key].append(v)
                legs.append(list(self.x[:nph]))
                sws.append(list(vsw_n))
            x, t = self.x, self.t
            h = dt
            te = getattr(self.c, "next_t", math.inf)
            if t + 1e-3 * dt < te < t + dt:
                h = te - t                       # land exactly on the controller's next edge
            k1 = self._deriv(x, t, hs_n, ls_n)
            k2 = self._deriv([a + h / 2 * b for a, b in zip(x, k1)], t + h / 2, hs_n, ls_n)
            k3 = self._deriv([a + h / 2 * b for a, b in zip(x, k2)], t + h / 2, hs_n, ls_n)
            k4 = self._deriv([a + h * b for a, b in zip(x, k3)], t + h, hs_n, ls_n)
            xn = [a + h / 6 * (b1 + 2 * b2 + 2 * b3 + b4) for a, b1, b2, b3, b4 in zip(x, k1, k2, k3, k4)]
            # diode commutation: with both switches off that leg's current cannot reverse
            for k in range(nph):
                if not hs_n[k] and not ls_n[k] and not self.idle[k] and x[k] * xn[k] <= 0:
                    xn[k] = 0.0
                    self.idle[k] = True
            if self.p.src_l_h <= 0:
                xn[nph] = 0.0
            self.x, self.t = xn, t + h
            n += 1
        a = {k: np.asarray(v) for k, v in rec.items()}
        if self.p.src_l_h <= 0:
            a["isrc"] = (np.array([self.vin_fn(t) for t in a["t"]]) - a["vin"]) / self.p.src_r_ohm
        return Waves(a["t"], a["vin"], a["vout"], a["vload"], a["vfb"], a["il"], a["isrc"], a["iload"],
                     a["vsw"], np.asarray(self.hs_times), list(self.c.events), dt,
                     il_n=np.asarray(legs, dtype=float).T.reshape(nph, -1),
                     vsw_n=np.asarray(sws, dtype=float).T.reshape(nph, -1))


# ── analysis ───────────────────────────────────────────────────────────────

def snapshot(w: Waves, period: float, cycles: int | None = None) -> np.ndarray:
    """A steady run as rows (t, vin, vload, il, vsw, icin), time from zero: the input
    ``figures.ripple_figures`` draws. Keep the whole window that ``steady`` measured (the
    default) so the figures report the same values as the check; ``cycles`` keeps only
    the last few switching periods. ``il`` and ``vsw`` are leg 0's, as everywhere else.

    icin, the current into the input capacitors, is the source current less what the high
    sides draw from the VIN node: each leg's inductor current whenever its SW node sits at
    the VIN rail (the high side on, or its body diode carrying reverse current), as
    ``Sim._nodes`` solves it."""
    m = w.t >= (w.t[-1] - cycles * period if cycles else w.t[0])
    draw = sum(np.where(w.vsw_n[k] > w.vin / 2, w.il_n[k], 0.0) for k in range(w.phases))
    icin = w.isrc - draw
    return np.vstack([w.t[m] - w.t[m][0], w.vin[m], w.vload[m], w.il[m], w.vsw[m], icin[m]])


def cycle_average(w: Waves, x: np.ndarray, period: float) -> np.ndarray:
    """Moving average over one switching period (removes switching ripple);
    normalised at the ends so the edges are not pulled towards zero."""
    n = max(int(round(period / (w.t[1] - w.t[0]))), 1)
    k = np.ones(n)
    return np.convolve(x, k, mode="same") / np.convolve(np.ones_like(x), k, mode="same")


def steady(w: Waves, t0: float, t1: float | None = None) -> dict:
    """``il_*`` are leg 0's: ripple, peak and the DCM test are per-leg questions.
    ``il_total_*`` is what the output bank sees -- with interleaving its ripple is
    smaller than one leg's -- and ``il_spread`` is how unevenly the legs share, as a
    fraction of the mean leg current (0 when there is only one leg)."""
    m = w.window(t0, t1)
    hs = w.hs_on_times[(w.hs_on_times >= t0) & (w.hs_on_times <= (t1 or w.t[-1]))]
    span = (t1 or w.t[-1]) - t0
    legs = w.il_n[:, m]
    leg_avg = [float(x.mean()) for x in legs]
    total = legs.sum(axis=0)
    spread = ((max(leg_avg) - min(leg_avg)) / abs(sum(leg_avg) / len(leg_avg))
              if len(leg_avg) > 1 and sum(leg_avg) else 0.0)
    return {"vout_avg": float(w.vout[m].mean()), "vload_avg": float(w.vload[m].mean()),
            "vload_pp": float(np.ptp(w.vload[m])), "vout_pp": float(np.ptp(w.vout[m])),
            "il_pp": float(np.ptp(w.il[m])), "il_max": float(w.il[m].max()),
            "il_min": float(w.il[m].min()), "pulse_hz": len(hs) / span if span > 0 else 0.0,
            "iin_avg": float(w.isrc[m].mean()),
            "phases": w.phases, "il_phase_avg": leg_avg, "il_spread": spread,
            "il_total_avg": float(total.mean()), "il_total_pp": float(np.ptp(total))}


def transient(w: Waves, t_event: float, v_target: float | None, band: float, period: float,
              t_end: float | None = None) -> dict:
    """Excursion after an event: min and max of V_load (ripple included),
    settling time of the cycle-averaged V_load into ``v_target`` +/- ``band``
    (``v_target`` None: the average of the last 20 % of the window), and the
    damping ratio from the log decrement of successive peaks of the averaged
    error (peaks closer than two switching periods are merged)."""
    m = w.window(t_event, t_end)
    t, v = w.t[m], w.vload[m]
    va = cycle_average(w, w.vload, 3 * period)[m]
    if v_target is None:
        v_target = float(va[int(len(va) * 0.8):].mean())
    e = va - v_target
    idx = np.nonzero(np.abs(e) > band)[0]
    t_settle = float(t[idx[-1]] - t_event) if len(idx) else 0.0
    peaks, last = [], -math.inf
    for i in range(1, len(e) - 1):
        if (e[i] - e[i - 1]) * (e[i + 1] - e[i]) < 0 and abs(e[i]) > band / 4:
            if t[i] - last < 2 * period and peaks:
                if abs(e[i]) > abs(e[peaks[-1]]):
                    peaks[-1] = i
            else:
                peaks.append(i)
            last = t[i]
    # keep alternating-sign peaks only
    alt = [p for k_, p in enumerate(peaks) if k_ == 0 or np.sign(e[p]) != np.sign(e[peaks[k_ - 1]])]
    zeta = None
    if len(alt) >= 3:
        a1, a3 = abs(e[alt[0]]), abs(e[alt[2]])
        if a3 > 0 and a1 > a3:
            dec = math.log(a1 / a3)
            zeta = dec / math.sqrt(4 * math.pi ** 2 + dec ** 2)
    return {"v_target": v_target, "v_min": float(v.min()), "v_max": float(v.max()),
            "dip": float(v_target - v.min()), "overshoot": float(v.max() - v_target),
            "t_settle": t_settle, "settled": t_settle < (t[-1] - t_event) * 0.8,
            "zeta": zeta, "ringing_peaks": len(alt)}


def loop_gain(base: Sim, freqs, amplitude, *, settle_cycles: int = 12, measure_cycles: int = 8,
              min_time: float = 50e-6) -> list[dict]:
    """Loop gain by injection, as a bench analyser measures it: a series source
    between the sense point (y) and the divider top (x), V_x = V_y + v_inj.
    Returns T = -V_y/V_x per frequency (magnitude dB, phase deg), |V_x| and
    |V_y| in volts, the residual ripple and ``snr_ok`` (|V_x| >= residual ripple p-p). ``amplitude`` (V) may be a function of frequency: where |T|
    is large, |V_x| ~ v_inj/|T| must stay well above the switching ripple, so
    inject more at low frequency, exactly as on the bench. ``base`` must be at
    steady state; each frequency runs on a copy of it."""
    out = []
    for f in freqs:
        amp = amplitude(f) if callable(amplitude) else amplitude
        s = base.snapshot()
        t0 = s.t
        s.inj_fn = lambda t, f=f, t0=t0, a=amp: a * math.sin(2 * math.pi * f * (t - t0))
        t_settle = max(settle_cycles / f, min_time)
        t_meas = math.ceil(max(measure_cycles / f, min_time) * f) / f   # whole injection periods
        w = s.run(t0 + t_settle + t_meas)
        m = w.window(t0 + t_settle)
        tt = w.t[m]
        # x is the divider top (read back from V_fb), y the sense point it is fed from
        vx = w.vfb[m] * (s.p.r_top + s.p.r_bot) / s.p.r_bot
        vy = vx - amp * np.sin(2 * math.pi * f * (tt - t0))
        ph = np.exp(-2j * math.pi * f * (tt - t0))
        span = tt[-1] - tt[0]
        Y, X = 2 * np.trapezoid(vy * ph, tt) / span, 2 * np.trapezoid(vx * ph, tt) / span
        T = -Y / X
        ripple = float(np.ptp(vy - np.real(Y * np.conj(ph))))     # what is left after the injected tone
        out.append({"f": f, "mag_db": 20 * math.log10(abs(T)), "phase_deg": math.degrees(np.angle(T)),
                    "vx_amp": abs(X), "vy_amp": abs(Y), "inject_v": amp, "ripple_pp": ripple,
                    # validated against an analytic loop: with |V_x| below the residual
                    # ripple (p-p) errors reach several dB / ~20 deg; raise the injection there
                    "snr_ok": abs(X) >= ripple})
    return out


def margins(points: list[dict]) -> dict:
    """Crossover, phase margin and gain margin interpolated (log f) from
    loop_gain points. Phase is unwrapped upward from the lowest frequency, so
    PM = 180 + phase at the 0 dB crossing; GM = -|T| where the phase reaches -180.

    Points whose ``snr_ok`` is false are DROPPED. Below the crossover the loop gain is
    large, so the error signal the measurement reads is small, and where it falls under
    the switching ripple the phase it returns is noise -- on one design it ran
    -49, -172, +170, +178, -172 degrees over five neighbouring decade-spaced points.
    Unwrapping that invents a -180 crossing and with it a gain margin of tens of
    negative dB, from a loop whose phase above crossover rises monotonically away from
    -180 and whose true gain margin is infinite. Fewer than three usable points leaves
    nothing to interpolate, so everything is kept and the caller's own low-SNR warning
    stands.
    """
    usable = [p for p in points if p.get("snr_ok", True)]
    if len(usable) >= 3:
        points = usable
    pts = sorted(points, key=lambda p: p["f"])
    lf = np.log([p["f"] for p in pts])
    mag = np.array([p["mag_db"] for p in pts])
    ph = np.degrees(np.unwrap(np.radians([p["phase_deg"] for p in pts])))
    if ph[0] > 180:
        ph -= 360
    fc = pm = gm = f180 = None
    for i in range(len(pts) - 1):
        if fc is None and mag[i] >= 0 > mag[i + 1]:
            r = mag[i] / (mag[i] - mag[i + 1])
            fc = float(np.exp(lf[i] + r * (lf[i + 1] - lf[i])))
            pm = float(180 + ph[i] + r * (ph[i + 1] - ph[i]))
            pm = (pm + 180) % 360 - 180          # a margin is defined modulo 360 degrees
        if f180 is None and ph[i] > -180 >= ph[i + 1]:
            r = (ph[i] + 180) / (ph[i] - ph[i + 1])
            f180 = float(np.exp(lf[i] + r * (lf[i + 1] - lf[i])))
            gm = float(-(mag[i] + r * (mag[i + 1] - mag[i])))
    # A loop whose phase never reaches -180 above its crossover has no finite gain margin:
    # the gain can rise without the loop encircling the point, so the margin is unbounded,
    # not unknown. Reporting "no crossing" as unknown means an unconditionally stable
    # converter can never satisfy a gain-margin requirement. Say which it is, and over what
    # band it was shown, so the caller can tell "unbounded here" from "we did not look".
    gm_unbounded = None
    if fc is not None and gm is None:
        above = ph[np.exp(lf) > fc]
        gm_unbounded = bool(len(above)) and bool(np.all(above > -180))
    return {"fc_hz": fc, "phase_margin_deg": pm, "gain_margin_db": gm, "f180_hz": f180,
            "gain_margin_unbounded": gm_unbounded,
            "f_max_hz": float(np.exp(lf[-1])) if len(lf) else None}
