"""The ADS backend (server side). Anything that needs Keysight's API runs in ``worker.py`` under
ADS's bundled Python; this side only finds ADS, sends requests and reads files.

Fingerprints and "is there a schematic / a layout" are read from the workspace on disk (the
OpenAccess view folders), so the stage gates work on any machine, with or without a licence.

``adsflow.json`` for an ADS project::

    {"backend": "ads", "workspace": "buck_wrk", "library": "buck_lib", "cell": "buck"}

``workspace`` is relative to the project folder unless absolute.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
from dataclasses import asdict
from pathlib import Path

from ...core import circuit as ck
from ...core import arrangement, orient, pinout
from ..api import Component, Pin, Placement, Pour, Stackup, Trace, ViaPlacement, config
from .components import COMPONENTS, UNITS
from .worker import tree_hash

AUTO_NET = re.compile(r"^N__\d+$")      # the name ADS gives a net no wire label has named

MARK = "@@ADSFLOW@@"
BOARD = "board.json"            # the stackup and outline the board was started with


def hpeesof_dir() -> Path | None:
    d = os.environ.get("HPEESOF_DIR")
    return Path(d) if d and Path(d).is_dir() else None


def ads_python() -> Path | None:
    """ADS's bundled interpreter ($HPEESOF_DIR/tools/python)."""
    root = hpeesof_dir()
    if root is None:
        return None
    for rel in ("tools/python/python.exe", "tools/python/bin/python3", "tools/python/bin/python"):
        if (root / rel).is_file():
            return root / rel
    return None


def call_worker(request: dict, timeout: float = 3600) -> dict:
    py = ads_python()
    if py is None:
        raise ck.SimulationUnavailable("Keysight ADS not found: set HPEESOF_DIR to the ADS installation")
    worker = Path(__file__).with_name("worker.py")
    p = subprocess.run([str(py), str(worker)], input=json.dumps(request), capture_output=True, text=True,
                       timeout=timeout)
    tail = p.stdout.rsplit(MARK, 1)
    if len(tail) != 2:
        raise RuntimeError(f"the ADS worker gave no reply (exit {p.returncode}): {p.stderr[-2000:]}")
    reply = json.loads(tail[1])
    if not reply["ok"]:
        where = [l.strip() for l in (reply.get("trace") or "").splitlines() if l.strip().startswith("File ")]
        at = f" (at {where[-1]})" if where else ""
        raise RuntimeError(f"ADS: {reply['error']}{at}")
    return reply["result"]


def _fmt(value: float, unit: str) -> str:
    return f"{value:.9g} {unit}".strip()


