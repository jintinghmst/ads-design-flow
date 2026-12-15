# ADS backend: what is confirmed, what is not

The ADS backend (`src/adsflow/backend/ads/`) was written from Keysight's ADS Python API
documentation for **ADS 2025 Update 2 (build 620)**, read on 2026-12-15. No newer build of those
pages was found. Nothing has yet run against a real installation. On the first ADS 2027 machine:

1. set `HPEESOF_DIR` to the ADS installation;
2. run `adsflow-doctor` and fix every row it lists in `backend/ads/components.py`;
3. run `pytest -m ads` (schematic round trip, then the buck testbench in ADS Transient);
4. update the tables below.

## Confirmed from Keysight's examples

| Call | Source page |
|---|---|
| `import keysight.ads.de as de`; `from keysight.ads.de import db_uu`; standalone ("automation") use outside the GUI; `de.is_pde_app()` | concepts/execution |
| Importing `keysight.ads.de` holds Schematic and Layout licences for the whole Python session | intro/licensing |
| `de.workspace_is_open()`, `de.close_workspace()`, `de.create_workspace(path)`, `workspace.open()`, `de.open_workspace(path)`, `de.active_workspace()` | ex_workspace, ex_lpf |
| `de.create_new_library(name, path)`, `workspace.add_library(name, path, de.LibraryMode.SHARED)` | ex_workspace |
| `db_uu.create_schematic("lib:cell:schematic")`, `db_uu.open_design(name)`, `design.clear_design()`, `design.save_design()` | ex_lpf, ex_traversing_hierarchy |
| `design.add_instance(db_uu.LCVName(lib, cell, "symbol"), (x, y), name=..., angle=...)` | ex_create_schematic |
| `ads_rflib` `R`, `L`, `C` (parameters `R`, `L`, `C`), `GROUND`; values as strings with units ("3.0 kOhm") | ex_create_schematic, ex_create_sim_and_plot |
| `with de.db.Transaction(design) as tr: ... tr.commit()` around connectivity edits | concepts/connectivity |
| `inst.inst_terms` (`is_numbered`, `term_number`, `term_name`, `net`, `inst_pins`), `pin.snap_point`, `design.add_wire([...])`, `wire.add_wire_label(net)` | concepts/connectivity |
| `design.instances["C1"]`, iteration over `design.instances`, `inst.cell_name`, `inst.props`, `inst.props.find(key)`, `de.db.StringProp.create(inst, key, value)` | ex_properties, concepts/connectivity |
| `design.generate_netlist()`, `from keysight.edatoolbox import ads; ads.CircuitSimulator().run_netlist(netlist, output_dir=...)`, `keysight.ads.dataset.open(Path(out/"<cell>.ds"))`, `data["AC1.AC"].to_dataframe().reset_index()` | ex_create_sim_and_plot |

## Not yet confirmed

| Item | Where | How it will be settled |
|---|---|---|
| Parameter names of `V_DC`, `VtPulse`, `Diode`, `Diode_Model`, `SDD2P`, `Tran`; `InitCond` on `L` and `C` | `components.py` | `adsflow-doctor` lists the real names |
| `SDD2P` pin numbering (1, 2 = port 1; 3, 4 = port 2) and the equation syntax `_v1`, `_v2`, `min`, `max` | `session.render` | buck testbench test in ADS |
| The dataset block for a transient (`Tran1.TRAN`) and its column names (node labels, `time`) | `worker.transient`, `session.transient` | buck testbench test |
| Whether `CircuitSimulator` runs in automation mode (the example runs it inside the GUI only, for plotting) | `worker.transient` | buck testbench test |
| Iterating `inst.props` for name/value; `inst.lib_name`; `inst.parameters.keys()` | `worker.read_schematic`, `doctor` | schematic round-trip test |
| Ground: a `GROUND` symbol on a pin stub joins net `0`; the net name read back for ground | `worker._connect` | schematic round-trip test |
| A `layout` view folder means a laid-out board (not created empty with the schematic) | `session.board_laid_out` | first layout |
| The bundled interpreter at `$HPEESOF_DIR/tools/python` | `session.ads_python` | `adsflow-doctor` |
| Whether the ADS 2027 API differs from 2025 Update 2 (build 620) | everything above | `adsflow-doctor` and `pytest -m ads` |
| `keysight.edatoolbox` beyond `ads.CircuitSimulator` | — | ADS 2027 docs on the machine |
| PIPro DC/AC and Momentum automation from Python; Gerber/ODB++ export | Phase 4 | ADS 2027 docs on the machine |
| Keysight `ads-mcp` (8 tools, stdio) | — | ADS 2027 installation |

## Licensing

Importing `keysight.ads.de` holds the Schematic and Layout licences for the whole Python
session, so the worker runs one request per process and releases them when it exits. Transient
needs its own licence feature (W3023E replaced W2310EP). ADS 2027 needs FlexNet 11.19.8.5,
codeword 2026.02, and a licence bound to a physical network adapter.
