"""The ADS backend: what can be checked without ADS (rendering, fingerprints from the workspace on
disk, refusing cleanly when ADS is missing), plus integration tests that run only where
HPEESOF_DIR points at an ADS installation."""
import json
import os
import math

import pytest

from adsflow.backend.ads import components, session
from adsflow.backend.ads.session import AdsBackend, render
from adsflow.backend.api import open_backend
from adsflow.core import buck as bk
from adsflow.core import circuit as ck_mod
from adsflow.core.circuit import SimulationUnavailable


def _conductance(equation: str):
    """Evaluate a rendered switch equation as G(Vgate), with _v1 = 1 V across it."""
    def g(vgate: float) -> float:
        return eval(equation.replace("_v1", "1.0").replace("_v2", repr(float(vgate))),  # noqa: S307
                    {"min": min, "max": max, "exp": math.exp})
    return g


def _tb():
    return bk.BuckTestbench(24, 5, 1, 400e3, 22e-6, 0.096, [bk.CapBank(16e-6, 2, 0.002)], [bk.CapBank(4.5e-6, 2, 0.003)],
                            0.1, 0.06)


def _project(tmp_path):
    (tmp_path / "adsflow.json").write_text(json.dumps({"backend": "ads", "workspace": "buck_wrk",
                                                       "library": "buck_lib", "cell": "buck"}), encoding="utf-8")
    return tmp_path


def test_the_buck_testbench_renders_to_ads_components():
    placed, tran = render(_tb().circuit(0.21))
    by = {p["name"]: p for p in placed}
    assert by["L1"]["model"] == "ads_rflib:L" and by["L1"]["params"] == {"L": "2.2e-05 H", "InitCond": "1 A"}
    assert by["RLOAD"]["params"] == {"R": "5 Ohm"} and by["RLOAD"]["pins"] == {"1": "vload", "2": "lgnd"}
    assert by["VGH"]["model"] == "ads_sources:VtPulse" and by["VGH"]["params"]["Period"] == "2.5e-06 s"
    assert by["SHS"]["pins"] == {"1": "vic", "2": "sw", "3": "gh", "4": "0"}
    # ADS holds an SDD's port equations in one repeated parameter, as [port, weight, equation].
    # The equation is checked by evaluating it rather than by matching its text: what has to
    # hold is the shape, and a string comparison fails on a reordered term while saying
    # nothing about whether the switch still conducts.
    sdd = by["SHS"]["params"]["SDD"]
    assert sdd[1] == ["2", "0", "_v2/1e9"]
    g = _conductance(sdd[0][2])
    assert g(0.0) == pytest.approx(1e-6, rel=1e-9), "off conductance moved"
    assert 1 / g(5.0) == pytest.approx(0.1, rel=1e-6), "on resistance moved"
    # monotonic, and C1: the derivative vanishes at both ends of the gate swing, so there is
    # no kink where the control clamps. A linear ramp between the same endpoints leaves two,
    # and at the datasheet's 3.94 ns edge the solver dies on them -- earlier, not later, when
    # the time step is refined, which is how a model defect tells itself apart from an
    # under-resolved one.
    h = 1e-6
    assert all(g(v) <= g(v + h) for v in (0.0, 0.5, 1.0, 2.5, 4.0, 4.9))
    assert abs(g(0 + h) - g(0)) / h < 1e-3, "conductance has a kink at the off end"
    assert abs(g(5.0) - g(5.0 - h)) / h < 1e-3 * g(5.0), "conductance has a kink at the on end"
    assert by["DBODY"]["model"] == "ads_rflib:Diode_Model" and by["DLS"]["params"] == {"Model": "DBODY"}
    # UseInitCond and IntegMethod have to be emitted, not just carried in ck.Tran: without
    # them ADS silently ignores every InitCond on a C or an L and solves its own DC point
    # instead, and every entry in buck.SOLVER_LADDER renders to the same simulation.
    # IntegMethod is an INT-valued form (0 trapezoidal, 1 Gear), not a label.
    assert tran == {"name": "Tran1", "model": "ads_simulation:Tran",
                    # the step is the gate edge over three, not the period over 400: a
                    # solver handed a step longer than the edge sees the switch change
                    # state discontinuously, which is not a hard problem but an
                    # impossible one, and every switched check in the suite failed at
                    # once the first time the edge was corrected to its datasheet value
                    "params": {"StopTime": "0.001 s", "MaxTimeStep": "1.66666667e-09 s",
                               "UseInitCond": "yes", "IntegMethod": "1"}}
    assert components.unverified() == []        # every row settled on ADS 2026 (build 630)