class AdsBackend:
    name = "ads"

    def __init__(self, project: Path):
        self.project = Path(project)
        self.last_sheet: dict = {}        # the last drawn sheet's repeat-alignment report
        self.last_run: dict = {}          # the last simulation's netlist and dataset paths
        cfg = config(project)
        missing = [k for k in ("workspace", "library", "cell") if not cfg.get(k)]
        if missing:
            raise ValueError(f"{project}/adsflow.json: an ADS project needs {missing}")
        ws = Path(cfg["workspace"])
        self.workspace = ws if ws.is_absolute() else self.project / ws
        self.library, self.cell = cfg["library"], cfg["cell"]

    def _req(self, op: str, **kw) -> dict:
        return {"op": op, "workspace": str(self.workspace), "library": self.library, "cell": self.cell} | kw

    def _probe(self) -> dict:
        """Where the symbol-geometry probe cell is written. Machinery, so it goes in the
        machinery workspace rather than beside the deliverables."""
        lib = f"{self.library}_work"
        return {"workspace": str(self._workspace_for(lib)), "library": lib}

    def _view(self, view: str) -> Path:
        return self.workspace / self.library / self.cell / view

    # ── the design (from disk: no licence needed) ──
    def has_schematic(self) -> bool:
        return self._view("schematic").is_dir()

    # ── the simulation template (a sheet a person drew; see core/template.py) ──
    def template(self) -> dict | None:
        """The template workspace adsflow.json names ("template": {workspace, library,
        cell}; the workspace path relative to the project), or None."""
        cfg = config(self.project).get("template")
        if not cfg:
            return None
        ws = Path(cfg.get("workspace") or "vrm_template_wrk")
        ws = ws if ws.is_absolute() else self.project / ws
        return {"workspace": str(ws), "library": cfg.get("library") or "vrm_template_lib",
                "cell": cfg.get("cell") or "vrm_top"}

    def has_template(self) -> bool:
        t = self.template()
        return bool(t) and Path(t["workspace"]).is_dir()

    def template_run(self, vars: dict, out_dir: str | Path, tag: str = "run",
                     read_only: bool = False, write_only: bool = False) -> dict:
        """Fill the template's VAR blocks ({block: {variable: value text}}) and simulate it
        as it is; see worker.template_run. ``read_only`` only reads the blocks;
        ``write_only`` sets them and simulates nothing."""
        t = self.template()
        if not t or not Path(t["workspace"]).is_dir():
            raise ValueError('no template workspace: name it in adsflow.json as "template": '
                             '{"workspace": "...", "library": "...", "cell": "..."}')
        try:
            return call_worker({"op": "template_run", **t, "vars": vars, "out_dir": str(out_dir),
                                "tag": tag, "read_only": read_only, "write_only": write_only})
        except RuntimeError as e:
            if "Unable to lock" in str(e):
                raise RuntimeError(f"the template's sheet {t['library']}:{t['cell']} is locked: it is open "
                                   f"elsewhere (the ADS GUI, or another run); close it and run again") from e
            raise

    def schematic_fingerprint(self) -> str | None:
        return tree_hash(self._view("schematic"))

    def board_fingerprint(self) -> str | None:
        return tree_hash(self._view("layout"))

    def board_laid_out(self) -> bool:
        """A board with parts on it. The layout view folder appears as soon as ``start_board``
        runs (confirmed on ADS 2026: a schematic-only cell has no layout folder), but a bare
        outline is not a laid-out board, so the placed parts recorded in board.json decide it.
        Both are read from disk, so this needs no ADS and no licence."""
        return self._view("layout").is_dir() and bool(self._board_record().get("placed"))

    # ── the design (through ADS) ──
    def components(self) -> dict[str, Component]:
        raw = call_worker(self._req("read_schematic"))["components"]
        # ADS gives every pin figure a net: a pin nothing is wired to reads back on an
        # auto-named net (N__7) of its own. That pin is unconnected and is reported with
        # no net -- else a symbol drawn with all its datasheet pins would carry the
        # sheet's open pins into the netlist as nets, and the next redraw would label
        # them. An auto-named net on two pins is a wire nobody named, and stays.
        count: dict[str, int] = {}
        for c in raw:
            for net in c["pins"].values():
                count[net] = count.get(net, 0) + 1
        out = {}
        for c in raw:
            pins = [Pin(n, "", "" if AUTO_NET.match(net) and count.get(net, 0) <= 1 else net)
                    for n, net in c["pins"].items()]
            out[c["ref"]] = Component(c["ref"], c["value"], c["fields"], pins, c["model"])
        return out

    def nets(self) -> dict[str, list[tuple[str, str]]]:
        nets: dict[str, list[tuple[str, str]]] = {}
        for c in self.components().values():
            for p in c.pins:
                if p.net:
                    nets.setdefault(p.net, []).append((c.ref, p.number))
        return nets

    def build_schematic(self, components: list[Component], wires: list[tuple[str, str, str]],
                        arrange: dict | None = None, pinouts: dict | None = None) -> dict:
        """``arrange``: the drawing's declarations -- sections, order, row2, spine, groups
        (``declare.Declarations.as_request()``). With them the parts the caller did not
        place by hand are arranged as the simulation sheet is: rails through the power
        sections, banks under their nodes, each IC's parts at its pins, clusters for the
        rest, a frame per section."""
        pins: dict[str, dict[str, str]] = {c.ref: {p.number: p.net for p in c.pins if p.net} for c in components}
        for ref, pin, net in wires:
            if ref not in pins:
                raise ValueError(f"wire to unknown component {ref}")
            pins[ref][pin] = net
        layout, intent = {}, {}
        if arrange:
            placed = placed_of(components, pins, arrange.get("kinds"))
            layout = arrangement.plan(placed, arrange.get("spine") or {}, arrange.get("sections") or {})
            intent = orient.plan(placed, layout)
        # the pins whose rows carry parts, per IC: the symbol leaves room under those
        roomy: dict[str, set] = {}
        for lay in layout.values():
            for ic, hang in (lay.get("periphery") or {}).items():
                roomy.setdefault(ic, set()).update(str(k) for k in hang)
        reqs = []
        for c in components:
            if ":" not in c.model:
                raise ValueError(f"{c.ref}: give its ADS symbol as model 'library:cell'")
            lib, cell = c.model.split(":", 1)
            value_param = {"R": "R", "L": "L", "C": "C"}.get(cell) if lib == "ads_rflib" else None
            req_c = {"ref": c.ref, "value": c.value, "model": c.model, "fields": c.fields,
                     "pins": pins[c.ref], "value_param": value_param,
                     "pin_names": {p.number: p.name for p in c.pins if p.name},
                     "x": c.x, "y": c.y, "angle": c.angle,
                     "orient": (o.as_json() if (o := (intent.get(c.ref) if arrange
                                                       else orient.orient(pins[c.ref]))) else None)}
            po = (pinouts or {}).get(c.ref)
            if po is not None:
                bad = pinout.check(po, list(pins[c.ref]))
                if bad:
                    raise ValueError(f"{c.ref}: the declared pinout of {po.mpn} does not fit: "
                                     + "; ".join(bad))
                req_c["symbol"] = pinout.symbol_plan(po, title=c.fields.get("MPN") or cell,
                                                     roomy=roomy.get(c.ref, ()))
                req_c["pin_names"] = {q.number: q.name for q in po.pins}
            reqs.append(req_c)
        req = self._req("build_schematic", components=reqs, probe=self._probe())
        if arrange:
            req["arrange"] = {"sections": arrange.get("sections") or {},
                              "order": arrange.get("order") or [], "row2": arrange.get("row2") or [],
                              "groups": arrange.get("groups") or {}, "layout": layout,
                              "kinds": arrange.get("kinds") or {}}
        res = call_worker(req)
        drawn = {k: v for k, v in res.items() if k in ("wired_nets", "labelled_nets",
                                                       "ground_nets", "wires", "crowded_pins",
                                                       "unroutable_nets", "trunks", "loose_stubs",
                                                       "frames")}
        return {"components": len(components), "generated_symbols": res.get("generated_symbols") or [],
                "nets": len({n for p in pins.values() for n in p.values()})} | drawn

    def read_schematic_sheet(self) -> dict:
        """Geometry of the schematic itself (the project's cell), as read_sheet reads a
        bench: parts, pins, frames, text, wires."""
        return call_worker(self._req("read_sheet"))

    def pin_positions(self) -> dict:
        """{ref: {pin: [x, y]}} for every placed component, so a caller can place a part
        against the pin it serves rather than guessing the symbol's geometry."""
        return call_worker(self._req("pin_positions"))["pins"]

    def set_fields(self, ref: str, fields: dict[str, str]) -> None:
        call_worker(self._req("set_fields", ref=ref, fields=fields))

    # ── the board (stage 4) ──
    def _board_record(self) -> dict:
        """The stackup and outline this project's board was started with, kept beside the
        workspace: a conductor layer's name ("top", "bottom") is adsflow's and the fabricator's,
        where ADS stores only the drawing layer it was bound to."""
        p = self.project / BOARD
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}

    def start_board(self, stackup: Stackup, outline: list[tuple[float, float]]) -> dict:
        stackup.check()
        if len(outline) < 3:
            raise ValueError("a board outline needs at least three points")
        layers = [asdict(l) for l in stackup.layers]
        res = call_worker(self._req("start_board", stackup=layers, outline=[list(p) for p in outline]))
        (self.project / BOARD).write_text(
            json.dumps({"stackup": {"layers": layers, "source": stackup.source},
                        "outline": [list(p) for p in outline], "placed": []}, indent=1), encoding="utf-8")
        return res | {"board": str(self.project / BOARD)}

    def place(self, placements: list[Placement]) -> dict:
        if not self._board_record():
            raise ValueError("no board yet: start_board first")
        known = self.components()
        reqs = []
        for p in placements:
            c = known.get(p.ref)
            if c is None:
                raise ValueError(f"{p.ref} is not on the schematic")
            reqs.append(asdict(p) | {"model": c.model})
        res = call_worker(self._req("place", placements=reqs))
        rec = self._board_record()
        rec["placed"] = sorted(set(rec.get("placed") or []) | set(res["placed"]))
        (self.project / BOARD).write_text(json.dumps(rec, indent=1), encoding="utf-8")
        return res

    def add_copper(self, traces: list[Trace], vias: list[ViaPlacement], pours: list[Pour]) -> dict:
        rec = self._board_record()
        if not rec:
            raise ValueError("no board yet: start_board first")
        conductors = [l["name"] for l in rec["stackup"]["layers"] if l["role"] == "conductor"]
        return call_worker(self._req("add_copper", conductors=conductors,
                                     traces=[asdict(t) for t in traces],
                                     vias=[asdict(v) for v in vias],
                                     pours=[asdict(p) for p in pours]))

    def read_board(self) -> dict:
        rec = self._board_record()
        if not self.board_laid_out():
            return {"board": None} | rec
        return call_worker(self._req("read_board")) | rec | {"fingerprint": self.board_fingerprint()}

    def draw(self, circuit: ck.Circuit, bench: str = "", **sheet) -> dict:
        """Draw a sheet without simulating it. ``sheet`` is what transient() takes to lay
        it out (sections, section_order, section_row2, roles, repeats, groups, spine,
        note, purpose). Returns the worker's drawing report plus ``placed``."""
        return self.transient(circuit, None, bench, draw_only=True, **sheet)

    def read_sheet(self, bench: str = "", sub: str = "") -> dict:
        """Geometry of a drawn testbench sheet, for checking it is actually readable.
        ``sub`` names one of its sub-sheets, drawn as its own cell beside it."""
        lib, cell = self._cell_library(bench)
        if sub:
            cell = f"{cell}_{sub}"
        return call_worker(self._req("read_sheet", cell=cell, library=lib,
                                     workspace=str(self._workspace_for(lib))))

    # ── simulation ──
    # Cells a person is meant to open. Everything else this backend generates -- the
    # verification testbench, the switch bench, the half-time-step copy the convergence
    # gate makes of every run, the scratch cell used to interrogate ADS -- is machinery,
    # and machinery does not belong in the library next to the deliverables. Six cells
    # with nothing to tell them apart is how a stale open-loop testbench came to be opened
    # and read as the simulation model.
    DELIVERABLE_BENCHES = {"simsheet"}

    def _cell_library(self, bench: str) -> tuple:
        """(library, cell) for a bench: deliverables in the project library, work in its
        own, created on demand."""
        cell = f"{self.cell}_adsflow_{bench}" if bench else f"{self.cell}_adsflow_tb"
        if bench in self.DELIVERABLE_BENCHES:
            return self.library, cell
        return f"{self.library}_work", cell

    def _workspace_for(self, library: str) -> Path:
        """Where a library lives. The work library gets a workspace of its own, beside the
        project's rather than inside it.

        Putting the machinery in a separate *library* was not enough: ADS's Folder View lists
        every library registered in the workspace's lib.defs, so the testbench cells went on
        appearing next to the deliverables however they were named, and the owner of the
        project kept finding testbenches where they expected a schematic and a simulation
        model. A workspace ADS is never asked to open is the only place they stay out of
        sight. Nothing reads these cells back except read_sheet, which asks for them by
        library, so the split costs nothing: the worker opens a workspace per call anyway."""
        if library == self.library:
            return self.workspace
        return self.workspace.parent / f"{self.workspace.name}_machinery"

    # What each generated sheet is for, keyed by its bench name. A sheet that does not
    # say which kind it is cannot be told apart from one that has superseded it.
    PURPOSE = {
        "": "OPEN-LOOP verification testbench: fixed-duty gate sources, NO controller. "
            "Used by the R01-R22 checks. For the closed loop, open <cell>_adsflow_simsheet.",
        "simsheet": "THE SIMULATION MODEL: two-phase, control loop closed inside ADS. "
                    "Open this one to see how the converter and its controller are modelled.",
        "switchcheck": "Standalone power-stage bench: ONE phase, no controller, used to "
                       "check the switch model against the TDA21472 datasheet.",
    }

    def transient(self, circuit: ck.Circuit, out_dir: Path, bench: str = "",
                  sections: dict | None = None, section_order: list | None = None,
                  note: list | None = None, purpose: str | None = None,
                  section_row2: list | None = None, roles: dict | None = None,
                  repeats: dict | None = None, groups: dict | None = None,
                  spine: dict | None = None, draw_only: bool = False,
                  subs: list | None = None, hidden: dict | None = None) -> dict:
        """``bench`` names a separate testbench cell and results folder. A side experiment --
        the switch model on its own, a convergence sweep -- belongs in its own cell: it does
        not then overwrite the converter's testbench, and it does not queue behind the lock
        ADS holds while someone has that sheet open."""
        circuit.check()
        placed, tran = render(circuit)
        lib, cell = self._cell_library(bench)
        # the cells drawn apart, and the sheet above with each copy's parts replaced by
        # one instance of its cell
        cells, placed, sections, groups, roles = subcells(
            circuit, placed, subs or [], hidden or {}, lib, cell,
            sections or {}, groups or {}, roles or {})
        # the rail, chains and parallel parts of each power section, derived here from
        # the declared spine so the worker places them and readability() checks them
        # against the same plan
        layout = arrangement.plan(placed, spine or {}, sections or {}) if spine else {}
        if layout:
            # the rail idiom decides how its parts sit; the per-part rule render() applied
            # cannot know that a bank's chain stands upright when only its last part
            # touches ground, so the request carries the layout-aware intent instead
            intent = orient.plan(placed, layout)
            for e in placed:
                o = intent.get(e["name"])
                e["orient"] = o.as_json() if o else None
        sub = f"ads_{bench}" if bench else "ads_transient"
        res = call_worker(self._req("transient", cell=cell, library=lib, placed=placed, tran=tran,
                                    workspace=str(self._workspace_for(lib)), probe=self._probe(),
                                    sections=sections or {}, section_order=section_order or [],
                                    section_row2=section_row2 or [],
                                    roles=roles or {}, repeats=repeats or {},
                                    groups=groups or {}, spine=spine or {}, layout=layout,
                                    subcells=cells, note=note or [],
                                    purpose=purpose or self.PURPOSE.get(bench, ""),
                                    out_dir=str(Path(out_dir) / sub) if out_dir is not None else "",
                                    draw_only=draw_only))
        # How the drawing went, kept beside the run rather than mixed into it: the result
        # of transient() is node arrays keyed by net name, and a report smuggled in there
        # would be indistinguishable from a net called "aligned".
        self.last_sheet = res.get("aligned") or {}
        drawing = {"placed": placed, "sections": sections, "groups": groups,
                   "subcells": [{"sub": c["sub"], "cell": c["cell"], "placed": c["placed"],
                                 "sections": c["sections"], "groups": c["groups"]} for c in cells]}
        if draw_only:
            # the drawing report and the parts as rendered, which is what the review
            # needs to derive the layout and the intent it checks the drawing against
            return res | drawing
        self.last_run = {"netlist": res.get("netlist"), "npz": res.get("npz")}
        import numpy as np
        data = dict(np.load(res["npz"]))
        # ADS names a node column after its wire label ("VOUT"), a device column after the device
        # ("Vin.i" for a source current), and adds "tranorder". Splitting on "." would collide the
        # node VIN with the current Vin.i, so the dot is kept.
        out = {"time": data.get("time", next(iter(data.values())))}
        for k, v in data.items():
            if k not in ("time", "tranorder"):
                out[k.lower()] = v
        return out


