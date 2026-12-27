"""The contract between the ADS-independent core and an EDA backend.

The core (stage gates, part data, checks, reports) never talks to ADS directly. It asks a
backend for the design (components, nets, fingerprints) and for simulations, extractions and
layout work. Two backends implement this contract:

- ``backend.fake``: an in-memory design stored as JSON plus analytic results; runs anywhere,
  used by the tests and CI;
- ``backend.ads``: Keysight ADS 2027 through its Python APIs (``keysight.ads.de``, the circuit
  simulator, ``keysight.ads.dataset``); runs only under ADS's bundled Python.

A project folder names its backend in ``adsflow.json``::

    {"backend": "ads", "workspace": "buck_wrk", "library": "buck_lib", "cell": "buck"}
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

CONFIG = "adsflow.json"


@dataclass
class Pin:
    number: str
    name: str = ""
    net: str = ""


@dataclass
class Component:
    ref: str                                   # "U1", "L1"
    value: str = ""                            # "22uH", "LMR33620"
    fields: dict[str, str] = field(default_factory=dict)   # MPN, Manufacturer, LCSC, Rating, ...
    pins: list[Pin] = field(default_factory=list)
    model: str = ""                            # library:cell of the symbol or model
    # where the symbol sits on the sheet. A schematic is drawn to be read, and the reader's
    # help is the placement: a part put next to the parts it works with needs a short wire and
    # tells the story of the circuit. Left None, the backend falls back to a plain grid, which
    # is readable for a handful of parts and not much else.
    x: float | None = None
    y: float | None = None
    # None means "the flow decides": a two-terminal part with one end on ground is stood
    # upright with the ground at the bottom (core.orient), everything else is left alone.
    # A number here is the caller overriding that, and overrides it.
    angle: float | None = None


@dataclass
class Waveforms:
    """Named signals over a common time (or frequency) axis, from one simulation."""
    axis: list[float]
    signals: dict[str, list[float]]
    axis_name: str = "time"
    source: str = ""                           # what produced them: simulator, netlist, dataset path


# ── the board (stage 4) ──
# Lengths are millimetres throughout, the unit a fabricator quotes a stackup and a track width in.
# Conductor layers are named by the stackup ("top", "bottom", "in1"), never by the EDA tool's own
# layer names, so a trace means the same thing whichever backend draws it.

@dataclass
class StackLayer:
    """One layer of the fabricator's stackup, ordered top to bottom."""
    name: str                                  # "top", "core", "bottom"
    role: str                                  # "conductor" or "dielectric"
    thickness_mm: float
    material: str                              # a material the backend knows: "Copper", "FR_4"


@dataclass
class Stackup:
    layers: list[StackLayer]                   # top to bottom; conductors and dielectrics alternate
    source: str = ""                           # the fabricator document this came from

    def conductors(self) -> list[str]:
        return [l.name for l in self.layers if l.role == "conductor"]

    def check(self) -> None:
        roles = {l.role for l in self.layers}
        if not roles <= {"conductor", "dielectric"}:
            raise ValueError(f"a stackup layer is 'conductor' or 'dielectric', not {sorted(roles)}")
        names = [l.name for l in self.layers]
        if len(set(names)) != len(names):
            raise ValueError(f"the stackup repeats a layer name: {names}")
        if len(self.conductors()) < 1:
            raise ValueError("a stackup needs at least one conductor layer")
        for l in self.layers:
            if l.thickness_mm <= 0:
                raise ValueError(f"stackup layer {l.name}: thickness_mm must be positive")


@dataclass
class Placement:
    """Where one schematic component sits on the board."""
    ref: str
    x_mm: float
    y_mm: float
    angle: float = 0.0                         # degrees, anticlockwise
    side: str = "top"                          # "top" or "bottom"


@dataclass
class Trace:
    net: str
    layer: str                                 # a conductor layer name from the stackup
    points: list[tuple[float, float]]          # mm, at least two
    width_mm: float


@dataclass
class ViaPlacement:
    net: str
    x_mm: float
    y_mm: float
    drill_mm: float
    pad_mm: float


@dataclass
class Pour:
    """A filled copper area, usually a ground or power plane."""
    net: str
    layer: str
    outline: list[tuple[float, float]]         # mm, at least three points


@runtime_checkable
class Backend(Protocol):
    name: str
    project: Path

    # ── the design ──
    def has_schematic(self) -> bool: ...
    def schematic_fingerprint(self) -> str | None: ...
    def board_fingerprint(self) -> str | None: ...
    def board_laid_out(self) -> bool: ...
    def components(self) -> dict[str, Component]: ...
    def nets(self) -> dict[str, list[tuple[str, str]]]: ...      # net -> [(ref, pin)]

    # ── editing the schematic (stage 2) ──
    def build_schematic(self, components: list[Component], wires: list[tuple[str, str, str]]) -> dict: ...
    def set_fields(self, ref: str, fields: dict[str, str]) -> None: ...

    # ── the board (stage 4) ──
    def start_board(self, stackup: Stackup, outline: list[tuple[float, float]]) -> dict:
        """Create the board: its stackup (the substrate a stage 5 extraction reads) and its
        outline. Replaces any board already there."""
        ...

    def place(self, placements: list[Placement]) -> dict:
        """Put each component's footprint on the board. Reports refs with no footprint."""
        ...

    def add_copper(self, traces: list[Trace], vias: list[ViaPlacement], pours: list[Pour]) -> dict: ...

    def read_board(self) -> dict:
        """The board as the backend reads it: stackup, outline, placements and copper."""
        ...

    # ── simulation (stages 3 and 5) ──
    def transient(self, circuit, out_dir: Path) -> dict:
        """Run ``circuit`` (a ``core.circuit.Circuit``) and return {"time": array, node: array}.
        Raises ``core.circuit.SimulationUnavailable`` when this machine cannot simulate."""
        ...


def config(project: str | Path) -> dict:
    p = Path(project) / CONFIG
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def open_backend(project: str | Path) -> Backend:
    """The backend the project names in adsflow.json (ADS when it names none)."""
    kind = config(project).get("backend", "ads")
    if kind == "fake":
        from .fake import FakeBackend
        return FakeBackend(Path(project))
    if kind == "ads":
        from .ads.session import AdsBackend
        return AdsBackend(Path(project))
    raise ValueError(f"{project}: unknown backend {kind!r} in {CONFIG}")
