"""An in-memory backend: the design is a JSON file in the project, simulations are not run.

Used by the tests and CI so the stage gates, part data and reports can be exercised without
ADS. ``simulate`` returns waveforms registered in advance with ``register_result``; it never
pretends to be a simulator.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from pathlib import Path

from .api import CONFIG, Component, Pin, Waveforms

DESIGN = "fake_design.json"


class FakeBackend:
    name = "fake"

    def __init__(self, project: Path):
        self.project = Path(project)
        self._results: dict[str, Waveforms] = {}

    @classmethod
    def create(cls, project: str | Path) -> "FakeBackend":
        project = Path(project)
        project.mkdir(parents=True, exist_ok=True)
        (project / CONFIG).write_text(json.dumps({"backend": "fake"}), encoding="utf-8")
        return cls(project)

    # ── storage ──
    def _path(self, kind: str) -> Path:
        return self.project / ("fake_board.json" if kind == "board" else DESIGN)

    def _load(self, kind: str = "schematic") -> dict | None:
        p = self._path(kind)
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None

    def _save(self, data: dict, kind: str = "schematic") -> None:
        self._path(kind).write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")

    @staticmethod
    def _hash(p: Path) -> str | None:
        return hashlib.sha256(p.read_bytes()).hexdigest()[:12] if p.is_file() else None

    # ── the design ──
    def has_schematic(self) -> bool:
        return self._path("schematic").is_file()

    def schematic_fingerprint(self) -> str | None:
        return self._hash(self._path("schematic"))

    def board_fingerprint(self) -> str | None:
        return self._hash(self._path("board"))

    def board_laid_out(self) -> bool:
        board = self._load("board")
        return bool(board and board.get("footprints"))

    def components(self) -> dict[str, Component]:
        data = self._load() or {"components": []}
        out = {}
        for c in data["components"]:
            out[c["ref"]] = Component(c["ref"], c.get("value", ""), dict(c.get("fields", {})),
                                      [Pin(**p) for p in c.get("pins", [])], c.get("model", ""))
        return out

    def nets(self) -> dict[str, list[tuple[str, str]]]:
        nets: dict[str, list[tuple[str, str]]] = {}
        for c in self.components().values():
            for p in c.pins:
                if p.net:
                    nets.setdefault(p.net, []).append((c.ref, p.number))
        return nets

    # ── editing ──
    def build_schematic(self, components: list[Component], wires: list[tuple[str, str, str]]) -> dict:
        """``wires``: (ref, pin number, net). Replaces the stored schematic."""
        by_ref = {c.ref: c for c in components}
        for ref, pin, net in wires:
            if ref not in by_ref:
                raise ValueError(f"wire to unknown component {ref}")
            pins = {p.number: p for p in by_ref[ref].pins}
            pins.setdefault(pin, Pin(pin)).net = net
            by_ref[ref].pins = list(pins.values())
        self._save({"components": [asdict(c) for c in components]})
        return {"components": len(components), "nets": len(self.nets())}

    def set_fields(self, ref: str, fields: dict[str, str]) -> None:
        data = self._load()
        if not data:
            raise ValueError("no schematic yet")
        for c in data["components"]:
            if c["ref"] == ref:
                c.setdefault("fields", {}).update(fields)
                self._save(data)
                return
        raise ValueError(f"no component {ref}")

    def lay_out(self, footprints: dict[str, tuple[float, float]]) -> None:
        """Stand-in for stage 4: record footprint positions as the board."""
        self._save({"footprints": footprints}, "board")

    # ── simulation ──
    def register_result(self, analysis: str, waves: Waveforms) -> None:
        self._results[analysis] = waves

    def simulate(self, netlist: str, analysis: str, out_dir: Path) -> Waveforms:
        if analysis not in self._results:
            raise RuntimeError(f"the fake backend does not simulate; register a result for {analysis!r} first")
        return self._results[analysis]
