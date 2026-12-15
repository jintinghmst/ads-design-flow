"""The ADS worker: runs under ADS's bundled Python (``$HPEESOF_DIR/tools/python``), reads one JSON
request on stdin, does it with Keysight's Python API, and writes one JSON reply on stdout.

It imports only the standard library, numpy and Keysight's packages, so it does not depend on
the server's environment. Importing ``keysight.ads.de`` checks out the Schematic and Layout
licences for the life of this process (Keysight: "Licensing").

API sources (ADS 2025 Update 2 Python docs, build 620): workspaces and libraries (ex_workspace),
instances, parameters and wires (ex_create_schematic, ex_lpf), pin snap points, wire labels and
transactions (concepts/connectivity), properties (ex_properties), netlist, simulation and datasets
(ex_create_sim_and_plot). Calls marked UNVERIFIED are not in those examples.
"""
from __future__ import annotations

import hashlib
import json
import math
import sys
import traceback
from pathlib import Path

GROUND_NETS = {"0", "GND", "gnd", "gnd!"}
SIM_CELLS = {"GROUND", "Tran", "AC", "S_Param", "VAR", "Term"}


def _de():
    import keysight.ads.de as de
    from keysight.ads.de import db_uu
    return de, db_uu


def _workspace(req: dict):
    de, _ = _de()
    path = Path(req["workspace"])
    if de.workspace_is_open():
        ws = de.active_workspace()
        if Path(ws.path) == path:
            return ws
        de.close_workspace()
    if not path.exists():
        ws = de.create_workspace(path)
        ws.open()
        return ws
    return de.open_workspace(path)


def _library(req: dict, ws):
    de, _ = _de()
    lib, path = req["library"], Path(req["workspace"]) / req["library"]
    if not path.exists():
        de.create_new_library(lib, path)
        ws.add_library(lib, path, de.LibraryMode.SHARED)
    return lib


READ, REPLACE, EDIT = "read", "replace", "edit"


def _design(req: dict, view: str, mode: str = READ, create: bool = False):
    """The cell's design, opened for what is about to be done to it.

    ADS's three design modes do not mean what their names suggest:

    - ``READ_ONLY`` (the default of ``open_design``) shows the contents but ``save_design``
      then fails with "Attempt to save a read-only design";
    - ``WRITE`` opens an **empty** design -- it replaces what is on disk, so anything not
      redrawn before the save is lost;
    - ``APPEND`` is the one that opens the existing contents for editing.

    So ``REPLACE`` is only for a design this call draws in full, and every incremental edit
    uses ``EDIT``. A missing design is created rather than opened; it is never created
    silently in place of one that exists, because that would quietly empty it."""
    de, db_uu = _de()
    ws = _workspace(req)
    lib = _library(req, ws)
    name = f"{lib}:{req['cell']}:{view}"
    if not de.cellview_exists(lib, req["cell"], view):
        if not create:
            raise ValueError(f"{name}: no such design")
        return db_uu.create_layout(name) if view == "layout" else db_uu.create_schematic(name)
    modes = {READ: de.db.DesignMode.READ_ONLY, REPLACE: de.db.DesignMode.WRITE,
             EDIT: de.db.DesignMode.APPEND}
    return db_uu.open_design(name, modes[mode])


def _xy(p):
    return (p.x, p.y) if hasattr(p, "x") else (float(p[0]), float(p[1]))


def _set_param(inst, name: str, value: str):
    names = list(inst.parameters.keys()) if hasattr(inst.parameters, "keys") else None
    try:
        inst.parameters[name].value = value
    except Exception as e:
        raise ValueError(f"{inst.cell_name}: no parameter {name!r} (component parameters: {names}); "
                         f"fix backend/ads/components.py") from e


def _set_prop(inst, key: str, value: str):
    de, _ = _de()
    found = inst.props.find(key)
    if found is not None:
        found.value = value
    else:
        de.db.StringProp.create(inst, key, value)


