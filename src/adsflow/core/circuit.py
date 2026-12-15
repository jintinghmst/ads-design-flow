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
    """Current n1 -> n2 = V(n1, n2) * (g_off + clamp(V(ctrl) / v_full, 0, 1) / r_on)."""
    name: str
    n1: str
    n2: str
    ctrl: str
    r_on: float
    v_full: float = 5.0
    g_off: float = 1e-6


@dataclass
class Tran:
    step: float                        # output step
    stop: float
    max_step: float | None = None
    use_ic: bool = True                # start from the elements' initial conditions
    method: str = "gear"               # "gear" or "trap"
    max_order: int | None = None
    reltol: float = 1e-4


Element = R | L | C | VDC | VPulse | Diode | Switch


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
