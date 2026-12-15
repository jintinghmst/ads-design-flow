"""The schematic as the check suites read it: components with parsed values and their pins'
nets, built from whatever the backend reads (ADS schematic, or the fake backend's JSON)."""
from __future__ import annotations

from dataclasses import dataclass, field

from .units import Value, default_unit_for, parse_value


@dataclass
class Component:
    ref: str
    value: str
    fields: dict[str, str]
    pins: dict[str, str] = field(default_factory=dict)  # pin number -> net name
    parsed: Value | None = None

    @property
    def dnp(self) -> bool:
        return bool(self.parsed and self.parsed.dnp) or self.fields.get("DNP", "").strip() not in ("", "0")


@dataclass
class Design:
    name: str                                            # where it came from, for sources
    components: dict[str, Component]
    nets: dict[str, list[tuple[str, str]]]               # net -> [(ref, pin)]

    def on_net(self, net: str, prefix: str | None = None) -> list[Component]:
        refs = {ref for ref, _ in self.nets.get(net, [])}
        return [self.components[r] for r in sorted(refs)
                if r in self.components and (prefix is None or r.startswith(prefix))]

    def between(self, net_a: str, net_b: str, prefix: str | None = None) -> list[Component]:
        """Two-terminal parts with one pin on each net (e.g. caps from VOUT to GND)."""
        out = []
        for c in self.components.values():
            if prefix and not c.ref.startswith(prefix):
                continue
            if len(c.pins) == 2 and set(c.pins.values()) == {net_a, net_b}:
                out.append(c)
        return sorted(out, key=lambda c: c.ref)


def load(backend, name: str = "schematic") -> Design:
    comps = {}
    for ref, c in backend.components().items():
        comps[ref] = Component(ref, c.value, dict(c.fields), {p.number: p.net for p in c.pins if p.net},
                               parse_value(c.value, default_unit_for(ref)) if c.value else None)
    return Design(name, comps, backend.nets())
