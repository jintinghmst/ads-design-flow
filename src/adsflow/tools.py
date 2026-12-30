"""The tools an agent drives the flow with, as plain functions (the MCP server registers them).

Each returns a JSON-serialisable dict. Gates are enforced here and in ``core.design``, so they
hold whatever the agent does:

- the specification and the schematic review are accepted only with the user's own words;
- the schematic is drawn only after the specification is accepted (stage 2);
- the layout starts only after the schematic review is accepted (stage 4).
"""
from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from .backend.api import (CONFIG, Component, Pin, Placement, Pour, StackLayer, Stackup,
                          Trace, ViaPlacement, config, open_backend)
from .core import design, partdata

DOCS = ["pdf"]


def _docs(documents):
    return DOCS if documents is None else list(documents)


# ── project ──

def create_project(project_dir: str, backend: str = "ads", workspace: str = "", library: str = "",
                   cell: str = "") -> dict:
    """Start a design project folder: adsflow.json names the backend ("ads", or "fake" for a
    dry run) and, for ADS, the workspace, library and cell that hold the schematic and layout.
    Refused when the folder already holds a project."""
    root = Path(project_dir)
    if (root / CONFIG).is_file():
        raise ValueError(f"{root} is already a project ({CONFIG} exists)")
    if backend not in ("ads", "fake"):
        raise ValueError("backend must be 'ads' or 'fake'")
    root.mkdir(parents=True, exist_ok=True)
    cfg = {"backend": backend} | {k: v for k, v in (("workspace", workspace), ("library", library),
                                                     ("cell", cell)) if v}
    (root / CONFIG).write_text(json.dumps(cfg, indent=1), encoding="utf-8")
    return {"project": str(root), "config": cfg, "next": design.status(root)["next"]}


# ── stage records ──

def write_spec(project_dir: str, title: str, requirements: list, brief: str = "", notes: list | None = None,
               change: str = "", documents: list | None = None) -> dict:
    """Write the specification (stage 1) as a draft for the user to accept:
    design/01_specification.pdf. Each requirement: {id, category, parameter, condition,
    criterion, origin (user / assumed / "standard: <doc>" / "datasheet: <doc>"), rationale,
    verification}. Any change starts the next draft revision."""
    reqs = [design.Requirement(**r) for r in requirements]
    return design.write_spec(project_dir, title, reqs, brief, notes, change, _docs(documents))


def write_part_selection(project_dir: str, title: str, parts: list, notes: list | None = None,
                         change: str = "", documents: list | None = None) -> dict:
    """Write the part selection (stage 2, with the schematic) as a draft:
    design/02_part_selection.pdf. Refused until the specification is accepted; accepted with the
    schematic review. Each part: {role, part (MPN), reasons [..], requirements [ids], manufacturer,
    key_values, alternatives [..], datasheet, sourcing, references, risks}."""
    choices = [design.PartChoice(**p) for p in parts]
    return design.write_parts(project_dir, title, choices, notes, change, _docs(documents))


def write_schematic_review(project_dir: str, iteration: int | None = None, documents: list | None = None) -> dict:
    """Write the schematic review (end of stage 3), the gate before layout:
    design/03_schematic_review.pdf with the schematic's simulation results, FAILs (none may remain
    for acceptance), open INCOMPLETE items and checks re-run after layout."""
    return design.write_review(project_dir, iteration, _docs(documents))


def approve_record(project_dir: str, record: str, approved_by: str, statement: str,
                   documents: list | None = None) -> dict:
    """Record the user's acceptance of the specification (gate 1) or the schematic review (gate 2,
    which also accepts the part selection). Call only after the user accepted it in their own words,
    and pass those words as ``statement``."""
    return design.approve(project_dir, record, approved_by, statement, _docs(documents))


def design_status(project_dir: str) -> dict:
    """The stage (1 specification, 2 parts and schematic, 3 schematic simulation and review,
    4 layout, 5 post-layout verification, 6 manufacture), the records, the verification runs and
    the next step the gates allow."""
    return design.status(project_dir)


# ── the schematic (stage 2) ──

