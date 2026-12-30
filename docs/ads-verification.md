# ADS backend: what is confirmed, what is not

The ADS backend (`src/adsflow/backend/ads/`) was written from Keysight's ADS Python API
documentation for **ADS 2025 Update 2 (build 620)** and has now been run against a real
installation: **ADS 2026, `keysight.ads.de` build 630**, on 2026-12-15, with `adsflow-doctor`,
the schematic round trip and a buck switching testbench in ADS Transient.

Everything the stage 1-3 flow needs is confirmed. What the first run corrected is listed under
[What the first run changed](#what-the-first-run-changed); the remaining gaps are layout,
extraction and manufacturing output (stages 4-6).

To repeat the check on another machine or release:

1. set `HPEESOF_DIR` to the ADS installation (here `C:\Program Files\Keysight\ADS2026`);
2. run `adsflow-doctor`, which must end `every component and parameter the backend uses exists`;
3. run `pytest -m ads`;
4. update the tables below.

## Confirmed

| Call | Source |
|---|---|
| `import keysight.ads.de as de`; `from keysight.ads.de import db_uu`; standalone use outside the GUI (`de.is_pde_app()` is `False`) | run on ADS 2026 |
| Importing `keysight.ads.de` holds Schematic and Layout licences for the whole Python session | intro/licensing |
| ADS's own interpreter at `$HPEESOF_DIR/tools/python/python.exe` (CPython 3.13.2, numpy 2.2.3) | run on ADS 2026 |
| `keysight.ads.de` refuses to import unless `HPEESOF_DIR` is set, whichever interpreter runs it | run on ADS 2026 |
| `de.workspace_is_open()`, `de.close_workspace()`, `de.create_workspace(path)`, `workspace.open()`, `de.open_workspace(path)`, `de.active_workspace()` | run on ADS 2026 |
| `de.create_new_library(name, path)`, `workspace.add_library(name, path, de.LibraryMode.SHARED)` | run on ADS 2026 |
| `db_uu.create_schematic("lib:cell:schematic")`, `design.clear_design()`, `design.save_design()` | run on ADS 2026 |
| `db_uu.open_design(name, mode)` with `de.db.DesignMode` of `READ_ONLY` (0, the default), `WRITE` (1) or `APPEND` (2). **The names mislead**: `WRITE` opens an *empty* design and replaces what is on disk at the next save, and `APPEND` is the mode that opens existing contents for editing | run on ADS 2026 |
| `de.cellview_exists(lib, cell, view)` -- three separate arguments, not a tuple | run on ADS 2026 |
| `ws.libraries`, `ws.library_names`, `ws.writable_library_names`, `lib.is_writable`; a library added once stays writable when the workspace is reopened | run on ADS 2026 |
| `design.add_instance(db_uu.LCVName(lib, cell, "symbol"), (x, y), name=..., angle=...)` | run on ADS 2026 |
| `with de.db.Transaction(design) as tr: ... tr.commit()` around connectivity edits | run on ADS 2026 |
| `inst.inst_terms` (`is_numbered`, `term_number`, `net`, `inst_pins`); `term_name` **raises** on a numbered terminal, so it may only be read when `is_numbered` is false | run on ADS 2026 |
| `pin.snap_point` (`.x`, `.y`), `design.add_wire([...])`, `wire.add_wire_label(net)`; a wire label is what sets the net | run on ADS 2026 |
| A `GROUND` symbol's pin sits at the symbol's own origin, so placing it at the end of a pin stub grounds that pin | run on ADS 2026 |
| `angle=` on `add_instance` turns the symbol anticlockwise, and the pins read back through `inst_terms`/`snap_point` follow it | run on ADS 2026 |
| A symbol's own orientation, read by placing one instance at angle 0 and taking its pin snap points relative to the placement point (`worker._pin_geometry`) | run on ADS 2026 |
| **Every two-pin symbol measured is drawn lying down**, pin 1 left and pin 2 right, 1.0 apart: `ads_rflib` `R`, `L`, `C`, `Diode` and `ads_sources` `V_DC`. This is a fact about ADS 2026, not a rule -- the backend measures rather than tabulating it, so a symbol drawn the other way is turned correctly instead of silently laid on its side | run on ADS 2026 |
| `inst.bbox` is the **bare symbol body** and excludes the instance's labels: 1.00 x 0.25 for `C`, 1.00 x 0.14 for `R`, 1.00 x 0.12 for `L`, 1.00 x 0.30 for `V_DC`, and the same turned through 90 degrees when the instance is. So `read_sheet` cannot yet see where a part's name and value are drawn, and `readability` does not check instance labels for stacking -- only sheet-level text. The arranged layout's pitches are chosen conservatively because of this, not measured | run on ADS 2026 |
| **Hierarchy works headless.** A schematic view takes hierarchy pins with the same calls the symbol generator uses: `design.add_pin_fig_for_term_type(TermType.INPUT_OUTPUT, (x, y))`, `design.find_or_add_net(name)` (the net a wire label of that name belongs to), `db_uu.ScalarTerm(net, name, TermType.INPUT_OUTPUT, number=n)`, `design.add_pin(term, fig)`. A cell with that schematic and a generated symbol, placed twice in a parent through `transient()`, netlists as `define drv ( pwm gh gl ) ... end drv` with `drv:X1 p a b` / `drv:X2 p c d`, simulates, and the parent's dataset carries the parent's net names; a 1 V pulse through the sub-cell's 10 Ohm into 1 kOhm read 0.99 V at every instance, so the ports are live | run on ADS 2026 (probe_hier.py) |
| Reading hierarchy back: the parent's `design.instances` lists the sub-cell instances as ordinary instances with `library_name`/`cell_name` of the sub-cell; the sub-cell's own schematic opens by `lib:cell:schematic` as any design does; an instance also carries `master`, `master_lcv_name`, `master_cell`, `effective_master_lcv_name` and `get_referenced_design_name` for a reader that descends. The schematic design also has `add_term`, `add_numbered_term`, `add_power_term`, `terms`, `find_term`, `get_hierarchy_for_netlist` -- unused and unverified | run on ADS 2026 |
| The library must be open before `create_symbol`/`create_schematic` in it (`_workspace` then `_library`, as `build_schematic` does); otherwise `Failed to get data for library ... not open` | run on ADS 2026 |
| A design in one workspace cannot instantiate a symbol from a library the workspace has not registered, even when the library is on disk: `add_instance` raises. Registering the same on-disk library with `ws.add_library(name, path, SHARED)` makes it resolve. Found when the geometry probe's scratch cell, in the machinery workspace, silently measured nothing for the symbols generated in the project library | run on ADS 2026 |
| A symbol drawn from a plan (`worker._draw_symbol_plan`: body polyline, title, and per pin a pin figure, a lead, name and number texts, `find_or_add_net` + `ScalarTerm` + `add_pin`) reads back through `read_sheet` with every pin exactly where the plan put it, connected or not, and a second build regenerates it in place (`open_design(WRITE)` then `clear_design()`) without stacking | run on ADS 2026 (test_a_declared_pinout_is_drawn_as_planned_and_read_back_so) |
| **Every pin figure of an instance carries a net.** A pin nothing is wired to reads back on an auto-named net (`N__7`) of its own, so a symbol with all its datasheet pins puts the sheet's open pins into `read_schematic` as nets; `session.components()` reports a pin whose auto-named net has no other member as unconnected (net `""`), and an auto-named net on two pins -- a wire nobody labelled -- stays | run on ADS 2026 |
| `find_or_add_net` refuses punctuation in a name: `Invalid character '/' in input name: TOUT/FLT`. The term names of a generated symbol are letters, digits and underscores (`core/pinout.symbol_plan`), and the datasheet's name is the text drawn | run on ADS 2026 |
| An ADS `Line` has no `points`, but **`shape.get_outline().points`** has its vertices (an L-shaped route reads back as three points); `shape.net.name` is its net and `shape.find_first_wire_label()` its label (an `AttrDisplay` with `text_string` and `bbox`), or None | run on ADS 2026 |
| An instance has `origin` (PointF), `orient` (`Orientation.R0/R90/R180/R270`, plus the MX/MY mirrors of OpenAccess; a part placed at angle -90 reads back `R270` with its body at (y, -x)), `bbox_annotation_only` (the box of its name and value labels) and `bbox_with_annotation`; `inst.props` are the fields set with `_set_prop` | run on ADS 2026 |
| **Symbol views are readable**, `ads_rflib`'s included: `db_uu.open_design("ads_rflib:C:symbol", READ_ONLY).shapes` gives `Line` (vertices via `get_outline().points`), `Arc` (`center` in schematic units, `radius` in database units -- 1920 for 0.075, so 25600 per unit -- `start_angle`, `stop_angle`, `angle` = the sweep anticlockwise), `Ellipse` (box), `Dot` (a pin marker; no outline) and, on generated symbols, `Text` (`text_string`, `bbox`, `text_height`, `alignment`, `orientation`, `font_name`). `worker._symbol_graphics` reads them so the picture draws ADS's own symbols | run on ADS 2026 (probe_symbols.py) |
| A `VAR` block's variables are one parameter, `inst.parameters["Variable Value"]`, whose `.value` is a list of `[name, value]` string pairs; assigning a new list of the same shape in `APPEND` mode and saving changes the values on the sheet (read back the same) | run on ADS 2026 (worker.template_run) |
| A sheet a person drew simulates as it is: `design.generate_netlist()` on its schematic view and `CircuitSimulator().run_netlist(netlist, output_dir)` run its own `Tran` controller; the dataset's block is `<Tran instance>.TRAN` and its columns are the named nets (`VLOAD`, `SW1`, ...), the sub-cells' internal nets (`CONTROL.ERROR.REF`) and the saved currents (`V_IN.i`). The template's 460 us at a 1 ns maximum step ran in 37 s | run on ADS 2026 |
| `ItPulse`'s (and `VtPulse`'s) `Width` is the time at the high level, the edges excluded, as SPICE's PW: with `Delay` 60 us, `Rise` = `Fall` = 18 us and `Width` 180 us the template's load reaches 38 A at 78 us and starts falling at 258 us, not 240 (read off its inductor-current sum, `CS1 + CS2`). The load's return node `LGND` sits 3.8 mV above ground at 38 A through `R_ret` = 0.1 mOhm, so `VLOAD` alone overstates the level at the load by that much; `VLOAD - LGND` is what the load and the remote sense see | run on ADS 2026 |
| The template's `Tran1.TRAN` block also carries the saved source current `V_IN.i` (negative while delivering) and the sub-cells' internal nets; a 10 mV series injection (`V_INJECT`) at 60-130 kHz leaves the regulated level unchanged to the fourth decimal, so the loop gain can be read as the phasor ratio across it | run on ADS 2026 |
| There is **no power-rail symbol** in ADS: `$HPEESOF_DIR/oalibs/itemmap.txt` has `GROUND`/`SYM_Ground` and nothing equivalent for a supply. `GLOBALNODE` exists and is **unverified**. Rails are drawn as labelled stubs, which is the ADS idiom | `itemmap.txt`, ADS 2026 |
| `design.instances["C1"]`, iteration over `design.instances`, `inst.cell_name`, `inst.view_name`, `inst.name` | run on ADS 2026 |
| `inst.library_name` is the instance's library (**not** `inst.lib_name`, which does not exist) | run on ADS 2026 |
| `inst.props` iterates, each with `.name` and `.value`; `inst.props.find(key)`; `de.db.StringProp.create(inst, key, value)` round-trips MPN / Manufacturer / LCSC | run on ADS 2026 |
| `inst.parameters.keys()`, `inst.parameters[name].value` for reading and writing | run on ADS 2026 |
| Values as strings with units: `"3.0 kOhm"`, `"22 uH"`, `"47 uF"`, `"1e-12 A"` | run on ADS 2026 |
| Every component and parameter in `components.py` (see below) | `adsflow-doctor` |
| `design.generate_netlist()`; `from keysight.edatoolbox import ads; ads.CircuitSimulator().run_netlist(netlist, output_dir=...)` **runs headless, outside the GUI** | run on ADS 2026 |
| `keysight.ads.dataset.open(out/"<cell>.ds")`, `data["Tran1.TRAN"].to_dataframe().reset_index()` | run on ADS 2026 |
| Transient dataset columns: `time`, one column per wire label (`VIN`, `SW`, `VOUT`), a `<source>.i` column per source with `SaveCurrent`, and `tranorder` | run on ADS 2026 |