def placed_of(components: list[Component], pins: dict | None = None,
              kinds: dict | None = None) -> list[dict]:
    """Components as the arrangement reads them: name, model, kind and pins. ``kinds``
    says what a part is where its pins do not (a connector, which the planner must not
    hang under a rail as if it were a capacitor)."""
    out = []
    for c in components:
        p = (pins or {}).get(c.ref) or {q.number: q.net for q in c.pins if q.net}
        kind = (kinds or {}).get(c.ref) or ("Switch" if c.model.endswith(":SDD2P") else "")
        out.append({"name": c.ref, "model": c.model, "pins": dict(p), "kind": kind})
    return out


def subcells(circuit: ck.Circuit, placed: list[dict], subs: list, hidden: dict,
             library: str, top_cell: str, sections: dict, groups: dict, roles: dict) -> tuple:
    """The sub-sheets as the worker draws them, and the sheet above with each copy's parts
    replaced by one instance of its cell.

    The flat circuit is what is simulated and it is not touched; this decides what is
    DRAWN where. A cell's schematic is the reference copy's parts, rendered as any circuit
    is; its instances on the sheet above are pseudo-parts whose model is the generated
    symbol and whose pins are the copy's nets in port order. Returns
    (subcells, placed, sections, groups, roles) with the hidden parts taken out of the
    last four and the instances put in.
    """
    if not subs:
        return [], placed, sections, groups, roles
    placed = [e for e in placed if e["name"] not in hidden]
    sections, groups, roles = dict(sections), dict(groups), dict(roles)
    for n in hidden:
        sections.pop(n, None)
        groups.pop(n, None)
        roles.pop(n, None)
    out = []
    for sub in subs:
        cell = f"{top_cell}_{sub.cell}"
        # a model card inside the cell would define the model twice; only a cell whose
        # parts use one carries it
        models = [m for m in circuit.models
                  if any(getattr(e, "model", None) == m.name for e in sub.parts)]
        sub_placed, _ = render(ck.Circuit(sub.cell, list(sub.parts), models, circuit.tran))
        names = [e["name"] for e in sub_placed]
        out.append({"sub": sub.cell, "cell": cell, "purpose": sub.purpose, "placed": sub_placed,
                    "ports": list(sub.ports), "sections": {n: sub.cell for n in names},
                    "order": [sub.cell], "groups": dict(sub.group)})
        for copy in sub.copies:
            placed.append({"kind": "Sub", "name": copy.instance, "model": f"{library}:{cell}",
                           "pins": {str(i + 1): copy.map[p] for i, p in enumerate(sub.ports)},
                           "params": {}, "orient": None})
            sections[copy.instance] = copy.section
            if copy.group:
                groups[copy.instance] = copy.group
            if copy.role:
                roles[copy.instance] = copy.role
    return out, placed, sections, groups, roles