def read_schematic(project_dir: str) -> dict:
    """The schematic as the backend reads it: components (value, fields such as MPN, pins and
    their nets) and nets."""
    b = open_backend(project_dir)
    if not b.has_schematic():
        return {"schematic": None, "next": design.status(project_dir)["next"]}
    return {"fingerprint": b.schematic_fingerprint(),
            "components": {r: asdict(c) for r, c in b.components().items()},
            "nets": {n: [list(p) for p in pins] for n, pins in b.nets().items()}}


def pin_positions(project_dir: str) -> dict:
    """Where every pin of the drawn schematic sits: {ref: {pin: [x, y]}}. Use it to place a
    part against the pin it serves -- a decoupling capacitor beside its VCC pin is a short
    wire, the same part in a grid across the sheet is a label -- then redraw with those
    coordinates."""
    return {"pins": open_backend(project_dir).pin_positions()}


def _pinouts_for(components: list) -> dict:
    """{ref: Pinout} for every part with more than two pins whose MPN has a declared
    pinout in the parts cache."""
    out = {}
    for c in components:
        mpn = (c.fields or {}).get("MPN")
        if mpn and len(c.pins) > 2:
            po = partdata.pinout(mpn)
            if po:
                out[c.ref] = po
    return out


def _pins_left_open(pinouts: dict, connected: dict) -> dict:
    """{ref: ["25 VIN", ...]}: the declared pins the schematic leaves open, NC excepted."""
    from .core import pinout
    out = {}
    for ref, po in pinouts.items():
        left = pinout.unconnected(po, list(connected.get(ref) or []))
        if left:
            out[ref] = [f"{q.number} {q.name}" for q in left]
    return out


def build_schematic(project_dir: str, components: list, connections: list) -> dict:
    """Draw (or redraw) the schematic. Allowed from stage 2 (accepted specification).
    components: [{ref, value, model (library:cell), fields {MPN, Manufacturer, LCSC, ...},
    pins [{number, name}], x, y, angle}]; connections: [[ref, pin number, net]]. Every component
    should carry its MPN so stage 3 can fetch its data. A redraw after the schematic review
    reopens it.
    Give ``x``, ``y`` to place a part where it belongs: parts that work together placed
    together get short wires and a sheet that can be read. Without them the parts land on
    a plain grid. ``angle`` is optional and overrides the orientation rule, which otherwise
    stands a two-terminal part with one end on ground upright, ground at the bottom, and
    leaves everything else along the path it serves. Nets of a few pins are wired pin to pin
    and labelled once; a net on more than four pins is treated as a rail and labelled at each
    pin instead; ground ends on a GROUND symbol.
    A part ADS has no symbol for (a controller, a power stage) gets a generated rectangular
    symbol with its pins, listed in ``generated_symbols``: a placeholder for drawing and
    connectivity, never a model. Where the part's MPN has a declared pinout
    (``fetch_part_data`` "pinout"), the symbol is drawn from it with every datasheet pin,
    grouped by function, and ``pins_left_open`` lists the declared pins nothing connects
    to; ``without_pinout`` names the ICs still drawn generically."""
    design.require_stage(project_dir, 2)
    comps = [Component(c["ref"], c.get("value", ""), dict(c.get("fields") or {}),
                       [Pin(**p) for p in c.get("pins") or []], c.get("model", ""),
                       c.get("x"), c.get("y"),
                       None if c.get("angle") is None else float(c["angle"]))
             for c in components]
    missing = sorted(c.ref for c in comps if not c.fields.get("MPN"))
    pinouts = _pinouts_for(comps)
    out = open_backend(project_dir).build_schematic(comps, [tuple(x) for x in connections],
                                                    pinouts=pinouts)
    connected = {c.ref: {p.number for p in c.pins if p.net} for c in comps}
    for ref, pin, _ in connections:
        connected.setdefault(ref, set()).add(str(pin))
    return out | {"without_mpn": missing,
                  "pinouts": {r: po.source for r, po in pinouts.items()},
                  "without_pinout": sorted(c.ref for c in comps if len(c.pins) > 2
                                           and c.ref not in pinouts and not c.ref.upper().startswith("J")),
                  "pins_left_open": _pins_left_open(pinouts, connected),
                  "next": design.status(project_dir)["next"]}