def test_gates_read_the_workspace_on_disk_without_ads(tmp_path, monkeypatch):
    monkeypatch.delenv("HPEESOF_DIR", raising=False)
    b = open_backend(_project(tmp_path))
    assert isinstance(b, AdsBackend) and not b.has_schematic() and b.schematic_fingerprint() is None
    view = tmp_path / "buck_wrk/buck_lib/buck/schematic"
    view.mkdir(parents=True)
    (view / "sch.oa").write_bytes(b"one")
    fp = b.schematic_fingerprint()
    assert b.has_schematic() and fp and not b.board_laid_out()
    (view / "sch.oa").write_bytes(b"two")
    assert b.schematic_fingerprint() != fp
    with pytest.raises(SimulationUnavailable, match="HPEESOF_DIR"):
        b.transient(_tb().circuit(0.21), tmp_path)
    with pytest.raises(SimulationUnavailable):
        b.components()


def test_an_ads_project_must_name_its_workspace(tmp_path):
    (tmp_path / "adsflow.json").write_text(json.dumps({"backend": "ads"}), encoding="utf-8")
    with pytest.raises(ValueError, match="workspace"):
        open_backend(tmp_path)


def test_the_doctor_says_where_ads_is_missing(monkeypatch):
    from adsflow.backend.ads import doctor
    monkeypatch.delenv("HPEESOF_DIR", raising=False)
    assert doctor.check()["verdict"].startswith("ADS not found")


@pytest.mark.ads
def test_doctor_finds_every_component_the_backend_places():
    from adsflow.backend.ads import doctor
    res = doctor.check()
    assert res["verdict"].startswith("every"), json.dumps(res["components"], indent=1)


@pytest.mark.ads
def test_schematic_round_trip_in_ads(tmp_path):
    from adsflow.backend.api import Component, Pin
    b = open_backend(_project(tmp_path))
    b.build_schematic([Component("R1", "10 Ohm", {"MPN": "RC0603FR-0710RL"}, [Pin("1"), Pin("2")], "ads_rflib:R"),
                       Component("C1", "1 uF", {}, [Pin("1"), Pin("2")], "ads_rflib:C")],
                      [("R1", "1", "VIN"), ("R1", "2", "VOUT"), ("C1", "1", "VOUT"), ("C1", "2", "GND")])
    comps = b.components()
    assert comps["R1"].fields.get("MPN") == "RC0603FR-0710RL"
    assert {p.net for p in comps["C1"].pins} == {"VOUT", "GND"}
    assert b.schematic_fingerprint()


@pytest.mark.ads
@pytest.mark.slow
def test_buck_testbench_runs_in_ads_transient(tmp_path):
    b = open_backend(_project(tmp_path))
    r = _tb().run_at_setpoint(lambda c: b.transient(c, tmp_path), 2)
    assert r["vout_avg"] == pytest.approx(5.0, rel=0.02)
    assert 0 < r["vout_pp"] < 0.05


