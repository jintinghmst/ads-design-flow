"""Where every number in the simulation model came from, and what it costs if it is wrong.

The rule this enforces: a value is either traced to a document -- a datasheet page, a
vendor model, a register setting -- or it is marked ASSUMED and carries the range it
could plausibly take. There is no third category. A number that merely looks reasonable
and sits in a dataclass default is the most dangerous kind, because it reads exactly like
a measured one: this project has already shipped an unsourced 2 milliohm ESR that belonged
to no part at all, and a 100 pF VIN-pin capacitance that turned a design into a failure.

An assumed value is not a defect. Modelling needs them. What is a defect is reporting a
single number that an assumption decides, so :func:`sweep_plan` gives each assumption a
range and the report shows the spread rather than the midpoint.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Provenance:
    """One value in the model, and its warrant."""
    name: str
    value: float
    unit: str
    source: str = ""                      # empty means assumed
    low: float | None = None              # plausible range, for an assumption
    high: float | None = None
    note: str = ""

    @property
    def assumed(self) -> bool:
        return not self.source.strip()

    @property
    def has_range(self) -> bool:
        return self.low is not None and self.high is not None

    def line(self) -> str:
        v = f"{self.value:.4g} {self.unit}".strip()
        if self.assumed:
            rng = (f"  range {self.low:.4g} to {self.high:.4g}" if self.has_range
                   else "  NO RANGE GIVEN")
            return f"{self.name:<22} {v:<16} ASSUMED{rng}   {self.note}"
        return f"{self.name:<22} {v:<16} {self.source[:88]}"


def from_design(d: dict, section: str, key: str, name: str, unit: str = "") -> Provenance | None:
    """Pull a value and its recorded source straight out of the design."""
    entry = ((d.get(section) or {}).get(key))
    if not isinstance(entry, dict) or entry.get("value") is None:
        return None
    return Provenance(name=name, value=float(entry["value"]),
                      unit=unit or (entry.get("unit") or ""),
                      source=entry.get("source") or "")


# The assumptions the simulation model rests on. Ranges are the span a reviewer should
# expect the true value to lie in, not error bars: they are there so a requirement decided
# by one of these is reported as a spread.
ASSUMPTIONS: list[Provenance] = [
    Provenance("c_sw_f", 1.2e-9, "F", low=0.8e-9, high=2.0e-9,
               note="MOSFET output capacitance; TDA21472 does not publish Coss"),
    Provenance("l_hot_h", 1.0e-9, "H", low=0.5e-9, high=2.0e-9,
               note="input-loop copper; needs layout extraction to settle"),
    Provenance("r_hot_ohm", 5.0e-3, "ohm", low=2.0e-3, high=20.0e-3,
               note="same loop at its ringing frequency, where skin effect dominates"),
    Provenance("r_out_path_ohm", 2.0e-4, "ohm", low=1.0e-4, high=1.0e-3,
               note="output copper to the load point"),
    Provenance("l_out_path_h", 3.0e-10, "H", low=1.0e-10, high=1.0e-9, note="same"),
    Provenance("r_gnd_path_ohm", 1.0e-4, "ohm", low=5.0e-5, high=5.0e-4,
               note="load ground return"),
    Provenance("l_gnd_path_h", 2.0e-10, "H", low=1.0e-10, high=1.0e-9, note="same"),
    Provenance("ton_scale", 1.124, "", low=1.0, high=1.25,
               note="calibration: the ideal on-time assumes no loss, so the loop runs fast"),
    Provenance("r_inj", 100e3, "ohm", low=50e3, high=200e3,
               note="ripple injection network; a modelling choice, not a part on the board"),
    Provenance("c_inj", 2.29e-9, "F", low=1.0e-9, high=5.0e-9, note="same"),
    Provenance("err_clamp", 0.01, "V", low=0.005, high=0.05,
               note="anti-windup band on the error the integrator sees"),
    Provenance("trim_clamp", 0.30, "V", low=0.1, high=0.5,
               note="authority of the DC trim"),
]

# Values the model uses that the design DOES record with a source. Listed so the audit
# shows coverage rather than only gaps, and so a later edit that drops one is visible.
SOURCED_KEYS = [
    ("ic", "rds_hs", "rds_hs_ohm", "ohm"),
    ("ic", "rds_ls", "rds_ls_ohm", "ohm"),
    ("ic", "t_rise", "edge_s (rise)", "s"),
    ("ic", "t_fall", "edge_s (fall)", "s"),
    ("ic", "t_on_min", "minimum on-time", "s"),
    ("ic", "t_off_min", "minimum off-time", "s"),
    ("ic", "t_ss", "soft-start time", "s"),
    ("ic", "ki", "DC-correction gain", "1/s"),
    ("ic", "vref_typ", "reference", "V"),
    ("ic", "sw_abs_max", "SW absolute maximum", "V"),
    ("ic", "sw_abs_min", "SW absolute minimum", "V"),
    ("ic", "vin_abs_max", "VIN absolute maximum", "V"),
    ("inductor", "dcr", "l_dcr_ohm", "ohm"),
    ("inductor", "isat", "inductor saturation", "A"),
]


def audit(d: dict) -> dict:
    """Every value the simulation model uses, split by whether it has a warrant."""
    sourced, missing = [], []
    for section, key, name, unit in SOURCED_KEYS:
        p = from_design(d, section, key, name, unit)
        if p is None:
            missing.append(f"{section}.{key} ({name})")
        elif p.assumed:
            missing.append(f"{section}.{key} ({name}) -- present but with no source")
        else:
            sourced.append(p)
    no_range = [a.name for a in ASSUMPTIONS if not a.has_range]
    return {"sourced": sourced, "assumed": list(ASSUMPTIONS),
            "expected_but_missing": missing,
            "assumptions_without_a_range": no_range,
            "counts": {"sourced": len(sourced), "assumed": len(ASSUMPTIONS)},
            # deliberately not "ok": the question is what a reader still has to take on
            # trust, and that is never zero
            "every_value_accounted_for": not missing and not no_range}


def sweep_plan(names: list[str] | None = None) -> list[tuple[str, list[float]]]:
    """For each assumption, the values to re-run at so a result is reported as a range."""
    out = []
    for a in ASSUMPTIONS:
        if names and a.name not in names:
            continue
        if a.has_range:
            out.append((a.name, [a.low, a.value, a.high]))
    return out


def report_lines(d: dict) -> list[str]:
    a = audit(d)
    out = [f"SOURCED ({a['counts']['sourced']}) -- traced to a document", ""]
    out += ["  " + p.line() for p in a["sourced"]]
    out += ["", f"ASSUMED ({a['counts']['assumed']}) -- no document; reported as a range", ""]
    out += ["  " + p.line() for p in a["assumed"]]
    if a["expected_but_missing"]:
        out += ["", "EXPECTED BUT ABSENT FROM THE DESIGN:", ""]
        out += [f"  {m}" for m in a["expected_but_missing"]]
    return out
