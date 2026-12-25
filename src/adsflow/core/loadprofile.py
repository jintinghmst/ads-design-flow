"""The electronic load: one box of settings, turned into a current waveform.

A resistor is not a load. Its current follows whatever the output does, so a 2 A to 38 A
step through a resistor is really a step in CONDUCTANCE and the current sags with the
droop it is supposed to be provoking -- the measurement hides the thing it exists to find.
It also has no slew rate, so "2 A/us" cannot be expressed at all. This draws a current
instead, on a schedule.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import circuit as ck


@dataclass
class LoadProfile:
    """Every setting the load has, in one place.

    ``connect_s`` is when the load first appears at all: the output is brought up into no
    load and the load is applied once it has arrived, so start-up overshoot is a property
    of the loop rather than of a converter fighting 40 A from a dead start.
    """
    i_low: float = 2.0
    i_high: float = 38.0
    slew_a_per_s: float = 2e6          # 2 A/us
    connect_s: float = 200e-6          # load applied only after the output has started
    start_s: float = 400e-6            # first step up
    duration_s: float = 200e-6         # time held at i_high
    period_s: float = 500e-6           # step repeated this often
    repeats: int = 2

    @property
    def rise_s(self) -> float:
        return abs(self.i_high - self.i_low) / self.slew_a_per_s

    def points(self) -> list[tuple[float, float]]:
        """(second, ampere) pairs describing the whole run."""
        lo, hi, tr = self.i_low, self.i_high, self.rise_s
        pts = [(0.0, 0.0), (self.connect_s, 0.0),
               (self.connect_s + lo / self.slew_a_per_s, lo)]
        for k in range(max(0, self.repeats)):
            t0 = self.start_s + k * self.period_s
            pts += [(t0, lo), (t0 + tr, hi),
                    (t0 + tr + self.duration_s, hi),
                    (t0 + 2 * tr + self.duration_s, lo)]
        return pts

    def element(self, name: str, node: str, gnd: str = "0") -> ck.IPWL:
        return ck.IPWL(name, node, gnd, self.points())

    def settings_text(self) -> list[str]:
        """The box that goes on the sheet beside it."""
        return [
            "LOAD (controlled current source, not a resistor)",
            f"  low current      {self.i_low:g} A",
            f"  high current     {self.i_high:g} A",
            f"  slew rate        {self.slew_a_per_s / 1e6:g} A/us "
            f"({self.rise_s * 1e6:.1f} us for the full step)",
            f"  connected at     {self.connect_s * 1e6:g} us (after the output starts)",
            f"  first step at    {self.start_s * 1e6:g} us",
            f"  held high for    {self.duration_s * 1e6:g} us",
            f"  repeated every   {self.period_s * 1e6:g} us "
            f"({1 / self.period_s / 1e3:.1f} kHz), {self.repeats} times",
        ]