def set_part_fields(project_dir: str, ref: str, fields: dict) -> dict:
    """Set fields (MPN, Manufacturer, LCSC, Rating, ...) on one schematic component. Allowed from
    stage 2; a change after the schematic review reopens it."""
    design.require_stage(project_dir, 2)
    open_backend(project_dir).set_fields(ref, {k: str(v) for k, v in fields.items()})
    return {"ref": ref, "fields": fields, "next": design.status(project_dir)["next"]}


# ── manufacturer data ──

def fetch_part_data(action: str, mpn: str = "", role: str = "", lcsc: str = "", url: str = "",
                    pdf_path: str = "", values: list | None = None, project_dir: str = "",
                    iteration: int | None = None, overwrite: bool = False, refresh: bool = False,
                    pins: list | None = None, hand: bool = False) -> dict:
    """Manufacturer data per MPN in the user's cache. Actions:
    fetch (download the datasheet: mpn, role, optional lcsc/url/pdf_path),
    record (keep values only with a verbatim quote from the cited page: values [{field, value,
    page, quote, note}]), model (ESR/ESL/C from a vendor capacitor netlist),
    pinout (declare EVERY pin of an IC from its datasheet's pin table, so its schematic
    symbol can be drawn with the pins grouped by function: pins [{number, name, group, page,
    quote}], group one of vin, supply, in (drawn on the left), sw, boot, out (right), gnd, nc
    (bottom); the quote must be the verbatim table row naming the pin and its name; the
    exposed pad is declared with the number its footprint gives it and the row that says
    PAD. ``hand=true`` declares without a datasheet and the record says so. All pins or
    nothing. Every schematic drawn afterwards uses the symbol; a stage IC without one fails
    the rail check, and ``pins_left_open`` lists the declared pins the schematic leaves open),
    apply (project_dir: copy every recorded value into iteration<N>/sim/inputs/buck_design.json
    for the schematic parts with that MPN; sourced entries are kept unless ``overwrite``),
    status (what is recorded and missing: mpn, or project_dir for every schematic part)."""
    if action == "fetch":
        return partdata.fetch(mpn, role, lcsc or None, url or None, pdf_path or None, refresh)
    if action == "record":
        if not values:
            raise ValueError("record needs values")
        return partdata.record(mpn, values)
    if action == "pinout":
        if not pins:
            raise ValueError("pinout needs pins")
        return partdata.record_pinout(mpn, pins, hand)
    if action == "model":
        return partdata.model(mpn)
    if action == "status":
        if project_dir:
            return {"parts": partdata.project_parts(project_dir), "cache": str(partdata.cache_root())}
        return partdata.part(mpn)
    if action == "apply":
        return _apply_part_data(project_dir, iteration, overwrite)
    raise ValueError("action must be fetch, record, model, pinout, apply or status")


def _apply_part_data(project_dir: str, iteration: int | None, overwrite: bool) -> dict:
    from .core import designnet, suites
    from .core.project import Folders
    backend = open_backend(project_dir)
    if not backend.has_schematic():                    # check before anything is created
        raise ValueError(f"no schematic in {project_dir}")
    root = Path(project_dir)
    F = Folders(root, iteration) if iteration else Folders.latest(root)
    before_path = F.inputs / "buck_design.json"
    before = json.loads(before_path.read_text(encoding="utf-8")) if before_path.is_file() else {}
    path = suites.template(project_dir, "buck", iteration)             # also fills from the cache
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    partdata.fill_inputs(doc, designnet.load(backend).components, overwrite=overwrite)
    Path(path).write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
    # report every entry the step changed, whichever of the two fills made it
    refs = doc.get("refs") or {}
    sections = [(("ic",), refs.get("ic")), (("inductor",), refs.get("inductor"))] + \
        [(("capacitors", r), r) for r in (doc.get("capacitors") or {})]
    filled = {}
    for keys, ref in sections:
        new, old = doc, before
        for k in keys:
            new, old = (new.get(k) or {}), (old.get(k) or {})
        changed = [k for k, v in new.items() if k != "mpn" and v != old.get(k) and v not in (None, "")
                   and not (isinstance(v, dict) and v.get("value") is None)]
        if changed:
            filled[ref] = changed
    return {"inputs": str(path), "filled": filled}