def _stubs(inst, stub: float) -> tuple[float, float, float]:
    """Where a pin's stub wire may go: the centre of the symbol's pins and how far a stub may
    reach. A stub must leave the symbol outward and stop short of the nearest other pin --
    SDD2P's four pins sit 0.25 apart, so a 0.5 stub from one runs straight through its
    neighbour and shorts the two nets together."""
    pts = [_xy(pin.snap_point) for term in inst.inst_terms for pin in term.inst_pins]
    if not pts:
        return 0.0, 0.0, stub
    cx = sum(x for x, _ in pts) / len(pts)
    cy = sum(y for _, y in pts) / len(pts)
    gaps = [math.dist(a, b) for i, a in enumerate(pts) for b in pts[i + 1:]]
    return cx, cy, min([stub] + [0.4 * g for g in gaps if g > 0])


def _connect(design, inst, pins: dict[str, str], stub: float = 0.5):
    """Wire every pin to its net by a short labelled wire (a wire label sets the net); ground
    nets end on a GROUND symbol, whose own pin sits at its origin."""
    _, db_uu = _de()
    cx, cy, reach = _stubs(inst, stub)
    for term in inst.inst_terms:
        key = str(term.term_number) if term.is_numbered else term.term_name
        net = pins.get(key)
        if net is None:
            continue
        for pin in term.inst_pins:
            x, y = _xy(pin.snap_point)
            dx, dy = x - cx, y - cy
            if dx == 0.0 and dy == 0.0:                    # a lone pin: leave downward
                dx, dy = 0.0, -1.0
            if abs(dx) >= abs(dy):
                ex, ey = x + math.copysign(reach, dx), y
            else:
                ex, ey = x, y + math.copysign(reach, dy)
            if net in GROUND_NETS:
                design.add_instance(db_uu.LCVName("ads_rflib", "GROUND", "symbol"), (ex, ey), angle=-90)
                design.add_wire([(x, y), (ex, ey)])
            else:
                wire = design.add_wire([(x, y), (ex, ey)])
                wire.add_wire_label(net)