@pytest.mark.ads
def test_a_drawn_schematic_reads_back_as_the_netlist_it_was_given(tmp_path):
    """The drawing must mean what it was asked to mean.

    ADS takes connectivity from the geometry, so a wire that runs over a pin, turns on one, or
    ends on another net's wire joins them without complaint. Every one of those produced a
    silently wrong netlist while this was being written, and none of them is visible from the
    call's return value: only reading the sheet back catches them.
    """
    from adsflow.backend.api import Component, Pin
    b = open_backend(_project(tmp_path))
    # a divider and its decoupling, placed so the router has to turn corners and avoid pins
    comps = [
        Component("R1", "1 kOhm", {"MPN": "A"}, [Pin("1", "", "VIN"), Pin("2", "", "MID")],
                  "ads_rflib:R", x=0.0, y=0.0),
        Component("R2", "2 kOhm", {"MPN": "B"}, [Pin("1", "", "MID"), Pin("2", "", "GND")],
                  "ads_rflib:R", x=0.0, y=-3.0),
        Component("C1", "1 uF", {"MPN": "C"}, [Pin("1", "", "MID"), Pin("2", "", "GND")],
                  "ads_rflib:C", x=4.0, y=-3.0),
        Component("C2", "10 uF", {"MPN": "D"}, [Pin("1", "", "VIN"), Pin("2", "", "GND")],
                  "ads_rflib:C", x=4.0, y=0.0),
    ]
    out = b.build_schematic(comps, [])
    assert out["components"] == 4
    nets = {n: sorted(f"{r}.{p}" for r, p in pins) for n, pins in b.nets().items()}
    assert nets == {"VIN": ["C2.1", "R1.1"],
                    "MID": ["C1.1", "R1.2", "R2.1"],
                    "GND": ["C1.2", "C2.2", "R2.2"]}


@pytest.mark.ads
def test_parts_placed_on_top_of_each_other_are_refused(tmp_path):
    """Overlapping parts share pin points, which joins their nets and defeats every label."""
    from adsflow.backend.api import Component, Pin
    b = open_backend(_project(tmp_path))
    comps = [Component(r, "1 kOhm", {"MPN": r}, [Pin("1", "", f"N{r}"), Pin("2", "", "GND")],
                       "ads_rflib:R", x=0.0, y=0.0) for r in ("R1", "R2")]
    with pytest.raises(RuntimeError, match="overlap"):
        b.build_schematic(comps, [])


@pytest.mark.ads
@pytest.mark.slow
def test_ads_honours_the_initial_conditions_it_is_given(tmp_path):
    """An ignored initial condition is invisible, and it is not a small error.

    ``ck.Tran`` has carried ``use_ic`` from the start, but the ADS backend used to emit only
    the stop time and the step, so every ``InitCond`` written onto a C or an L was dropped and
    ADS solved its own DC point instead. Nothing failed: the runs simply began from a dead
    board -- output at zero volts, inductors at zero amps -- and then had to start up inside
    the measurement run, so a bench that was short enough reported a converter that had never
    reached its operating point. A capacitor discharging from a known voltage says in one
    number whether the backend is listening.
    """
    from adsflow.core import circuit as ck
    b = open_backend(_project(tmp_path))
    c = ck.Circuit("rc")
    c.add(ck.C("C1", "a", "0", 1e-6, ic_v=5.0), ck.R("R1", "a", "0", 1000.0))
    c.tran = ck.Tran(1e-6, 2e-3, 1e-6, True, "gear", None, 1e-4)
    v = b.transient(c, tmp_path, bench="ictest")["a"]
    assert v[0] == pytest.approx(5.0, abs=1e-3)          # not ADS's own DC point, which is 0 V
    assert v[-1] == pytest.approx(5.0 * math.exp(-2.0), rel=0.05)   # and it decays at RC


def test_capacitor_banks_end_at_ground_through_their_esr():
    """A bank must not reach ground through its ESL alone.

    Series R, L and C are the same capacitor in any order, but they are not the same matrix.
    With the ESL last, the bank's internal nodes reach ground only through an inductor, whose
    companion conductance is dt/L, while the capacitor above them contributes C/dt; when the
    step control refines dt at a switching edge those two span enough decades to exhaust
    double precision. The symptom was not a failure but a solution: the bank and the whole
    input node with it sat at tens of megavolts, at one fixed phase of every switching cycle,
    while the inductor current and the switch node stayed entirely plausible.
    """
    els = {e.name: e for e in _tb()._banks("IN", "vin", [bk.CapBank(1e-4, 2, 2e-3)], 12.0)}
    assert isinstance(els["RIN0"], ck_mod.R) and els["RIN0"].n2 == "0"
    assert isinstance(els["LIN0"], ck_mod.L) and els["LIN0"].n2 == els["RIN0"].n1
    assert isinstance(els["CIN0"], ck_mod.C) and els["CIN0"].n1 == "vin"
    assert els["CIN0"].n2 == els["LIN0"].n1 and els["CIN0"].ic_v == 12.0