# ── verification (stages 3 and 5) ──

def verify(project_dir: str, circuit: str = "buck", iteration: int | None = None,
           write_template: bool = False) -> dict:
    """Run the standard verification of a circuit class ("buck") on the design: the same
    checks, operating points, solver settings and charts for every design of that class.
    Reads iteration<N>/sim/inputs/<circuit>_design.json (every value {value, unit, source}; null
    = unknown) with the schematic (and the board, after layout) and the accepted specification;
    writes iteration<N>/reports/<circuit>_verification.pdf. Switching checks run in ADS
    Transient; where it cannot run they stay INCOMPLETE and say so. ``write_template``: only
    write (or complete) the inputs file, pre-filled from the schematic and the specification.
    Before layout this is the stage 3 schematic simulation; after layout, run it in a new
    iteration for the stage 5 post-layout verification. Allowed from stage 2."""
    from .core import suites
    design.require_stage(project_dir, 2)
    if write_template:
        path = suites.template(project_dir, circuit, iteration)
        return {"inputs": str(path), "next": "fill every null value with its source, then run without write_template"}
    return suites.run(project_dir, circuit, iteration) | {"next": design.status(project_dir)["next"]}


def run_template(project_dir: str, iteration: int | None = None, tests: list | None = None) -> dict:
    """Simulate the design on the simulation template -- the sheet a person drew, named
    in adsflow.json as "template" -- with its three VAR blocks (VAR_DESIGN, VAR_ASSUMED,
    VAR_TEST) filled from iteration<N>/sim/inputs/buck_design.json and nothing else
    changed, and take every number from the template's own dataset. ``tests``, run in
    order (default: the load step alone, which is run first):
    "load_step": the specification's load step; the voltage across the load (VLOAD - LGND)
    against the load-transient limits, the regulated level and ripple before the step,
    phase balance, interleaving, the switch-node and inductor-current peaks, and an
    efficiency upper bound (input power at the board, after the template's R_source);
    "loop_gain": the template's injection source at one frequency per run, bisected to
    the 0 dB crossing: crossover and phase margin against the loop-stability limit;
    "light_load" and "full_load": the steady states at the step's two levels.
    Writes sim/results/template_<test>.json, sim/figures/template_<test>.png, and
    sim/inputs/template_vars.json (every value set, with its source; the template's own
    values where the inputs give none). The template is a generic controller, not the
    design's; its author's assumptions travel with the numbers. Needs ADS."""
    from .core import template as tp
    from .core.suites import buck
    design.require_stage(project_dir, 2)
    backend = open_backend(project_dir)
    if not hasattr(backend, "template_run") or not backend.has_template():
        from .core.circuit import SimulationUnavailable
        raise SimulationUnavailable("the simulation template needs Keysight ADS and a template workspace "
                                    'named in adsflow.json ("template")')
    ctx = buck.context(project_dir, iteration)
    return tp.run_tests(backend, ctx, tests or ["load_step"]) | {"next": design.status(project_dir)["next"]}