### Components

`adsflow-doctor` on ADS 2026 reports `every component and parameter the backend uses exists`
for all ten rows of `components.py`: `R`, `L` (`L`, `InitCond`), `C` (`C`, `InitCond`),
`GROUND`, `V_DC` (`Vdc`), `VtPulse` (`Vlow`, `Vhigh`, `Delay`, `Rise`, `Fall`, `Width`,
`Period`), `Diode` (`Model`), `Diode_Model` (`Is`, `N`, `Rs`), `SDD2P` (`SDD`) and `Tran`
(`StopTime`, `MaxTimeStep`).

## What the first run changed

| Was | Is | Why |
|---|---|---|
| `Diode`, `Diode_Model` in `ads_nonlinear` | in **`ads_rflib`** | there is no `ads_nonlinear` library; `$HPEESOF_DIR/oalibs/itemmap.txt` maps every cell to its library |
| `SDD2P` parameter `I[1,0]` | the repeated parameter **`SDD`**, a list of `[port, weight, equation]` triples | `I[1,0]` is how the GUI *displays* a row of `SDD`; no parameter of that name exists. Its default is `[["1","0","(_v1)/50.0"], ["2","0","(_v2)/50.0"]]` |
| `inst.lib_name` | `inst.library_name` | `ScalarInst` has no `lib_name` |
| value read by scanning parameters `R`, `L`, `C` in order | the parameter named after the cell | `ads_rflib:L` carries both `L` and an `R` (its series resistance), so the scan read the empty `R` and reported no value for every inductor |
| a 0.5-unit stub wire upward from every pin | outward from the symbol, and shorter than the gap to the nearest other pin | `SDD2P`'s pins sit 0.25 apart at (0,0), (0,-0.25), (1,0), (1,-0.25); an upward 0.5 stub from pin 2 ran through pin 1 and shorted them, netlisting `SDD:SWhi SW SW GATE 0`. Two-pin symbols are 1.0 apart, so only multi-pin symbols were affected |
| transient columns keyed by `name.split(".")[0].lower()` | the full column name, lowercased, minus `tranorder` | the node `VIN` and the source current `Vin.i` both became `vin`, and the current overwrote the voltage |
| `db_uu.open_design(name)` | an explicit `DesignMode`, chosen per call: `READ_ONLY` to read, `WRITE` only where the call redraws the design in full, `APPEND` for every incremental edit | `open_design` defaults to `READ_ONLY`, so `save_design()` raised `Attempt to save a read-only design`. It only bit the *second* time a cell was written -- the first run creates the design, and `create_schematic` returns it writable -- so it surfaced in `pytest -m ads` rather than in any single build. **`WRITE` then turned out to open an empty design**, not the existing one: see below |
| a design was created whenever `open_design` raised | the design is created only when `de.cellview_exists` says there is none | the `try/except` fallback meant any failure to open silently created an empty design in place of the real one, and the next `save_design` wrote that emptiness to disk |