def test_machinery_lands_in_its_own_workspace(tmp_path):
    """Machinery must not be registered in the workspace ADS opens.

    Naming the cells apart and giving them their own library both failed to keep them out
    of sight: ADS's Folder View lists every library in the workspace's lib.defs, so the
    testbenches kept appearing beside the deliverables. The deliverable's workspace is the
    thing that has to stay clean, so that is what this asserts."""
    be = AdsBackend(_project(tmp_path))
    deliverable_lib, deliverable_cell = be._cell_library("simsheet")
    work_lib, work_cell = be._cell_library("")

    assert deliverable_lib == be.library
    assert be._workspace_for(deliverable_lib) == be.workspace

    assert work_lib != be.library
    work_ws = be._workspace_for(work_lib)
    assert work_ws != be.workspace
    # beside the project's workspace, not inside it: a child folder is still part of the
    # workspace tree the owner browses
    assert be.workspace not in work_ws.parents
    assert work_ws.parent == be.workspace.parent

    for bench in ("", "switchcheck", "probe"):
        lib, _ = be._cell_library(bench)
        assert be._workspace_for(lib) == work_ws, f"{bench!r} escaped the machinery workspace"


@pytest.mark.ads
def test_a_grounded_part_is_drawn_upright_with_its_ground_at_the_bottom(tmp_path):
    """The orientation rule, checked against ADS's own geometry rather than the request.

    Three parts and two libraries. Measured on ADS 2026, every one of R, L, C, Diode and
    V_DC is drawn lying down with pin 1 left and pin 2 right, so today a fixed 270 degrees
    would pass this test too. That is a fact about this release, not a property of symbol
    libraries, and it is exactly the kind of constant this project has been bitten by: the
    backend measures the symbol it is about to place instead of carrying a table, and
    ``test_the_same_intent_gives_a_different_angle_to_a_different_symbol`` covers the
    conversion itself for a symbol drawn the other way.
    """
    from adsflow.backend.api import Component, Pin
    from adsflow.core import orient as ori
    b = open_backend(_project(tmp_path))
    comps = [Component("R1", "10 Ohm", {}, [Pin("1"), Pin("2")], "ads_rflib:R"),
             Component("C1", "1 uF", {}, [Pin("1"), Pin("2")], "ads_rflib:C"),
             Component("V1", "5 V", {}, [Pin("1"), Pin("2")], "ads_sources:V_DC")]
    wires = [("R1", "1", "VIN"), ("R1", "2", "VOUT"),
             ("C1", "1", "VOUT"), ("C1", "2", "GND"),
             ("V1", "1", "VIN"), ("V1", "2", "GND")]
    b.build_schematic(comps, wires)

    nets: dict = {}
    for ref, pin, net in wires:
        nets.setdefault(ref, {})[pin] = net
    intent = {ref: o for ref, m in nets.items() if (o := ori.orient(m))}
    assert intent["C1"].axis == ori.VERTICAL and intent["C1"].bottom_pin == "2"
    assert intent["R1"].axis == ori.HORIZONTAL

    drawn = b.pin_positions()
    assert ori.violations(intent, drawn) == [], drawn
    # and the rule actually moved something: C1 is upright on the sheet, not merely
    # "not reported", which is what a vacuous check returns
    (ax, ay), (bx, by_) = drawn["C1"]["1"], drawn["C1"]["2"]
    assert abs(by_ - ay) > abs(bx - ax) and by_ < ay