def review_sheet(project_dir: str, iteration: int | None = None) -> dict:
    """Draw the closed-loop simulation sheet from the real parts, read it back out of ADS,
    check it and render it: iteration<N>/sim/figures/simsheet.png and simsheet_review.json.
    The checks read the drawing, not the request: every part inside its section's frame,
    no labels on top of each other, grounded parts upright, the current path drawn as a
    rail with its shunts hanging under their nodes, whitespace between groups rather than
    between parts, and both phase legs drawn identically. ``verdict`` says which failed.
    Nothing is simulated. Run it after any change to how the sheet is built, and look at
    the picture: the checks test for known faults, and only the picture shows new ones.
    Allowed from stage 2; needs ADS."""
    from .core import partsheet, sheetreview
    from .core.suites import buck
    design.require_stage(project_dir, 2)
    backend = open_backend(project_dir)
    if getattr(backend, "has_template", lambda: False)():
        t = backend.template()
        return {"superseded": f"this project simulates on the template {t['library']}:{t['cell']}; the flow's "
                              "own simulation sheet is not drawn for it. Use run_template and verify, and "
                              "render_schematic for the picture of the schematic.",
                "next": design.status(project_dir)["next"]}
    ctx = buck.context(project_dir, iteration)
    rep = sheetreview.review(open_backend(project_dir), partsheet.sheet_design_from(ctx), ctx.F.figures)
    keep = ("verdict", "readable", "picture", "review", "parts", "wire_segments", "repeat_alignment")
    lists = ("parts_outside_any_frame", "frames_that_overlap", "labels_on_top_of_each_other",
             "parts_drawn_the_wrong_way", "parts_off_their_rail", "sections_still_a_lattice")
    return {k: rep.get(k) for k in keep} | {
        "problems": {k: rep[k] for k in lists if rep.get(k)},
        # the cells drawn apart are sheets too, each with its own picture and verdict
        "subsheets": {c: {"verdict": r.get("verdict"), "picture": r.get("picture"), "parts": r.get("parts")}
                      for c, r in (rep.get("subsheets") or {}).items()}}


def render_schematic(project_dir: str, iteration: int | None = None) -> dict:
    """Draw the picture of the schematic as it is now, without changing it: the sheet is
    read back out of ADS and rendered with ADS's own symbols, pin names and numbers,
    values, net names and wires, to iteration<N>/sim/figures/schematic.png, and one
    close-up per section (``sections``) at a scale the pin names can be read at. Look at
    them after any change; ``arrange_schematic`` and ``review_sheet`` draw their own
    pictures as part of redrawing. Needs ADS."""
    from .core import sheetview
    from .core.suites import buck
    backend = open_backend(project_dir)
    if not hasattr(backend, "read_schematic_sheet"):
        from .core.circuit import SimulationUnavailable
        raise SimulationUnavailable("a picture of the schematic needs a backend that drew one: Keysight ADS")
    if not backend.has_schematic():
        raise ValueError("no schematic yet")
    ctx = buck.context(project_dir, iteration)
    geom = backend.read_schematic_sheet()
    out = ctx.F.figures / "schematic.png"
    sheetview.render(geom, out, "schematic")
    # one close-up per section, at a scale its pin names and values can be read at
    sections = {}
    for title, box in sheetview.frames_of(geom):
        slug = "".join(ch.lower() if ch.isalnum() else "_" for ch in title).strip("_") or "frame"
        sections[title] = str(sheetview.render(geom, ctx.F.figures / f"schematic_{slug}.png", title, crop=box))
    return {"picture": str(out), "sections": sections, "parts": len(geom.get("parts") or {}),
            "wires": len(geom.get("wires") or []), "net_labels": len(geom.get("labels") or []),
            "symbols_drawn": sorted(k for k, v in (geom.get("symbols") or {}).items() if v.get("shapes"))}