## Confirmed by simulation

A non-synchronous buck testbench (24 V in, 22 uH, 47 uF, 1.67 ohm load, 200 kHz, D = 0.208,
55 mohm switch, diode freewheel) ran 800 us in ADS Transient: steady-state output 4.487 V
against an ideal `Vin x D` of 4.992 V, 40 mV pk-pk ripple, SW swinging -1.07 V to 24.0 V,
79.2 % efficiency. The shortfall and the loss are the diode's ~1 V drop over the 79 % of each
cycle it conducts, so the switch equation, the diode model, the initial conditions and the
dataset columns are all behaving.

## Drawing a schematic: what ADS connects

Replicating Konnect's schematic wiring (`crates/konnect-core/src/tools/sch_wiring.rs`) needed
these settled first. All run on ADS 2026.

| Question | Answer |
|---|---|
| Does a wire joining two pins create a net? | Yes. Connectivity comes from the geometry; the net gets a generated name (`N__3`) until a wire label names it |
| Does `add_wire` take a polyline? | Yes, so an L route is one call rather than two wires |
| Does a T need an explicit junction dot, as in KiCad? | **No.** Three pins joined by a wire ending in the middle of another are one net with no dot. Konnect's `find_t_junctions` has no counterpart here |
| Do two wires that merely cross join? | **No.** An X of two wires leaves two nets, so a route may cross another freely |
| Does a wire that runs *over* a pin join it? | **Yes**, and this is the trap. The pin need not be an endpoint: a run passing over it, or an L turning on it, joins it silently |
| Does a wire ending on another wire join it? | **Yes** -- that is the T above, and it applies to a stub as much as a route |