@pytest.mark.ads
def test_the_review_loop_draws_checks_and_renders_without_simulating(tmp_path):
    """PLAN 1.6 as one call: draw the two-phase sheet, read it back, run every check
    against the drawing, render it. Nothing is simulated, so it takes seconds, which is
    what makes running it after every change possible."""
    from adsflow.core import sheetreview, simsheet as ss
    b = open_backend(_project(tmp_path))
    rep = sheetreview.review(b, ss.SheetDesign(), tmp_path / "review")
    assert rep["verdict"] == "readable", rep["verdict"]
    # 125 parts drawn as 38: the driver and the controller are cells (see the next test)
    assert rep["parts"] == 38 and rep["repeat_alignment"]["repeat_parts_unaligned"] == []
    assert set(rep["subsheets"]) == {"driver", "controller"}
    assert (tmp_path / "review" / "simsheet.png").is_file()
    assert (tmp_path / "review" / "simsheet_review.json").is_file()
    assert not (tmp_path / "review" / "ads_simsheet").exists()      # no simulation output


@pytest.mark.ads
def test_the_driver_is_drawn_once_and_instantiated_per_phase(tmp_path):
    """Hierarchy end to end: the gate driver as its own cell with hierarchy pins, placed
    once per phase, netlisted as a subcircuit, simulated -- and the same converter as the
    flat drawing. 'The same circuit' is a claim; the final output voltage of the two
    drawings is the check."""
    from pathlib import Path
    from adsflow.core import sheetreview, simsheet as ss
    b = open_backend(_project(tmp_path))
    rep = sheetreview.review(b, ss.SheetDesign(), tmp_path / "review")
    assert rep["verdict"] == "readable", rep["verdict"]
    assert rep["parts"] == 38, rep["parts"]        # 125 parts: 40 in 2 driver instances, 50 in 1 controller
    for cell in ("driver", "controller"):
        assert rep["subsheets"][cell]["readable"], rep["subsheets"][cell]["verdict"]
    sh = ss.build(ss.SheetDesign(), 2e-6)
    kw = dict(sections=sh.section, section_order=ss.SECTION_ORDER, section_row2=ss.SECTION_ROW2,
              roles=sh.role, repeats=sh.repeat, groups=sh.group, spine=sh.spine)
    hier = b.transient(sh.circuit, tmp_path / "hier", bench="simsheet",
                       subs=list(sh.sub.values()), hidden=sh.hidden, **kw)
    netlist = Path(b.last_run["netlist"]).read_text(encoding="utf-8", errors="replace")
    assert "define buck_adsflow_simsheet_driver" in netlist
    assert netlist.count("buck_adsflow_simsheet_driver:DRV") == 2
    assert "define buck_adsflow_simsheet_controller" in netlist
    assert netlist.count("buck_adsflow_simsheet_controller:CTRL") == 1
    flat = b.transient(sh.circuit, tmp_path / "flat", bench="simsheet", **kw)
    assert float(hier["vout"][-1]) == pytest.approx(float(flat["vout"][-1]), rel=1e-9)


@pytest.mark.ads
def test_a_fresh_project_draws_a_sheet_with_no_cells(tmp_path):
    """The first drawing in a new workspace, with nothing drawn apart. The geometry probe's
    registration of the project library once created the library folder before the
    workspace existed, and the open that followed found no lib.defs; every other path had
    opened the workspace earlier and never saw it."""
    from adsflow.core import simsheet as ss
    b = open_backend(_project(tmp_path))
    sh = ss.build(ss.SheetDesign(), 2e-6)
    res = b.draw(sh.circuit, bench="simsheet", sections=sh.section, section_order=ss.SECTION_ORDER)
    assert res["drawn"]["wired_nets"] > 0 and not res.get("subcells")