def arrange_schematic(project_dir: str, iteration: int | None = None) -> dict:
    """Redraw the schematic the way a reader expects a converter drawn: the power path
    as a rail through each power stage into its inductor, the input and output banks
    under their rails, each IC's parts hanging from the pins they serve, the rest in
    clusters, a frame per section. The sections, the power path and the banks are
    derived from the netlist and from the suite's own inputs (which name the power
    stage's VIN and SW pins, the inductor and every bank capacitor); ``notes`` says what
    was taken from the records and what was guessed. Every IC whose MPN has a declared
    pinout (``fetch_part_data`` "pinout") is drawn from it: all its datasheet pins,
    grouped by function, the rail entering at VIN and leaving at SW; ``without_pinout``
    names the ICs still drawn generically, and a power stage among them fails the rail
    check. The netlist is not changed, and that
    is checked: ``netlist_identical`` compares every pin's net before and after. Then the
    drawing is read back out of ADS, checked and rendered: ``picture`` and ``review``
    land in iteration<N>/sim/figures. A redraw changes the schematic's fingerprint, so a
    schematic review already accepted is reopened. Allowed from stage 2; needs ADS."""
    from .core import declare, designnet, sheetreview, sheetview
    from .core.suites import buck
    design.require_stage(project_dir, 2)
    backend = open_backend(project_dir)
    if not hasattr(backend, "read_schematic_sheet"):
        from .core.circuit import SimulationUnavailable
        raise SimulationUnavailable("arranging a schematic needs a backend that draws one: Keysight ADS")
    before = designnet.load(backend)
    ctx = buck.context(project_dir, iteration)
    comps = list(backend.components().values())
    pinouts = _pinouts_for(comps)
    decl = declare.derive(before, ctx.d, pinouts)
    for c in comps:
        c.x = c.y = c.angle = None
    drawn = backend.build_schematic(comps, [], arrange=decl.as_request(), pinouts=pinouts)
    after = designnet.load(backend)
    identical = ({r: dict(c.pins) for r, c in before.components.items()}
                 == {r: dict(c.pins) for r, c in after.components.items()})
    from .backend.ads.session import placed_of
    from .core import pinout
    placed = placed_of(comps, kinds=decl.kinds)
    geom = backend.read_schematic_sheet()
    rep = sheetreview.assess(geom, placed, decl.sections, decl.groups, decl.spine, pinouts=pinouts)
    out = ctx.F.figures
    rep["picture"] = str(sheetview.render(geom, out / "schematic.png", f"schematic: {rep['verdict']}"))
    rep["review"] = str(out / "schematic_review.json")
    rep["netlist_identical"] = identical
    rep["declared"] = decl.notes
    rep["sections"] = sorted(set(decl.sections.values()))
    # the symbols: which ICs are drawn from a declared pinout, where it came from, and
    # the pins it shows open -- the finding a full-pin symbol exists to make visible
    connected = {c.ref: {p.number for p in c.pins if p.net} for c in comps}
    rep["pinouts"] = {r: {"source": po.source, "sourced": po.sourced, "pins": len(po.pins)}
                      for r, po in pinouts.items()}
    rep["without_pinout"] = sorted(c.ref for c in comps if len(c.pins) > 2 and c.ref not in pinouts
                                   and not c.ref.upper().startswith("J"))
    rep["pins_left_open"] = _pins_left_open(pinouts, connected)
    # a rail that bends through an IC has one of two causes, and the fault names which
    for f in rep.get("parts_off_their_rail") or []:
        if f.get("fault", "").startswith("rail bends through the IC"):
            f["hint"] = ("its schematic pin numbers are not the datasheet's: see the declared notes"
                         if f["ref"] in pinouts else "declare its pinout (fetch_part_data pinout)")
    # what was used, kept with the iteration: the declaration a later reader sees is
    # the one this drawing was made from, not whatever the cache holds by then
    (ctx.F.inputs / "pinouts.json").write_text(json.dumps(
        {r: {"mpn": po.mpn} | pinout.as_record(po) for r, po in sorted(pinouts.items())},
        indent=1, ensure_ascii=False), encoding="utf-8")
    Path(rep["review"]).write_text(json.dumps(rep, indent=1, default=str), encoding="utf-8")
    lists = ("parts_outside_any_frame", "frames_that_overlap", "labels_on_top_of_each_other",
             "parts_drawn_the_wrong_way", "parts_off_their_rail", "sections_still_a_lattice",
             "symbol_faults")
    return {k: rep.get(k) for k in ("verdict", "readable", "netlist_identical", "picture", "review",
                                    "parts", "wire_segments", "sections", "declared", "pinouts",
                                    "without_pinout", "pins_left_open")} | {
        "problems": {k: rep[k] for k in lists if rep.get(k)},
        "drawn": {k: v for k, v in drawn.items() if k in ("frames", "wired_nets", "labelled_nets",
                                                          "unroutable_nets", "crowded_pins")},
        "next": design.status(project_dir)["next"]}


# ── layout (stage 4) ──

def start_layout(project_dir: str) -> dict:
    """Check that the layout may start: the schematic review is accepted and the schematic is
    unchanged since. Call before any layout work; the layout tools call it too."""
    s = design.require_stage(project_dir, 4)
    return {"stage": s["stage"], "next": s["next"]}


