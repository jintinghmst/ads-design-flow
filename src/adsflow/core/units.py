"""Parse component value strings (schematic values, part fields) into numbers.

Values are free text: ``"4.7uF 50V"``, ``"100k 0.1%"``, ``"2.2 DNP"``,
``"6.8uH"``, ``"470pF DNP"``. ``parse_value`` returns the primary quantity in
SI units plus whatever ratings and flags the string also carries.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_PREFIX = {
    "p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3,
    "": 1.0, "k": 1e3, "K": 1e3, "M": 1e6, "meg": 1e6, "G": 1e9,
}
# "4.7uF", "100k", "2.2", "4k7", "0R1", "6.8uH", "1M"
_NUMBER = re.compile(
    r"^(?P<a>\d+(?:\.\d+)?)(?P<p>meg|[pnuµμmkKMG]?)(?P<b>\d*)(?P<unit>[FHΩRrVAW]?|ohm|Ohm)?$"
)


@dataclass
class Value:
    raw: str
    value: float | None
    unit: str | None
    voltage_rating: float | None = None
    tolerance_pct: float | None = None
    dnp: bool = False
    extra: list[str] = field(default_factory=list)


def _number(token: str) -> tuple[float, str | None] | None:
    m = _NUMBER.match(token)
    if not m:
        return None
    a, p, b, unit = m.group("a"), m.group("p"), m.group("b"), m.group("unit") or None
    if b:  # "4k7" style: the prefix is the decimal point
        if "." in a:
            return None
        a = f"{a}.{b}"
    if unit in ("R", "r") and p == "" and not b:
        unit = "Ω"
    if unit in ("ohm", "Ohm"):
        unit = "Ω"
    return float(a) * _PREFIX[p], unit


# A unit on its own, carrying an optional SI prefix: the "uF" of "22 uF".
_UNIT_ONLY = re.compile(r"^(?P<p>meg|[pnuµμmkKMG]?)(?P<unit>[FHΩRrVAWs]|ohm|Ohm)$")


def _unit_token(token: str) -> tuple[float, str] | None:
    """``("uF")`` -> ``(1e-6, "F")``. A value written with a space between the number and its
    unit -- "22 uF", which is how ADS itself writes one and how a person types one -- arrives
    as two tokens, and the prefix is in the second. Read on its own the number is 22 farads,
    a million times the part, and the simulator says only that the capacitor is "unusually
    large"."""
    m = _UNIT_ONLY.match(token)
    if not m:
        return None
    unit = m.group("unit")
    if unit in ("R", "r", "ohm", "Ohm"):
        unit = "Ω"
    return _PREFIX[m.group("p")], unit


def parse_value(raw: str, default_unit: str | None = None) -> Value:
    """Parse ``raw``; ``default_unit`` names the unit when the string omits it."""
    out = Value(raw=raw, value=None, unit=None)
    explicit_unit = False
    for tok in raw.replace(",", " ").split():
        up = tok.upper()
        # A unit waiting for its number is read as a unit first. "NF" is both nanofarad and
        # "not fitted"; after a bare number it is the unit, and a part marked not-fitted is
        # written after its value ("470pF DNP"), where the unit is already settled.
        scaled = _unit_token(tok)
        if scaled is not None and out.value is not None and not explicit_unit:
            out.value *= scaled[0]
            out.unit = scaled[1]
            explicit_unit = True
            continue
        if up in ("DNP", "DNI", "NC", "NF"):
            out.dnp = True
            continue
        if tok.endswith("%"):
            try:
                out.tolerance_pct = float(tok[:-1])
                continue
            except ValueError:
                pass
        if tok[-1:] in ("V", "v") and out.value is not None:
            num = _number(tok[:-1])
            if num:
                out.voltage_rating = num[0]
                continue
        num = _number(tok)
        if num and out.value is None:
            out.value, out.unit = num[0], num[1] or default_unit
            explicit_unit = num[1] is not None
            continue
        out.extra.append(tok)
    return out


def default_unit_for(reference: str) -> str | None:
    """Unit implied by a reference prefix (R -> Ω, C -> F, L -> H)."""
    prefix = re.match(r"[A-Za-z]+", reference)
    return {"R": "Ω", "C": "F", "L": "H"}.get(prefix.group(0).upper() if prefix else "")