The consequence is that ADS needs an obstacle check KiCad does not. KiCad connects only what the
file says is connected, so Konnect can route its single L and leave ERC to complain about what it
crossed. Here a wrong wire is a wrong netlist with nothing to flag it, so `backend/ads/worker.py`
routes only where it can prove the route touches nothing foreign, and labels the net instead when
it cannot. Each of these produced a silently wrong netlist while it was being written:

- the straight run taken when two pins share a column, returned before any check: it went
  straight down the column through every pin between them;
- the L's corner landing on a pin, invisible to a test that only asked whether a point lay
  strictly inside a segment, because a corner is an endpoint of both segments that meet there;
- a route ending on the stub of a labelled or grounded net, whose endpoint is a wire point and
  not a pin;
- a route running onto an earlier route, so the two nets merged;
- the fallback stubs themselves, drawn without any check at all.

None of these is visible from the return value of the call that drew them. They were caught by
reading the sheet back and comparing it with the netlist that went in, which is what
`test_a_drawn_schematic_reads_back_as_the_netlist_it_was_given` now does.

## Layout (stage 4): confirmed possible

Run headless on ADS 2026 on 2026-12-15. Building a board from Python works; checking and
exporting one does not.

| Call | Result |
|---|---|
| `db_uu.create_layout("lib:cell:layout")` | a design with `is_layout` true |
| `lib.create_layout_tech_std_ads(unit_name, dbu_per_uu)` (e.g. `("millimeter", 1000)`) | a new library has **no** technology until this is called, and `lib.tech` raises until it is; it then carries the 39 standard ADS layers (`cond`, `cond2`, `resi`, `diel`, `hole`, ...) |
| `tech.find_layer(name).number`, `tech.find_purpose("drawing").number`, `db_uu.LayerId(layer, purpose)` | `LayerId` takes layer and purpose **numbers**, not names |
| `tech.create_physical_layer(name, num)`, `tech.create_padstack(name)`, `tech.create_derived_layer_boolean/_sizing` | a stackup can be defined from Python |
| `design.add_path(layer_id, points, width=...)`, `add_pathseg(layer_id, begin, end, width, de.tech.LineEndType.X)` where X is `TRUNCATED`, `EXTENDED`, `ROUNDED` or `CHAMFERED` | traces |
| `design.add_polygon(layer_id, points)`, `add_plane(plane_info, shape, name)`, `Keepout`, `Teardrop*` | pours and planes |
| `design.add_through_via(padstack, loc, name=...)`, `add_stacked_via`, `add_custom_via`, `add_constrained_via`, `add_via_with_drill_layer` | vias off a padstack |
| `de.cellview_exists(lib, cell, "layout")` | ADS stock parts (`ads_rflib:R`, `C`, `Diode`, ...) **do** ship `layout` views |
| `design.add_instance(db_uu.LCVName(lib, cell, "layout"), (x, y), name=...)` | places a footprint in a layout view |
| `design.add_net`, `find_or_add_net`, `nets`, `shapes`, `is_layout` | connectivity on the board |
| `design.save_design()` | writes `<cell>/layout/layout.oa` |
| `keysight.ads.subst` | a full substrate API: `create_substrate`, `SubstrateConductor` / `Dielectric` / `Semiconductor`, `Material`, `LayerItem`, `ViaItem`, `Roughness` -- the fabricator stackup stage 4 calls for |