def start_board(project_dir: str, stackup: list, outline: list, source: str = "") -> dict:
    """Create the board (stage 4): its stackup and its outline. Refused until the schematic
    review is accepted. stackup: [{name, role ("conductor" or "dielectric"), thickness_mm,
    material}] ordered top to bottom, where material is a name the simulator knows ("Copper",
    "FR_4", "Rogers_RO4350", "SolderMask"); the conductor names ("top", "bottom", "in1") are
    what traces and pours are routed on. outline: [[x_mm, y_mm], ...], at least three points.
    ``source``: the fabricator document the stackup was taken from. Replaces any board there."""
    design.require_stage(project_dir, 4)
    stack = Stackup([StackLayer(**l) for l in stackup], source)
    return open_backend(project_dir).start_board(stack, [tuple(p) for p in outline]) |         {"next": design.status(project_dir)["next"]}


def place_parts(project_dir: str, placements: list) -> dict:
    """Put footprints on the board (stage 4): [{ref, x_mm, y_mm, angle, side ("top"/"bottom")}].
    Every ref must be on the schematic. Placing a ref again moves it. Parts whose component has
    no footprint come back in ``without_footprint``: give that component a cell with a layout
    view, do not leave it off the board."""
    design.require_stage(project_dir, 4)
    places = [Placement(**p) for p in placements]
    return open_backend(project_dir).place(places) | {"next": design.status(project_dir)["next"]}


def route_board(project_dir: str, traces: list | None = None, vias: list | None = None,
                pours: list | None = None) -> dict:
    """Add copper to the board (stage 4). traces: [{net, layer, points [[x_mm, y_mm], ...],
    width_mm}]; vias: [{net, x_mm, y_mm, drill_mm, pad_mm}]; pours: [{net, layer, outline
    [[x_mm, y_mm], ...]}]. ``layer`` is a conductor name from the stackup. Copper adds to what
    is already there."""
    design.require_stage(project_dir, 4)
    b = open_backend(project_dir)
    return b.add_copper([Trace(**t) for t in (traces or [])],
                        [ViaPlacement(**v) for v in (vias or [])],
                        [Pour(**p) for p in (pours or [])]) | {"next": design.status(project_dir)["next"]}


# ── manufacturing outputs (stage 6) ──

def export_bom(project_dir: str, output: str = "", group: bool = True,
               fields: list | None = None) -> dict:
    """Write the bill of materials from the schematic as CSV, one line per distinct part
    (same MPN, value and footprint), with every designator enumerated. ``output`` defaults
    to ``iteration<N>/reports/bom.csv``. Allowed from stage 2, once a schematic exists.

    Read ``without_mpn`` and ``placeholder_mpn`` before using the file: a line with no part
    number cannot be ordered, and a placeholder (TBD..., DNP...) is worse because it looks
    orderable. ``every_line_has_a_part_number`` says only that -- not that the parts are
    correct, available, or accepted by any assembler."""
    from .core import manufacture
    from .core.project import Folders
    design.require_stage(project_dir, 2)
    backend = open_backend(project_dir)
    if not backend.has_schematic():
        raise ValueError(f"no schematic in {project_dir}: build it first (build_schematic)")
    root = Path(project_dir)
    out = Path(output) if output else Folders.latest(root).make().reports / "bom.csv"
    cfg = config(root)
    name = ":".join(x for x in (cfg.get("library"), cfg.get("cell")) if x)
    return manufacture.write_bom(backend.components(), out,
                                 fields=tuple(fields) if fields else manufacture.DEFAULT_FIELDS,
                                 group=group, design_name=name)


def read_board(project_dir: str) -> dict:
    """The board as the backend reads it: stackup, outline, placed footprints and copper."""
    return open_backend(project_dir).read_board()


TOOLS = [create_project, write_spec, write_part_selection, write_schematic_review, approve_record,
         render_schematic,
         design_status, read_schematic, build_schematic, set_part_fields, fetch_part_data, verify,
         start_layout, start_board, place_parts, route_board, read_board, pin_positions,
         export_bom, review_sheet, arrange_schematic, run_template]