@pytest.mark.ads
def test_a_schematic_is_arranged_from_derived_declarations(tmp_path):
    """The deliverable path through the engine: a stage with an inductor on its SW pin, a
    bank, a controller with an RC at one pin, declared by declare.derive and drawn by
    build_schematic(arrange=...). The stage has a declared pinout, so its symbol shows
    every datasheet pin with VIN level with SW and the rail runs straight through it;
    the controller has none and keeps the generic symbol. The netlist read back is the
    one given, every check reads clean off the drawing, and the frames are there."""
    from adsflow.backend.api import Component, Pin
    from adsflow.core import declare, designnet, pinout, sheetreview
    from adsflow.core.pinout import Pin as PPin
    from adsflow.backend.ads.session import placed_of
    b = open_backend(_project(tmp_path))
    stage = pinout.Pinout("DRMOS", [PPin("1", "VIN", "vin"), PPin("2", "SW", "sw"), PPin("3", "PGND", "gnd"),
                                    PPin("4", "BOOT", "boot"), PPin("5", "PWM", "in"), PPin("6", "TOUT", "out")],
                          "DRMOS datasheet", True)
    pinouts = {"U2": stage}
    pins = lambda d: [Pin(k, "", v) for k, v in d.items()]
    comps = [Component("U2", "DRMOS", {"MPN": "DRMOS"}, pins({"1": "VIN", "2": "SW", "3": "GND", "4": "BOOT", "5": "PWM"}), "vrm_lib:DRMOS"),
             Component("L1", "160 nH", {}, pins({"1": "SW", "2": "VOUT"}), "ads_rflib:L"),
             Component("CB", "100 nF", {}, pins({"1": "BOOT", "2": "SW"}), "ads_rflib:C"),
             Component("U1", "CTRL", {"MPN": "CTRL"}, pins({"1": "V3P3", "2": "PWM", "3": "COMP", "4": "FB", "5": "GND"}), "vrm_lib:CTRL"),
             Component("RC", "10 kOhm", {}, pins({"1": "COMP", "2": "CMID"}), "ads_rflib:R"),
             Component("CC", "1 nF", {}, pins({"1": "CMID", "2": "GND"}), "ads_rflib:C"),
             Component("RT", "10 kOhm", {}, pins({"1": "VOUT", "2": "FB"}), "ads_rflib:R"),
             Component("RB", "10 kOhm", {}, pins({"1": "FB", "2": "GND"}), "ads_rflib:R")]
    for i in range(9):
        comps.append(Component(f"CI{i}", "22 uF", {}, pins({"1": "VIN", "2": "GND"}), "ads_rflib:C"))
        comps.append(Component(f"CO{i}", "22 uF", {}, pins({"1": "VOUT", "2": "GND"}), "ads_rflib:C"))
    comps.append(Component("J1", "", {}, pins({"1": "VIN", "2": "GND"}), "vrm_lib:HDR2"))
    b.build_schematic(comps, [], pinouts=pinouts)              # first as the agent would: a grid
    before = designnet.load(b)
    decl = declare.derive(before, {"refs": {"ic": "U2", "ic_vin": "1", "ic_sw": "2", "inductor": "L1",
                                             "cin": [f"CI{i}" for i in range(9)], "cout": [f"CO{i}" for i in range(9)]}},
                          pinouts)
    assert decl.spine["Phase 1"][0] == {"name": "U2", "left_pin": "1", "right_pin": "2"}
    assert any("from its declared pinout" in n for n in decl.notes)
    for c in comps:
        c.x = c.y = c.angle = None
    drawn = b.build_schematic(comps, [], arrange=decl.as_request(), pinouts=pinouts)
    assert drawn["frames"] == len(set(decl.sections.values()))
    assert {g["ref"]: g.get("from") for g in drawn["generated_symbols"]} ==         {"U2": "declared pinout", "U1": None, "J1": None}, "the stage from its pinout, the rest generically"
    after = designnet.load(b)
    assert {r: dict(c.pins) for r, c in before.components.items()} == {r: dict(c.pins) for r, c in after.components.items()}
    geom = b.read_schematic_sheet()
    rep = sheetreview.assess(geom, placed_of(comps, kinds=decl.kinds), decl.sections, decl.groups, decl.spine,
                             pinouts=pinouts)
    assert rep["verdict"] == "readable", rep["verdict"]
    assert rep["parts_off_their_rail"] == [] and rep["symbol_faults"] == []
    # the rail is straight: VIN, SW and the inductor's near pin at one height; and the
    # declared pin nothing connects to is on the sheet, open
    u2, l1 = geom["pins"]["U2"], geom["pins"]["L1"]
    assert abs(u2["1"][1] - u2["2"][1]) < 1e-6 and abs(l1["1"][1] - u2["2"][1]) < 1e-6
    assert "6" in u2


