"""A simulator-neutral circuit: what a testbench means, not how a simulator spells it.

The check suites build their test circuits here; a backend renders them in its simulator's
netlist language (``backend.ads.netlist`` for ADS) and returns the node voltages as
``Waveforms``. Node "0" is ground.

Elements cover what the standard suites need: R, L, C (with initial conditions), DC and pulse
voltage sources, diodes, and a gate-controlled switch (a conductance that ramps from ``g_off``
to ``1/r_on`` as its control voltage rises from 0 to ``v_full``).
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class R:
    name: str
    n1: str
    n2: str
    ohm: float


@dataclass
class L:
    name: str
    n1: str
    n2: str
    henry: float
    ic_a: float | None = None          # initial current, n1 -> n2


@dataclass
class C:
    name: str
    n1: str
    n2: str
    farad: float
    ic_v: float | None = None          # initial voltage, n1 - n2


@dataclass
class VDC:
    name: str
    n1: str
    n2: str
    volt: float


@dataclass
class VPulse:
    name: str
    n1: str
    n2: str
    low: float
    high: float
    delay: float
    rise: float
    fall: float
    width: float                       # time at ``high`` between the edges
    period: float


@dataclass
class DiodeModel:
    name: str
    i_s: float                         # saturation current, A
    n: float                           # emission coefficient
    r_s: float                         # series resistance, ohm


@dataclass
class Diode:
    name: str
    anode: str
    cathode: str
    model: str


@dataclass
class Switch:
    """Current n1 -> n2 = V(n1,n2) * (g_off + clamp((V(ctrl)-v_th)/(v_full-v_th), 0, 1)/r_on).

    ``v_th`` is the gate threshold: below it the switch carries nothing but ``g_off``. It
    defaults to zero, which is the original straight ramp from zero volts, and that is
    harmless only while the gate is driven by an ideal linear source. Drive the same switch
    from a real gate driver -- a resistance into the gate capacitance, so an exponential
    edge with a tail -- and a threshold of zero means the tail still conducts: at 3.7% of
    full drive a 2.57 milliohm switch is still 69 milliohms, which across 12 V with the
    other side already on is 326 A of shoot-through and 19 W a phase. A real MOSFET is
    simply off down there, so the model needs to be too.
    """
    name: str
    n1: str
    n2: str
    ctrl: str
    r_on: float
    v_full: float = 5.0
    g_off: float = 1e-6
    v_th: float = 0.0


@dataclass
class Tran:
    step: float                        # output step
    stop: float
    max_step: float | None = None
    use_ic: bool = True                # start from the elements' initial conditions
    method: str = "gear"               # "gear" or "trap"
    max_order: int | None = None
    reltol: float = 1e-4


@dataclass
class Comparator:
    """ADS ads_behavioral:Comparator -- a WINDOW comparator, not a Schmitt trigger.

    Output is 1 while ``lo < V(n_in) < hi`` and 0 outside, with no hysteresis in either
    direction: measured on ADS 2026 it rises at lo going up, falls at hi going up, and
    rises again at hi coming down, each within 0.2 mV of the value set. Two consequences
    decide how a control loop is built from it. A one-sided threshold is `hi` placed far
    beyond anything the input reaches. And it cannot latch -- so an on-time is generated
    by resetting a ramp, not by setting a flip-flop.
    """
    name: str
    n_in: str
    n_out: str
    lo: float
    hi: float


@dataclass
class Integrator:
    """ADS ads_behavioral:IntegratorSML. Two pins, in then out.

    Measured on ADS 2026: a 0.1 V step with ``gain_ac`` 1000 ramped the output at 200 V/s,
    so the output rate is about ``2 * gain_ac`` volts per second per volt in. ``gain_dc``
    bounds the DC gain, which is what stops a pure integrator winding up for ever.
    """
    name: str
    n_in: str
    n_out: str
    gain_ac: float
    gain_dc: float
    r_ref: float = 50.0


@dataclass
class Delay:
    """ADS ads_behavioral:TimeDelay. Two pins, in then out.

    Measured on ADS 2026: 2 us asked gave 1.9935 us. It is a transmission-line delay, so
    the output wants terminating in ``z_ref`` or it reflects.
    """
    name: str
    n_in: str
    n_out: str
    delay: float
    z_ref: float = 50.0


@dataclass
class Limiter:
    """ADS ads_behavioral:LimiterSML. Two pins, in then out.

    Measured on ADS 2026: unity slope inside the band and a hard stop at 0.0501 V for a
    0.05 V clamp. Placed in FRONT of an integrator it is anti-windup -- the integrator
    never sees an error bigger than the band, so a start-up that begins a whole volt away
    from the set point cannot charge it to somewhere it takes milliseconds to come back
    from.
    """
    name: str
    n_in: str
    n_out: str
    v_min: float
    v_max: float
    gain: float = 1.0
    r_out: float = 50.0


@dataclass
class IPWL:
    """ADS ads_sources:ItPWL -- a current drawn from n1 to n2, piecewise linear in time.

    This is the electronic load. A resistor cannot be a load step: its current follows
    whatever the output does, so it hides exactly the droop and recovery a load step is
    meant to expose, and it cannot be given a slew rate at all. ``points`` is the whole
    profile -- when it steps, how fast, how long it holds and how often it repeats -- as
    (second, ampere) pairs.
    """
    name: str
    n1: str
    n2: str
    points: list[tuple[float, float]]


@dataclass
class SDD2:
    """A two-port symbolically defined device with equations given directly.

    ``Switch`` is this with one particular pair of equations baked in. Current sharing
    needs a different pair -- a high-impedance sense across two nodes, driving a current
    that represents their difference -- and there is no passive way to subtract two node
    voltages, so it has to be an SDD.

    Port 1 spans ``n1``-``n2`` and port 2 spans ``n3``-``n4``; ``_v1`` and ``_v2`` are
    those port voltages. Each equation gives the current INTO its port.
    """
    name: str
    n1: str
    n2: str
    n3: str
    n4: str
    eq1: str
    eq2: str


Element = (R | L | C | VDC | VPulse | Diode | Switch | Comparator | Integrator | Delay
           | Limiter | IPWL | SDD2)


# the fields an element names its nodes by; a switch's control return is implicit ground
NODE_FIELDS = ("n1", "n2", "n3", "n4", "ctrl", "anode", "cathode", "n_in", "n_out")


def nodes_of(e) -> dict[str, str]:
    """Every node an element connects to, by the field that names it."""
    return {f: getattr(e, f) for f in NODE_FIELDS if isinstance(getattr(e, f, None), str)}


@dataclass
class Circuit:
    title: str
    elements: list = field(default_factory=list)
    models: list[DiodeModel] = field(default_factory=list)
    tran: Tran | None = None

    def add(self, *els) -> "Circuit":
        self.elements.extend(els)
        return self

    def nodes(self) -> list[str]:
        seen: dict[str, None] = {}
        for e in self.elements:
            for attr in ("n1", "n2", "anode", "cathode", "ctrl"):
                n = getattr(e, attr, None)
                if n is not None and n != "0":
                    seen.setdefault(n)
        return list(seen)

    def check(self) -> None:
        """Refuse a circuit a simulator would reject: duplicate names, unknown diode models,
        no analysis."""
        names = [e.name for e in self.elements]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            raise ValueError(f"{self.title}: duplicate element names {dup}")
        known = {m.name for m in self.models}
        bad = sorted({e.model for e in self.elements if isinstance(e, Diode) and e.model not in known})
        if bad:
            raise ValueError(f"{self.title}: diode models not defined: {bad}")
        if self.tran is None:
            raise ValueError(f"{self.title}: no analysis")


class SimulationUnavailable(RuntimeError):
    """The backend cannot run this circuit (no simulator or licence on this machine)."""