def build_schematic(req: dict) -> dict:
    """req: workspace, library, cell, components [{ref, value, model "lib:cell", fields, pins
    {number: net}, value_param}]. Replaces the cell's schematic."""
    de, db_uu = _de()
    design = _design(req, "schematic", REPLACE, create=True)
    with de.db.Transaction(design) as tr:
        design.clear_design()
        for k, c in enumerate(req["components"]):
            lib, cell = c["model"].split(":", 1)
            inst = design.add_instance(db_uu.LCVName(lib, cell, "symbol"), ((k % 8) * 4.0, -(k // 8) * 4.0),
                                       name=c["ref"], angle=0)
            if c.get("value_param") and c.get("value"):
                _set_param(inst, c["value_param"], c["value"])
            for key, v in (c.get("fields") or {}).items():
                _set_prop(inst, key, str(v))
            _connect(design, inst, c.get("pins") or {})
        tr.commit()
    design.save_design()
    return {"components": len(req["components"])}


def read_schematic(req: dict) -> dict:
    design = _design(req, "schematic", READ)
    comps = []
    for inst in design.instances:
        if inst.cell_name in SIM_CELLS:
            continue
        pins = {}
        for term in inst.inst_terms:
            key = str(term.term_number) if term.is_numbered else term.term_name
            net = term.net.name if term.net is not None else ""
            pins[key] = "GND" if net in GROUND_NETS else net
        # an R/L/C cell's value is the parameter named after the cell: ads_rflib:L carries both
        # "L" and an "R" (its series resistance), so scanning R, L, C in order reads the wrong one
        value = ""
        for p in ([inst.cell_name] if inst.cell_name in ("R", "L", "C") else ["R", "L", "C"]):
            try:
                value = inst.parameters[p].value
                if value:
                    break
            except Exception:
                pass
        fields = {}
        try:
            for prop in inst.props:
                fields[prop.name] = str(prop.value)
        except Exception:
            pass
        comps.append({"ref": inst.name, "value": value, "model": f"{inst.library_name}:{inst.cell_name}",
                      "fields": fields, "pins": pins})
    return {"components": comps}


def set_fields(req: dict) -> dict:
    de, _ = _de()
    design = _design(req, "schematic", EDIT)
    with de.db.Transaction(design) as tr:
        inst = design.instances[req["ref"]]
        for key, v in req["fields"].items():
            _set_prop(inst, key, str(v))
        tr.commit()
    design.save_design()
    return {"ref": req["ref"]}


# ── the board (stage 4) ───────────────────────────────────────────────────────
# ADS keeps a board in two places: a *substrate* (the stackup Momentum and PIPro read) and the
# *layout* view (the copper). The stackup's conductor layers are bound to drawing layers by
# number, so a trace drawn on "cond2" is the copper of whichever stack layer carries number 2.

SUBSTRATE = "adsflow_stack"
STD_CONDUCTOR_LAYERS = ("cond", "cond2")        # the standard ADS tech's two conductor layers


def _tech(req: dict, ws):
    """The library's layout technology, created on first use. A new library has none, and
    ``lib.tech`` raises until ``create_layout_tech_std_ads`` has run."""
    de, _ = _de()
    lib = ws.open_library(_library(req, ws))
    try:
        return lib, lib.tech
    except Exception:
        lib.create_layout_tech_std_ads("millimeter", 1000)
        return lib, lib.tech


def _layer_ids(tech, conductors: list[str]) -> dict[str, object]:
    """A drawing LayerId per conductor layer of the stackup. The first two use the standard
    tech's own conductor layers; deeper ones get a physical layer of their own."""
    _, db_uu = _de()
    purpose = tech.find_purpose("drawing").number
    ids = {}
    for i, name in enumerate(conductors):
        if i < len(STD_CONDUCTOR_LAYERS):
            layer = tech.find_layer(STD_CONDUCTOR_LAYERS[i])
        else:
            layer = tech.find_layer(name)
            if layer is None:
                layer = tech.create_physical_layer(name, 100 + i)
        ids[name] = db_uu.LayerId(layer.number, purpose)
    return ids


def _layer_numbers(tech, conductors: list[str]) -> dict[str, int]:
    return {n: (tech.find_layer(STD_CONDUCTOR_LAYERS[i]).number if i < len(STD_CONDUCTOR_LAYERS)
                else tech.find_layer(n).number) for i, n in enumerate(conductors)}


def _build_substrate(lib, stackup: list[dict], numbers: dict[str, int]) -> dict:
    """The stackup as an ADS substrate: dielectrics as materials, conductors as layers bound to
    the drawing layer they are routed on, and a plated via through the whole board."""
    import keysight.ads.subst as s
    from keysight.ads.de import tech as detech
    # seed the library with Keysight's material catalogue (FR_4, Copper, Rogers, ...) so a
    # stackup may name any of them
    s.save_materials(str(Path(lib.path) / "materials.matdb"), s.copy_predefined_materials())
    if s.substrate_exists(lib, SUBSTRATE):
        s.delete_substrate(lib, SUBSTRATE)
    sub = s.create_substrate_from_template(lib, SUBSTRATE)
    sub.interfaces[0].remove_cover()            # an open board, not a shielded box

    dielectrics = [l for l in stackup if l["role"] == "dielectric"]
    conductors = [l for l in stackup if l["role"] == "conductor"]
    # the template gives one dielectric and one conductor; add what the stackup needs beyond that
    for _ in range(len(dielectrics) - len(sub.materials) + 1):
        sub.insert_material_and_interface_below(len(sub.materials) - 1)
    for i, d in enumerate(dielectrics):
        m = sub.materials[i]
        m.material_name, m.thickness, m.thickness_unit = d["material"], d["thickness_mm"], s.Unit.MILLIMETER
    for i, c in enumerate(conductors):
        layer = sub.layers[i] if i < len(sub.layers) else sub.insert_layer(i + 1, detech.ProcessRole.CONDUCTOR)
        layer.layer_number = numbers[c["name"]]
        layer.material_name, layer.thickness = c["material"], c["thickness_mm"]
        layer.thickness_unit = s.Unit.MILLIMETER
    if len(conductors) > 1:
        via = sub.insert_conductor_via(1, len(sub.interfaces) - 1)
        via.material_name = conductors[0]["material"]
    s.save_substrate(lib, SUBSTRATE)
    return {"substrate": SUBSTRATE,
            "layers": [(l.layer_number, l.material_name, l.thickness) for l in sub.layers]}


def start_board(req: dict) -> dict:
    """req: workspace, library, cell, stackup [{name, role, thickness_mm, material}], outline
    [[x, y]]. Creates the substrate and an empty layout view with the board outline."""
    de, db_uu = _de()
    ws = _workspace(req)
    lib, tech = _tech(req, ws)
    conductors = [l["name"] for l in req["stackup"] if l["role"] == "conductor"]
    numbers = _layer_numbers(tech, conductors) if len(conductors) <= len(STD_CONDUCTOR_LAYERS) else {}
    if not numbers:                              # deeper boards need their own physical layers
        _layer_ids(tech, conductors)
        numbers = _layer_numbers(tech, conductors)
    subst = _build_substrate(lib, req["stackup"], numbers)

    design = _design(req, "layout", REPLACE, create=True)
    with de.db.Transaction(design) as tr:
        design.clear_design()
        outline = [tuple(p) for p in req["outline"]]
        if outline:
            ids = _layer_ids(tech, conductors)
            design.add_polygon(ids[conductors[0]], outline)   # the board edge, as drawn copper
        tr.commit()
    design.save_design()
    return {"substrate": subst, "outline_points": len(req["outline"]), "conductors": conductors}


def place(req: dict) -> dict:
    """req: ..., placements [{ref, x_mm, y_mm, angle, side, model}]. Places each component's
    layout view. A component whose cell has no layout view is reported, not guessed at."""
    de, db_uu = _de()
    design = _design(req, "layout", EDIT, create=True)
    placed, missing = [], []
    with de.db.Transaction(design) as tr:
        for p in req["placements"]:
            lib, cell = p["model"].split(":", 1)
            if not de.cellview_exists(lib, cell, "layout"):
                missing.append({"ref": p["ref"], "model": p["model"]})
                continue
            existing = None
            try:
                existing = design.instances[p["ref"]]
            except Exception:
                pass
            if existing is not None:
                existing.delete_object()                      # a move is a replace
            angle = float(p.get("angle") or 0.0)
            inst = design.add_instance(db_uu.LCVName(lib, cell, "layout"),
                                       (float(p["x_mm"]), float(p["y_mm"])), name=p["ref"], angle=angle)
            if (p.get("side") or "top") == "bottom":
                try:
                    inst.orient = db_uu.Orientation.MX
                except Exception:
                    pass                                      # mirrored placement is cosmetic here
            placed.append(p["ref"])
        tr.commit()
    design.save_design()
    return {"placed": placed, "without_footprint": missing}


def add_copper(req: dict) -> dict:
    """req: ..., conductors [name], traces [{net, layer, points, width_mm}], vias [{net, x_mm,
    y_mm, drill_mm, pad_mm}], pours [{net, layer, outline}]."""
    de, db_uu = _de()
    ws = _workspace(req)
    _, tech = _tech(req, ws)
    ids = _layer_ids(tech, req["conductors"])
    design = _design(req, "layout", EDIT, create=True)
    counts = {"traces": 0, "vias": 0, "pours": 0}
    with de.db.Transaction(design) as tr:
        for t in req.get("traces") or []:
            if t["layer"] not in ids:
                raise ValueError(f"trace on unknown layer {t['layer']!r}; the stackup has {list(ids)}")
            design.add_path(ids[t["layer"]], [tuple(p) for p in t["points"]], width=float(t["width_mm"]))
            counts["traces"] += 1
        for p in req.get("pours") or []:
            if p["layer"] not in ids:
                raise ValueError(f"pour on unknown layer {p['layer']!r}; the stackup has {list(ids)}")
            design.add_polygon(ids[p["layer"]], [tuple(q) for q in p["outline"]])
            counts["pours"] += 1
        for i, v in enumerate(req.get("vias") or []):
            ps = tech.create_padstack(f"adsflow_via_{v['drill_mm']:g}_{v['pad_mm']:g}".replace(".", "p"))
            design.add_through_via(ps, (float(v["x_mm"]), float(v["y_mm"])), name=f"V{i + 1}")
            counts["vias"] += 1
        tr.commit()
    design.save_design()
    return counts


def read_board(req: dict) -> dict:
    """The layout as ADS holds it: placed footprints and how much copper is on each layer."""
    de, db_uu = _de()
    design = _design(req, "layout", READ)
    placements, vias = [], []
    for inst in design.instances:
        x, y = _xy(inst.origin) if hasattr(inst, "origin") else (0.0, 0.0)
        if isinstance(inst, db_uu.PCBVia):        # a via is an instance too (ads_builtin:via)
            vias.append({"name": inst.name, "x_mm": x, "y_mm": y})
            continue
        placements.append({"ref": inst.name, "model": f"{inst.library_name}:{inst.cell_name}",
                           "x_mm": x, "y_mm": y})
    shapes: dict[str, int] = {}
    for sh in design.shapes:
        key = str(getattr(sh, "shape_type", "")) or type(sh).__name__
        shapes[key] = shapes.get(key, 0) + 1
    return {"placements": placements, "vias": vias, "shapes": shapes}


def transient(req: dict) -> dict:
    """req: workspace, library, cell (the testbench cell), placed [{kind, name, model, pins, params}],
    tran {name, params}, out_dir. Builds the testbench schematic, generates its netlist, runs the
    circuit simulator and saves every node voltage to out_dir/<cell>.npz."""
    import numpy as np
    de, db_uu = _de()
    from keysight.edatoolbox import ads
    import keysight.ads.dataset as dataset
    design = _design(req, "schematic", REPLACE, create=True)
    with de.db.Transaction(design) as tr:
        design.clear_design()
        for k, e in enumerate(req["placed"]):
            lib, cell = e["model"].split(":", 1)
            inst = design.add_instance(db_uu.LCVName(lib, cell, "symbol"), ((k % 10) * 4.0, -(k // 10) * 4.0),
                                       name=e["name"], angle=0)
            for p, v in e["params"].items():
                _set_param(inst, p, v)
            _connect(design, inst, e["pins"])
        t = req["tran"]
        lib, cell = t["model"].split(":", 1)
        tr_inst = design.add_instance(db_uu.LCVName(lib, cell, "symbol"), (0.0, 8.0), name=t["name"], angle=0)
        for p, v in t["params"].items():
            _set_param(tr_inst, p, v)
        tr.commit()
    design.save_design()
    out = Path(req["out_dir"])
    out.mkdir(parents=True, exist_ok=True)
    netlist = design.generate_netlist()
    (out / f"{req['cell']}.net").write_text(netlist, encoding="utf-8")
    ads.CircuitSimulator().run_netlist(netlist, output_dir=str(out))
    data = dataset.open(out / f"{req['cell']}.ds")
    frame = data[f"{t['name']}.TRAN"].to_dataframe().reset_index()     # UNVERIFIED: block name for Tran
    arrays = {str(c): np.real(frame[c].to_numpy()).astype(float) for c in frame.columns}
    path = out / f"{req['cell']}.npz"
    np.savez(path, **arrays)
    return {"npz": str(path), "netlist": str(out / f"{req['cell']}.net"), "columns": list(arrays)}


def doctor(req: dict) -> dict:
    """Versions and the parameters of every component the backend places (to correct
    components.py on a new ADS release)."""
    de, db_uu = _de()
    out = {"python": sys.version, "is_pde_app": bool(de.is_pde_app()), "components": {}}
    for k in ("version", "__version__"):
        if hasattr(de, k):
            out["de_version"] = str(getattr(de, k))
    design = _design(req | {"cell": "adsflow_doctor"}, "schematic", REPLACE, create=True)
    with de.db.Transaction(design) as tr:
        design.clear_design()
        for i, (lib, cell) in enumerate(req["probe"]):
            try:
                inst = design.add_instance(db_uu.LCVName(lib, cell, "symbol"), (i * 4.0, 0.0), angle=0)
                names = list(inst.parameters.keys()) if hasattr(inst.parameters, "keys") \
                    else [p.name for p in inst.parameters]
                out["components"][f"{lib}:{cell}"] = names
            except Exception as e:
                out["components"][f"{lib}:{cell}"] = f"ERROR {type(e).__name__}: {e}"
        tr.commit()
    return out


OPS = {"build_schematic": build_schematic, "read_schematic": read_schematic, "set_fields": set_fields,
       "start_board": start_board, "place": place, "add_copper": add_copper, "read_board": read_board,
       "transient": transient, "doctor": doctor}


def main() -> None:
    req = json.loads(sys.stdin.read())
    try:
        reply = {"ok": True, "result": OPS[req["op"]](req)}
    except Exception as e:
        reply = {"ok": False, "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()}
    sys.stdout.write("\n@@ADSFLOW@@" + json.dumps(reply) + "\n")


if __name__ == "__main__":
    main()


def tree_hash(path: Path) -> str | None:                        # used by the server side, stdlib only
    path = Path(path)
    if not path.is_dir():
        return None
    h = hashlib.sha256()
    for f in sorted(p for p in path.rglob("*") if p.is_file()):
        h.update(f.relative_to(path).as_posix().encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:12]
