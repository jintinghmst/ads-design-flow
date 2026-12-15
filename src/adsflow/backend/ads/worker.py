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


def _design(req: dict, view: str, create: bool):
    _, db_uu = _de()
    ws = _workspace(req)
    lib = _library(req, ws)
    name = f"{lib}:{req['cell']}:{view}"
    try:
        return db_uu.open_design(name)
    except Exception:
        if not create:
            raise
        return db_uu.create_schematic(name)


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


def _connect(design, inst, pins: dict[str, str], stub: float = 0.5):
    """Wire every pin to its net by a short labelled wire (a wire label sets the net); ground
    nets end on a GROUND symbol."""
    _, db_uu = _de()
    for term in inst.inst_terms:
        key = str(term.term_number) if term.is_numbered else term.term_name
        net = pins.get(key)
        if net is None:
            continue
        for pin in term.inst_pins:
            x, y = _xy(pin.snap_point)
            if net in GROUND_NETS:
                design.add_instance(db_uu.LCVName("ads_rflib", "GROUND", "symbol"), (x, y - stub), angle=-90)
                design.add_wire([(x, y), (x, y - stub)])
            else:
                wire = design.add_wire([(x, y), (x, y + stub)])
                wire.add_wire_label(net)


def build_schematic(req: dict) -> dict:
    """req: workspace, library, cell, components [{ref, value, model "lib:cell", fields, pins
    {number: net}, value_param}]. Replaces the cell's schematic."""
    de, db_uu = _de()
    design = _design(req, "schematic", create=True)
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
    design = _design(req, "schematic", create=False)
    comps = []
    for inst in design.instances:
        if inst.cell_name in SIM_CELLS:
            continue
        pins = {}
        for term in inst.inst_terms:
            key = str(term.term_number) if term.is_numbered else term.term_name
            net = term.net.name if term.net is not None else ""
            pins[key] = "GND" if net in GROUND_NETS else net
        value = ""
        for p in ("R", "L", "C"):
            try:
                value = inst.parameters[p].value
                break
            except Exception:
                pass
        fields = {}
        try:
            for prop in inst.props:                                   # UNVERIFIED: iterating props
                fields[prop.name] = str(prop.value)
        except Exception:
            pass
        comps.append({"ref": inst.name, "value": value, "model": f"{inst.lib_name}:{inst.cell_name}",
                      "fields": fields, "pins": pins})
    return {"components": comps}


def set_fields(req: dict) -> dict:
    de, _ = _de()
    design = _design(req, "schematic", create=False)
    with de.db.Transaction(design) as tr:
        inst = design.instances[req["ref"]]
        for key, v in req["fields"].items():
            _set_prop(inst, key, str(v))
        tr.commit()
    design.save_design()
    return {"ref": req["ref"]}


def transient(req: dict) -> dict:
    """req: workspace, library, cell (the testbench cell), placed [{kind, name, model, pins, params}],
    tran {name, params}, out_dir. Builds the testbench schematic, generates its netlist, runs the
    circuit simulator and saves every node voltage to out_dir/<cell>.npz."""
    import numpy as np
    de, db_uu = _de()
    from keysight.edatoolbox import ads
    import keysight.ads.dataset as dataset
    design = _design(req, "schematic", create=True)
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
    design = _design(req | {"cell": "adsflow_doctor"}, "schematic", create=True)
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