@pytest.mark.ads
def test_a_declared_pinout_is_drawn_as_planned_and_read_back_so(tmp_path):
    """The symbol generated from a declared pinout carries every declared pin where the
    plan put it, connected or not; a second build regenerates it without stacking; the
    net name of a pin leaves it outward; and the netlist is the one given."""
    from adsflow.backend.api import Component, Pin
    from adsflow.core import pinout
    from adsflow.core.pinout import Pin as PPin
    b = open_backend(_project(tmp_path))
    po = pinout.Pinout("CTRL", [PPin("1", "VCC", "supply"), PPin("2", "PWM1", "out"), PPin("3", "COMP", "in"),
                                PPin("4", "FB", "in"), PPin("5", "AGND", "gnd"), PPin("6", "PGND", "gnd"),
                                PPin("7", "EN", "in"), PPin("8", "PGOOD", "out")], "CTRL datasheet", True)
    pins = lambda d: [Pin(k, "", v) for k, v in d.items()]
    comps = [Component("U1", "CTRL", {"MPN": "CTRL"}, pins({"1": "V3P3", "2": "PWM", "3": "COMP", "4": "FB", "5": "GND"}),
                       "vrm_lib:CTRL", 0.0, 0.0),
             Component("RC", "10 kOhm", {}, pins({"1": "COMP", "2": "CMID"}), "ads_rflib:R", -12.0, -2.0),
             Component("CC", "1 nF", {}, pins({"1": "CMID", "2": "GND"}), "ads_rflib:C", -16.0, -2.0)]
    for _ in range(2):                                   # the second build regenerates the symbol
        drawn = b.build_schematic(comps, [], pinouts={"U1": po})
    assert [g["from"] for g in drawn["generated_symbols"]] == ["declared pinout"]
    geom = b.read_schematic_sheet()
    xy = geom["pins"]["U1"]
    assert set(xy) == {str(n) for n in range(1, 9)}, "every declared pin, connected or not"
    assert pinout.symbol_faults(xy, po) == []
    plan = pinout.plan_pins(pinout.symbol_plan(po))
    ox, oy = xy["1"][0] - plan["1"][0], xy["1"][1] - plan["1"][1]
    for n, (px, py) in plan.items():
        assert abs(xy[n][0] - ox - px) < 1e-6 and abs(xy[n][1] - oy - py) < 1e-6, f"pin {n}"
    # VCC's label stub leaves its pin to the left, the way the pin faces (read_sheet
    # gives a wire as its vertices)
    x, y = xy["1"]
    stubs = [sorted((round(float(a), 6), round(float(b), 6)) for a, b in w)
             for w in geom["wires"] if isinstance(w[0], list)]
    assert sorted([(x - 0.5, y), (x, y)]) in stubs
    read = {p.number: p.net for p in b.components()["U1"].pins if p.net}
    assert read == {"1": "V3P3", "2": "PWM", "3": "COMP", "4": "FB", "5": "GND"}
    # what the picture is drawn from: the wire's vertices (RC's COMP pin to U1's is an
    # L, three points), every instance's cell, origin, orientation, value and annotation
    # box, the symbol's own strokes and texts, and the net names where ADS put them
    assert any(isinstance(w[0], list) and len(w) == 3 for w in geom["wires"]), "an L-shaped route has three vertices"
    inst = geom["instances"]
    assert inst["CC"]["orient"] == "R270" and inst["CC"]["origin"] == [-16.0, -2.0] and inst["CC"]["value"] == "1 nF"
    assert inst["RC"]["value"] == "10 kOhm" and inst["RC"]["annotation"] is not None
    assert inst["U1"]["cell"] == "buck_lib:CTRL" and inst["U1"]["orient"] == "R0" and inst["U1"]["mpn"] == "CTRL"
    assert any(v["cell"] == "ads_rflib:GROUND" and v["sim"] for v in inst.values())
    sym = geom["symbols"]["buck_lib:CTRL"]["shapes"]               # generated in the project's library
    assert {s["text"] for s in sym if s["kind"] == "text"} >= {"COMP", "3", "PGOOD", "8", "CTRL"}
    assert any(s["kind"] == "line" and len(s["points"]) == 5 for s in sym), "the body is a closed polyline"
    assert all(s["kind"] in ("line", "arc", "ellipse", "rect", "text") for s in geom["symbols"]["ads_rflib:C"]["shapes"])
    assert any(s["kind"] == "arc" for s in geom["symbols"]["ads_rflib:C"]["shapes"]), "a capacitor's curved plate"
    assert {t["text"] for t in geom["labels"]} >= {"V3P3", "COMP", "FB", "PWM"}
    from adsflow.core import sheetview
    png = sheetview.render(geom, tmp_path / "sheet.png", "test")
    assert png.is_file() and png.stat().st_size > 10000