This also settles a gate that was previously assumed: a workspace holding only a schematic has
just a `schematic` view folder, and a `layout` folder appears only once a layout is created and
saved. `AdsBackend.board_laid_out()` returned `False` / fingerprint `None` for a schematic-only
project and `True` / `55085952884f` after a layout was added to the same cell.

What is **not** reachable headless: a DRC runner, fab export, and ADS's own
schematic-to-layout generator (`de_generate_layout` and its variants are not in the automation
vocabulary). The last of these matters least -- adsflow draws the schematic itself, so it
already knows every reference and net and can place layout instances directly.

## Not yet confirmed

| Item | Where | How it will be settled |
|---|---|---|
| Pin numbering of symbols beyond R, L, C, `Diode` (pin 1 = anode), `V_DC`, `VtPulse`, `SDD2P` | `session.render`, `build_schematic` | as each new symbol is used |
| Whether Momentum runs headless from `MomEngine.exe` / `adsMomWrapper.bat`, and whether this machine is licensed for it | stage 5 | an actual Momentum run on a saved layout |
| PIPro DC-IR / PI-AC automation; `extract_buck` on the ADS backend | stage 5 | PIPro has no separate engine binary -- it is a workflow over the EM engines and an `emSetup` view, so the route has to be found |
| Gerber / ODB++ / IPC-2581 **export** | stage 6 | not in the Python API (`keysight.ads.pcb` only imports). The AEL words `de_export_layout` / `de_export_design` resolve after `ael.call.load(".../de/ael/detransdlg.atf")`, but that file reports an unresolved dependency (`de_get_option_file_name`) and says it was not loaded, so calling them is unproven |
| A DRC runner | stage 5 | `tech.clearance_rules` stores rules (`add`, `find`, `get`, `names`, `remove`) but checks nothing; the checker lives in `de/ael/dedrcdlg.atf` (GUI) |
| `keysight.edatoolbox` beyond `ads.CircuitSimulator` | - | ADS 2026 docs on the machine |
| AC and S-parameter analyses | `components.py` | when a suite needs them |
| Whether ADS 2027 differs from 2026 (build 630) | everything above | `adsflow-doctor` and `pytest -m ads` on that release |
| Keysight `ads-mcp` (8 tools, stdio) | - | an ADS installation that ships it |

## Licensing

Importing `keysight.ads.de` holds the Schematic and Layout licences for the whole Python
session, so the worker runs one request per process and releases them when it exits. On this
machine the import, the schematic edits and `CircuitSimulator.run_netlist` all succeeded
headless. Two worker processes run at once here: the read-back probes, an arrangement and
the ADS test suite all ran while a two-hour transient verification was simulating in
another process (2026-12-28), so a long run does not block the drawing tools.

## Harmless noise

Every ADS Python process on this machine prints a complaint that
`oalibs/vtb.defs` includes a SystemVue `lib.defs` the installation does not ship. It does not
affect the schematic, the netlist or the simulation. The worker frames its replies with
`@@ADSFLOW@@` on stdout precisely so leaked output like this cannot be mistaken for a reply.
