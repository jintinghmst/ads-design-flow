"""A constant-on-time modulator built from stock ADS parts, so the loop closes inside ADS.

GENERIC MODEL, NOT MP2888A. This reproduces the control LAW the MP2888A uses -- constant
on-time with input feed-forward, a trimming integrator and interleaved phases -- out of
parts Keysight ships. It is not the vendor's model and carries none of its digital
behaviour: no PMBus-set parameters, no telemetry, no internal compensation. Where a number
depends on the compensation, it is the Python converter model that is authoritative, not
this. What this buys is the thing fixed-duty pulses cannot give: start-up, load steps,
short circuit and interleaving under actual control, simulated in ADS.

Everything here is built from ``ads_behavioral:Comparator``, whose behaviour was measured
on ADS 2026 rather than assumed, because it is not what its name suggests:

* It is a WINDOW comparator. The output is 1 while ``Vlow < Vin < Vhigh`` and 0 outside,
  rising at Vlow going up, falling at Vhigh going up, and rising AGAIN at Vhigh coming
  down. Each edge lands within 0.2 mV of the value set.
* It therefore has no hysteresis, and cannot latch. A one-shot built by setting a flip-flop
  is not available; this one works by resetting a ramp instead.
* A one-sided threshold is ``hi`` placed far beyond anything the input reaches.
* A Schmitt trigger is the same part with its own output summed back into its input, which
  is what :func:`schmitt` is. Measured against the closed form it switched at 0.3307 V and
  0.2292 V where 0.3300 and 0.2300 were predicted.

Logic is done by summing into a resistive node and choosing the threshold: two 0/1 signals
averaged give 0, 0.5 or 1, so a threshold of 0.25 is OR and 0.75 is AND.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from . import circuit as ck

LOGIC_G = 1e3            # summing resistor; the comparator input draws nothing
PULLDOWN = 1e7           # keeps every logic node defined without loading it
BIG = 1000.0             # "no upper threshold": far beyond any node in this circuit


def declare(groups: dict | None, label: str, parts: list) -> None:
    """Record which drawn cluster each of ``parts`` belongs to, when the caller asked.

    A schematic reads as a circuit when the parts that work together sit together and
    whitespace falls between the groups, so the sheet needs to know the groups. They are
    recorded here, by the code that builds each group, and never recovered from the names
    afterwards: that was tried for the phase index and filed the gate parts wrongly.
    ``groups`` is None for a caller that does not draw, and nothing is recorded.
    """
    if groups is not None:
        for e in parts:
            groups[e.name] = label


@dataclass
class CotParams:
    """One phase's modulator.

    ``r_ramp``/``c_ramp`` set the on-time scale and ``v_th`` the on-time itself. The ramp
    charges from the input rail, so the on-time falls as the input rises -- which is the
    feed-forward that makes the switching frequency roughly constant -- and solving the
    exponential rather than pretending the ramp is linear is what keeps it accurate: at
    RC = 4 us the on-time tracked 1/Vin to within 1% of the closed form from 9.6 to 14.4 V,
    where treating the ramp as a straight line was out by 10%.
    """
    fsw: float
    vout: float
    vin_nom: float
    r_ramp: float = 4e3
    c_ramp: float = 1e-9
    # Measured reset-path delay: the simulated on-time came out this much SHORT of the
    # closed form at every input voltage, so the threshold is set for a slightly longer
    # ramp. It is a property of the parts, not of the design.
    reset_delay_s: float = 4.4e-9
    # Measured correction. The ideal on-time Vout/(Vin*Fs) assumes a lossless converter;
    # a real one needs a longer one for the same output, and constant-on-time turns that
    # shortfall into a switching frequency above the design's. Scaling the on-time by the
    # measured ratio brings the frequency back, and it has to be measured rather than
    # derived because it depends on every loss in the stage.
    ton_scale: float = 1.0

    @property
    def rc(self) -> float:
        return self.r_ramp * self.c_ramp

    def on_time(self, vin: float) -> float:
        """What constant-on-time control asks for at this input voltage."""
        return self.vout / (vin * self.fsw)

    @property
    def v_th(self) -> float:
        """Ramp threshold, solved from the exponential at the nominal input."""
        t = self.on_time(self.vin_nom) * self.ton_scale + self.reset_delay_s
        return self.vin_nom * (1 - math.exp(-t / self.rc))

    def on_time_modelled(self, vin: float) -> float:
        """What this modulator will actually produce, for comparison with ``on_time``."""
        if self.v_th >= vin:
            return float("inf")
        return (-self.rc * math.log(1 - self.v_th / vin) - self.reset_delay_s) / self.ton_scale


def threshold(name: str, n_in: str, n_out: str, level: float, groups: dict | None = None) -> list:
    """``n_out`` is 1 while V(``n_in``) is above ``level``."""
    parts = [ck.Comparator(name, n_in, n_out, level, BIG),
             ck.R(f"R{name}", n_out, "0", PULLDOWN)]
    declare(groups, f"threshold {name}", parts)
    return parts


def below(name: str, n_in: str, n_out: str, level: float, groups: dict | None = None) -> list:
    """``n_out`` is 1 while V(``n_in``) is below ``level``."""
    parts = [ck.Comparator(name, n_in, n_out, -BIG, level),
             ck.R(f"R{name}", n_out, "0", PULLDOWN)]
    declare(groups, f"below {name}", parts)
    return parts


def gate(name: str, a: str, b: str, n_out: str, op: str, groups: dict | None = None) -> list:
    """Two 0/1 signals averaged into one node: 0.25 reads it as OR, 0.75 as AND."""
    level = {"or": 0.25, "and": 0.75}[op]
    parts = [ck.R(f"R{name}A", a, f"s{name}", LOGIC_G),
             ck.R(f"R{name}B", b, f"s{name}", LOGIC_G),
             ck.R(f"R{name}G", f"s{name}", "0", PULLDOWN)] + \
        threshold(name, f"s{name}", n_out, level)
    declare(groups, f"gate {name}", parts)         # the threshold is part of the gate
    return parts


def schmitt(name: str, n_in: str, n_out: str, level: float,
            r_in: float = 1e3, r_fb: float = 10e3, groups: dict | None = None) -> list:
    """A latching comparator: rises at ``level*(1+r_in/r_fb)``, falls ``r_in/r_fb`` below it.

    The window comparator has no memory of its own. Summing its output back into its input
    gives it some: once the output is high it holds its own input up, so the input has to
    fall further to let go.
    """
    s = f"s{name}"
    parts = [ck.R(f"R{name}I", n_in, s, r_in),
             ck.R(f"R{name}F", n_out, s, r_fb),
             ck.C(f"C{name}", s, "0", 1e-12)] + threshold(name, s, n_out, level)
    declare(groups, f"schmitt {name}", parts)
    return parts


def one_shot(name: str, vin_node: str, fire: str, pwm: str, p: CotParams,
             groups: dict | None = None) -> list:
    """``pwm`` goes high when ``fire`` does and stays high for one on-time.

    There is no flip-flop in it. ``pwm`` is held up by its own feedback through the OR, and
    let go when the ramp passes its threshold; the ramp is held at zero whenever ``pwm`` is
    low, so the next trigger starts it from the same place. Resetting a ramp this way is
    what the parts allow -- an earlier version that let the reset follow the comparator
    directly chattered 568 times in 5 us, because nothing held the reset on long enough to
    empty the ramp.
    """
    m, ok, npwm, ramp = f"m{name}", f"ok{name}", f"n{name}", f"ramp{name}"
    charge = [ck.R(f"RR{name}", vin_node, ramp, p.r_ramp),   # charges from the input rail
              ck.C(f"CR{name}", ramp, "0", p.c_ramp, ic_v=0.0)]
    reset = [ck.Switch(f"SD{name}", ramp, "0", npwm, 1.0)]   # empty it between pulses
    declare(groups, f"ramp {name}", charge + reset)
    return (
        gate(f"M{name}", fire, pwm, m, "or", groups)   # set, or keep what is already set
        + gate(f"P{name}", m, ok, pwm, "and", groups)  # ... for as long as the ramp allows
        + charge
        + below(f"K{name}", ramp, ok, p.v_th, groups)
        + below(f"N{name}", pwm, npwm, 0.5, groups)
        + reset
    )


def dead_time(name: str, pwm: str, gh: str, gl: str, dead_s: float,
              groups: dict | None = None) -> list:
    """Split one PWM into two gate signals that are never both high.

    The standard non-overlap: each gate is its own demand ANDed with a delayed copy of
    itself, so it rises ``dead_s`` late and falls at once. Falling immediately is the part
    that matters -- a gate that lingered on its way down would overlap the other side's
    rise, which is exactly the shoot-through the open-loop testbench had, at 929 A a cycle.

    The delays are transmission-line delays and want terminating, or they reflect.
    """
    npwm, hd, ld = f"nd{name}", f"hd{name}", f"ld{name}"
    delays = [ck.Delay(f"DH{name}", pwm, hd, dead_s), ck.R(f"RDH{name}", hd, "0", 50.0),
              ck.Delay(f"DL{name}", npwm, ld, dead_s), ck.R(f"RDL{name}", ld, "0", 50.0)]
    declare(groups, f"delay {name}", delays)
    return (
        below(f"ND{name}", pwm, npwm, 0.5, groups)
        + delays
        + gate(f"GH{name}", pwm, hd, gh, "and", groups)
        + gate(f"GL{name}", npwm, ld, gl, "and", groups)
    )


def gate_drive(name: str, logic: str, gate: str, edge_s: float,
               r_drive: float = 2.0, groups: dict | None = None) -> list:
    """Give a logic edge the finite speed a real gate has.

    The modulator's logic switches in about a nanosecond, but the switch model's loss was
    validated against the datasheet with a gate that takes ``edge_s`` to cross. Driving it
    from logic directly would hand back switching loss that the part really pays. A real
    driver is a resistance into the gate's own capacitance, so that is what this is; the
    edge is then exponential rather than a straight line, and 10-90% of an exponential is
    2.197 time constants.

    The resulting gate does not reach zero the instant it is released, so some overlap is
    possible in a way a linear ramp would not allow. That is a property of real gate drive,
    not of this model, and what it costs is measured rather than assumed.
    """
    tau = edge_s / 2.197
    parts = [ck.R(f"RG{name}", logic, gate, r_drive),
             ck.C(f"CG{name}", gate, "0", tau / r_drive, ic_v=0.0)]
    declare(groups, f"gate drive {name}", parts)
    return parts


@dataclass
class LoopParams:
    """The feedback around one phase.

    ``r_inj``/``c_inj`` are the ripple injection network. Constant-on-time needs a ramp at
    the comparator that is comfortably larger than the output's own ripple, or it fires on
    noise; this makes one by feeding the switch node's square wave through an RC, which is
    what a real COT design does.

    ``trim_clamp`` is deliberately wide. The feedback node sits at the average of the
    switch node and the trim, so a millivolt of trim moves the regulated output by two,
    and the offset it has to cancel is the gap between the ripple's valley -- which is
    what the comparator actually regulates -- and its mean. At 50 mV the trim saturated
    and the output sat 140 mV low; at 300 mV it reaches the set point.

    ``err_clamp`` is the anti-windup, and it goes in FRONT of the integrator. Start-up
    begins a whole volt from the set point, and an integrator allowed to see that error
    charges to somewhere it takes milliseconds to come back from: the first attempt put
    the output at 4.7 V and left it there.
    """
    vref: float
    r_inj: float = 100e3
    c_inj: float = 2.29e-9
    gain_ac: float = 5e4
    gain_dc: float = 100.0
    err_clamp: float = 0.01
    trim_clamp: float = 0.30
    dead_s: float = 15e-9
    edge_s: float = 10e-9


def feedback(name: str, sw: str, vout: str, fire: str, lp: LoopParams,
             groups: dict | None = None) -> list:
    """Ripple injection, the trimming integrator, and the comparator that fires the on-time.

    The trim is injected into the feedback node as a CURRENT, through its own resistor,
    rather than summed off it. The node has no DC path of its own -- the injection
    capacitor blocks and the comparator draws nothing -- so it floats to the switch node's
    average, which in a buck is the output. Tapping it with a summing resistor destroys
    exactly that, and the loop regulated to five volts instead of one.
    """
    inj, trim, raw, err, ecl = f"inj{name}", f"trim{name}", f"raw{name}", f"err{name}", f"ecl{name}"
    injection = [
        ck.R(f"RI{name}", sw, inj, lp.r_inj),
        ck.R(f"RT{name}", trim, inj, lp.r_inj),
        ck.C(f"CI{name}", inj, vout, lp.c_inj, ic_v=0.0),
    ]
    error = [
        ck.VDC(f"VN{name}", f"neg{name}", "0", -lp.vref),
        ck.R(f"RA{name}", vout, err, 10e3), ck.R(f"RB{name}", f"neg{name}", err, 10e3),
        ck.R(f"RG{name}", err, "0", PULLDOWN),
        ck.Limiter(f"LE{name}", err, ecl, -lp.err_clamp, lp.err_clamp),
        ck.R(f"RE{name}", ecl, "0", 1e6),
    ]
    trimmer = [
        ck.Integrator(f"IT{name}", ecl, raw, lp.gain_ac, lp.gain_dc),
        ck.R(f"RR{name}", raw, "0", 1e6),
        ck.Limiter(f"LT{name}", raw, trim, -lp.trim_clamp, lp.trim_clamp),
    ]
    declare(groups, f"ripple injection {name}".strip(), injection)
    declare(groups, f"error amplifier {name}".strip(), error)
    declare(groups, f"trim integrator {name}".strip(), trimmer)
    return (injection + error + trimmer
            + below(f"CE{name}", inj, fire, lp.vref / 2, groups))   # a half-sum node, half the level


def rotate(name: str, fire: str, lx_a: str, lx_b: str, fire_a: str, fire_b: str,
           tau_s: float = 25e-6, r_in: float = 1e3, r_fb: float = 1e6,
           groups: dict | None = None) -> list:
    """Send each on-time pulse to whichever phase is carrying less current.

    This is what a multiphase controller actually does, and it is not the same as firing
    the phases a fixed half-period apart. Sun, Qiu, Xu and Lee (APEC 2006) show why it
    matters: the phases share one control voltage, and when the load repeats near the
    switching frequency they sample the ripple on it at different instants, so each gets a
    different current reference and they beat against each other. A fixed delay forces
    interleaving and cannot express that mechanism at all -- which is why the beat test
    run against it showed the same envelope at every load frequency, when a real beat
    varies sharply with |fs - fLoad|.

    The comparison is made on the AVERAGE current, not the instantaneous one. Two phases
    half a period apart differ by the whole ripple at every moment -- about 16 mV across
    the inductors' DCR here -- so comparing instantaneously would just track the ripple and
    alternate every cycle regardless of who is carrying more. The low pass runs at about
    ten switching periods, which is the separation a current-sharing loop normally has
    from the switching it is arbitrating.

    Both phases' currents are read as the drop across their own DCR against a common
    output node, so the difference of the two ``lx`` nodes IS the difference of the
    currents; no scaling is needed to compare them.

    MEASURED, AND NOT YET GOOD ENOUGH. Routing every pulse to whichever phase the filter
    says is behind is bang-bang control: one leg takes every on-time until it overtakes,
    then the other does. Against the fixed delay's 0.3 to 1.5% sharing this gave 55 to
    80%, with the phase currents swinging about 80 A around a 10 A mean and the switching
    no longer periodic. The filter is the problem in both directions -- fast enough to
    track and it follows the ripple, slow enough to ignore the ripple and it hands over
    far too late. A real controller compares each phase against a shared current
    reference every pulse rather than choosing a winner; that is the shape this needs,
    and it is why ``SheetDesign.rotate`` defaults to False.
    """
    d, f, sel, nsel = f"d{name}", f"f{name}", f"sel{name}", f"ns{name}"
    r_filt = 10e3
    # difference of the two phase currents, sensed without loading either
    sense = [ck.SDD2(f"XD{name}", lx_a, lx_b, d, "0", "0", "-_v1/1e3"),
             ck.R(f"RD{name}", d, "0", 1e3),
             ck.R(f"RF{name}", d, f, r_filt),
             ck.C(f"CF{name}", f, "0", tau_s / r_filt, ic_v=0.0)]
    declare(groups, f"current sense {name}", sense)
    return (
        sense
        # which phase is ahead, with enough hysteresis not to chatter on the residue
        + schmitt(f"S{name}", f, sel, 0.0, r_in=r_in, r_fb=r_fb, groups=groups)
        + below(f"N{name}", sel, nsel, 0.5, groups)
        # the pulse goes to the one that is behind
        + gate(f"A{name}", fire, nsel, fire_a, "and", groups)
        + gate(f"B{name}", fire, sel, fire_b, "and", groups)
    )
