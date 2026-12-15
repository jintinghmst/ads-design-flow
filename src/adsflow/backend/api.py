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


@dataclass
class Waveforms:
    """Named signals over a common time (or frequency) axis, from one simulation."""
    axis: list[float]
    signals: dict[str, list[float]]
    axis_name: str = "time"
    source: str = ""                           # what produced them: simulator, netlist, dataset path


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