def render(c: ck.Circuit) -> tuple[list[dict], dict]:
    """The neutral circuit as ADS components: [{kind, name, model, pins, params}] plus the
    transient controller. Pins are numbered as the ADS symbols number them (UNVERIFIED beyond
    R, L, C)."""
    placed = []

    def put(kind, name, pins, values):
        lib, cell, names, _ = COMPONENTS[kind]
        def one(k, v):
            if isinstance(v, list):               # a repeated parameter (SDD port equations)
                return v
            return _fmt(v, UNITS.get(k, "")) if isinstance(v, (int, float)) else str(v)
        params = {names[k]: one(k, v) for k, v in values.items() if v is not None and k in names}
        # How the part should sit, decided from what it is wired to and nothing else. The
        # worker turns this into an angle once it has measured the symbol; see core.orient
        # for why the angle cannot be decided here.
        o = orient.orient(pins)
        placed.append({"kind": kind, "name": name, "model": f"{lib}:{cell}", "pins": pins,
                       "params": params, "orient": o.as_json() if o else None})

    for m in c.models:
        put("DiodeModel", m.name, {}, {"i_s": m.i_s, "n": m.n, "r_s": m.r_s})
    for e in c.elements:
        two = {"1": e.n1, "2": e.n2} if hasattr(e, "n1") else {}
        if isinstance(e, ck.R):
            put("R", e.name, two, {"ohm": e.ohm})
        elif isinstance(e, ck.L):
            put("L", e.name, two, {"henry": e.henry, "ic_a": e.ic_a})
        elif isinstance(e, ck.C):
            put("C", e.name, two, {"farad": e.farad, "ic_v": e.ic_v})
        elif isinstance(e, ck.VDC):
            put("VDC", e.name, two, {"volt": e.volt})
        elif isinstance(e, ck.VPulse):
            put("VPulse", e.name, two, {k: getattr(e, k) for k in ("low", "high", "delay", "rise", "fall",
                                                                   "width", "period")})
        elif isinstance(e, ck.Diode):
            put("Diode", e.name, {"1": e.anode, "2": e.cathode}, {"model": e.model})
        elif isinstance(e, ck.Comparator):
            put("Comparator", e.name, {"1": e.n_in, "2": e.n_out}, {"lo": e.lo, "hi": e.hi})
        elif isinstance(e, ck.Integrator):
            put("Integrator", e.name, {"1": e.n_in, "2": e.n_out},
                {"gain_ac": e.gain_ac, "gain_dc": e.gain_dc, "r_ref": e.r_ref})
        elif isinstance(e, ck.Delay):
            put("Delay", e.name, {"1": e.n_in, "2": e.n_out}, {"delay": e.delay, "z_ref": e.z_ref})
        elif isinstance(e, ck.IPWL):
            pts = ", ".join(f"{t:.9g} s, {i:.9g} A" for t, i in e.points)
            put("IPWL", e.name, two, {"expr": f"pwl(time, {pts})"})
        elif isinstance(e, ck.Limiter):
            put("Limiter", e.name, {"1": e.n_in, "2": e.n_out},
                {"gain": e.gain, "v_max": e.v_max, "v_min": e.v_min, "r_out": e.r_out})
        elif isinstance(e, ck.SDD2):
            put("Switch", e.name, {"1": e.n1, "2": e.n2, "3": e.n3, "4": e.n4},
                {"equation": [["1", "0", e.eq1], ["2", "0", e.eq2]]})
        elif isinstance(e, ck.Switch):
            # I[1,0]: the current through the switch; I[2,0]: the control port, left all but open
            #
            # The conductance is interpolated in the LOG, on a smoothstep, not linearly on a
            # clamp. Both parts of that matter once the gate edge is the datasheet's 3.94 ns
            # rather than a round 10 ns:
            #
            # Linear-in-gate-voltage conductance crosses g_off..1/r_on -- eight and a half
            # decades -- proportionally to _v2, so almost the whole swing sits in the last
            # few percent of the edge. Turning off into an inductor holding 15 A, the switch
            # carries I/G: a tenth of a siemens is already 150 V, a hundredth 1500 V, and
            # that is the kilovolt the step controller was chasing when it gave up with
            # "internal timestep 6.4e-22 too small". Resolving the edge harder made it worse,
            # not better (it failed in cycle 2 instead of at 184 us) because a finer step
            # lands IN the stiff region instead of across it -- the signature of a model
            # defect rather than an under-resolved one.
            #
            # In the log, d(ln G)/dv is constant: every step sees the same RELATIVE change,
            # which is the condition Newton likes. min/max still bound the control, but
            # smoothstep's derivative vanishes at both ends, so the two kinks the clamp used
            # to introduce are gone and the current is C1 continuous across the whole edge.
            # A real MOSFET's channel is exponential in Vgs below threshold anyway, so this
            # is the less artificial of the two shapes as well as the better conditioned one.
            span = max(e.v_full - e.v_th, 1e-12)
            g_on = 1.0 / e.r_on
            decades = math.log(max(g_on / e.g_off, 1.0 + 1e-12))
            x = f"min(max((_v2-{e.v_th:g})/{span:g}, 0), 1)"
            s = f"({x}*{x}*(3-2*{x}))"
            eq = f"_v1*{e.g_off:g}*exp({decades:.9g}*{s})"
            put("Switch", e.name, {"1": e.n1, "2": e.n2, "3": e.ctrl, "4": "0"},
                {"equation": [["1", "0", eq], ["2", "0", "_v2/1e9"]]})
        else:
            raise ValueError(f"no ADS rendering for {type(e).__name__}")
    lib, cell, names, _ = COMPONENTS["Tran"]
    t = c.tran
    params = {names["stop"]: _fmt(t.stop, "s"), names["step"]: _fmt(t.max_step or t.step, "s")}
    # Until these were emitted, ADS was handed only the stop time and the step: every initial
    # condition on a C or an L was written onto the component and then ignored, so each run
    # started from ADS's own DC point (output at 0 V, inductors at 0 A) instead of the state
    # asked for, and every entry in buck.SOLVER_LADDER produced an identical simulation.
    params[names["use_ic"]] = "yes" if t.use_ic else "no"
    params[names["method"]] = "1" if t.method == "gear" else "0"
    if t.method == "gear" and t.max_order:
        params[names["max_order"]] = str(int(t.max_order))
    tran = {"name": "Tran1", "model": f"{lib}:{cell}", "params": params}
    return placed, tran