@pytest.mark.ads
def test_the_template_is_filled_and_simulated_as_it_is(tmp_path):
    """The simulation template (a sheet a person drew; ADSFLOW_TEMPLATE names its
    workspace) is run with only its VAR blocks' values changed: the values read back are
    the ones set, a variable the block lacks is refused, the transient block's columns
    carry the load voltage and the phase signals, and the load voltage regulates."""
    import os
    import shutil
    from pathlib import Path
    src = os.environ.get("ADSFLOW_TEMPLATE")
    if not src or not Path(src).is_dir():
        pytest.skip("ADSFLOW_TEMPLATE does not name a template workspace")
    shutil.copytree(src, tmp_path / "tmpl_wrk")
    for lock in (tmp_path / "tmpl_wrk").rglob("*.cdslck"):   # a lock copied from a sheet in use
        lock.unlink()
    (tmp_path / "adsflow.json").write_text(json.dumps({
        "backend": "ads", "workspace": "buck_wrk", "library": "buck_lib", "cell": "buck",
        "template": {"workspace": "tmpl_wrk", "library": "vrm_template_lib", "cell": "vrm_top"}}), encoding="utf-8")
    b = open_backend(tmp_path)
    assert b.has_template()
    before = b.template_run({}, tmp_path / "runs", read_only=True)["vars"]
    assert set(before) == {"VAR_DESIGN", "VAR_ASSUMED", "VAR_TEST"} and "I_high" in before["VAR_TEST"]
    with pytest.raises(RuntimeError, match="has no variable"):
        b.template_run({"VAR_TEST": {"NotAVariable": "1"}}, tmp_path / "runs", tag="bad")
    res = b.template_run({"VAR_TEST": {"I_high": "30", "T_width": "100 usec"}}, tmp_path / "runs", tag="step")
    assert res["vars"]["VAR_TEST"]["I_high"] == "30" and res["vars"]["VAR_TEST"]["T_width"] == "100 usec"
    assert res["changed"] == ["VAR_TEST"] and res["block"].endswith(".TRAN")
    assert {"time", "VLOAD", "VOUT", "VSP", "CS1", "CS2", "PWM1", "PWM2", "SW1", "SW2"} <= set(res["columns"])
    from adsflow.core import template as tp
    data = tp.load_npz(res["npz"])
    assert data["time"][-1] > 100e-6
    late = data["VLOAD"][data["time"] > 0.5 * data["time"][-1]]
    assert 0.9 < late.mean() < 1.1, "the template regulates at its set point"
    again = b.template_run({}, tmp_path / "runs", read_only=True)["vars"]
    assert again["VAR_TEST"]["I_high"] == "30", "the values set stay on the sheet"
    # a write-only call leaves values on the sheet and simulates nothing: how a set of
    # runs ends, with the sheet filled and set for the load step
    left = b.template_run({"VAR_TEST": {"I_high": "38", "V_inj": "0"}}, tmp_path / "runs" / "filled",
                          tag="filled", write_only=True)
    assert left["written"] and left["changed"] == ["VAR_TEST"] and "npz" not in left
    assert not (tmp_path / "runs" / "filled" / "filled.npz").exists()
    assert b.template_run({}, tmp_path / "runs", read_only=True)["vars"]["VAR_TEST"]["I_high"] == "38"
