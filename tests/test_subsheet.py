"""A circuit drawn as its own cell and instantiated per copy, declared by the builder.

The two-phase sheet had 125 parts on one flat cell and no placement could rescue that
(PLAN 1.5); every reference draws the parts of a phase's driver as one IC. These tests
pin the declaration: what the cell is, which parts each copy hides, how the ports are
read off the parts, and that a wrong declaration is refused at build time rather than
drawn with a net floating.
"""
import pytest

from adsflow.core import circuit as ck
from adsflow.core import simsheet as ss


def _sheet():
    return ss.build(ss.SheetDesign(), 1200e-6)


def test_the_gate_driver_is_one_cell_placed_once_per_phase():
    sh = _sheet()
    drv = sh.sub["driver"]
    assert drv.ports == ["pwm", "gh", "gl"]
    assert len(drv.parts) == 20
    assert [c.instance for c in drv.copies] == ["DRV1", "DRV2"]
    assert drv.copies[0].map == {"pwm": "pwm1", "gh": "gh1", "gl": "gl1"}
    assert drv.copies[1].map == {"pwm": "pwm2", "gh": "gh2", "gl": "gl2"}
    assert drv.copies[0].section == "Phase 1" and drv.copies[1].section == "Phase 2"
    assert all(c.role == "DRV" for c in drv.copies)


def test_the_controller_is_one_cell_placed_once_with_the_crossing_nets_as_pins():
    """The 50 parts every reference draws as one IC, drawn as one. The port list is
    declared and then checked against what actually crosses, in both the fixed-delay and
    the rotating configurations, which cross different nets."""
    sh = _sheet()
    ctl = sh.sub["controller"]
    assert ctl.ports == ["vic", "sw1", "vout", "pwm1", "pwm2"]
    assert len(ctl.parts) == 50 and [c.instance for c in ctl.copies] == ["CTRL"]
    assert ctl.copies[0].map == {p: p for p in ctl.ports}
    assert sum(1 for v in sh.hidden.values() if v == "CTRL") == 50
    rotating = ss.build(ss.SheetDesign(rotate=True), 1200e-6)
    assert rotating.sub["controller"].ports[-2:] == ["lx1", "lx2"]


def test_the_reference_copy_is_the_cell_with_no_index_anywhere():
    """Built with an empty phase index, the reference's part names are the roles and its
    nets are the port names -- there is no mapping table to get wrong."""
    sh = _sheet()
    drv = sh.sub["driver"]
    names = {e.name for e in drv.parts}
    assert {"RGHA", "GH", "RGDRVH", "CGDRVL", "ND", "DH"} <= names
    assert not any(any(ch.isdigit() for ch in n) for n in names), names
    nets = {n for e in drv.parts for n in ck.nodes_of(e).values()}
    assert {"pwm", "gh", "gl"} <= nets
    assert sh.role["RGH1A"] == sh.role["RGH2A"] == "RGHA"
    # and every part inside the cell has a cluster, as every part on the sheet does
    assert set(drv.group) == names and max(
        sum(1 for g in drv.group.values() if g == label) for label in set(drv.group.values())) <= 5


def test_hidden_parts_stay_in_the_circuit_and_their_section():
    """The hierarchy is how the sheet is drawn, not what is simulated: the flat circuit
    keeps every copy's parts, so nothing downstream of it changes."""
    sh = _sheet()
    assert len(sh.hidden) == 90
    assert set(sh.hidden.values()) == {"DRV1", "DRV2", "CTRL"}
    elements = {e.name for e in sh.circuit.elements}
    assert set(sh.hidden) <= elements and len(elements) == 124     # DBODY is a model card, not an element
    assert all(sh.section[n] == f"Phase {sh.hidden[n][-1]}"
               for n in sh.hidden if sh.hidden[n] != "CTRL")
    assert "RGH1A" in sh.hidden and "SHS1" not in sh.hidden and "CSW1" not in sh.hidden


def _tiny(ports, extra_outside=None):
    """A sheet whose cell is a divider: a (in) -> R1 -> b (out) -> R2 -> ground."""
    sh = ss.Sheet("tiny")
    ref = [ck.R("RA", "a", "b", 1.0), ck.R("RB", "b", "0", 1.0)]
    sh.declare_sub(ss.SubSheet("div", "a divider", ref, ports))
    copy = [ck.R("RA1", "a1", "b1", 1.0), ck.R("RB1", "b1", "0", 1.0)]
    sh.add("S", ck.VDC("V1", "a1", "0", 1.0), *copy)
    if extra_outside:
        sh.add("S", extra_outside)
    sh.place_sub("div", "X1", "S", [e.name for e in copy])
    return sh


def test_a_port_nothing_crosses_and_a_crossing_nothing_declares_are_both_refused():
    _tiny(["a"]).check_subs()                      # b stays inside: a is the only crossing
    with pytest.raises(ValueError, match="crossing its boundary"):
        _tiny(["a", "b"]).check_subs()             # b declared, but nothing outside touches it
    with pytest.raises(ValueError, match="crossing its boundary"):
        # something outside now hangs on b1, so b crosses and is not a port
        _tiny(["a"], extra_outside=ck.C("CX", "b1", "0", 1e-9)).check_subs()


def test_a_copy_that_disagrees_with_its_cell_is_refused():
    sh = ss.Sheet("tiny")
    sh.declare_sub(ss.SubSheet("div", "a divider",
                               [ck.R("RA", "a", "b", 1.0), ck.R("RB", "b", "0", 1.0)], ["a"]))
    sh.add("S", ck.R("RA1", "a1", "b1", 1.0), ck.C("CB1", "b1", "0", 1e-9))
    with pytest.raises(ValueError, match="is a C"):
        sh.place_sub("div", "X1", "S", ["RA1", "CB1"])
    sh2 = ss.Sheet("tiny")
    sh2.declare_sub(ss.SubSheet("div", "a divider",
                                [ck.R("RA", "a", "b", 1.0), ck.R("RB", "b", "a", 1.0)], ["a"]))
    sh2.add("S", ck.R("RA1", "a1", "b1", 1.0), ck.R("RB1", "b1", "a2", 1.0))
    with pytest.raises(ValueError, match="port a is a1 on one part and a2"):
        sh2.place_sub("div", "X1", "S", ["RA1", "RB1"])


def test_the_sheet_above_shows_one_instance_per_copy_and_none_of_their_parts():
    """What the backend draws: the flat circuit untouched for simulation, the sheet above
    with 40 parts replaced by two instances, and one cell of 20 parts drawn once."""
    from adsflow.backend.ads.session import render, subcells
    sh = _sheet()
    placed, _ = render(sh.circuit)
    cells, top, sections, groups, roles = subcells(
        sh.circuit, placed, list(sh.sub.values()), sh.hidden, "buck_lib",
        "buck_adsflow_simsheet", sh.section, sh.group, sh.role)
    assert len(placed) == 125 and len(top) == 38                 # 125 - 40 - 50 + 2 + 1
    names = {e["name"] for e in top}
    assert not names & set(sh.hidden)
    drv1 = next(e for e in top if e["name"] == "DRV1")
    assert drv1["model"] == "buck_lib:buck_adsflow_simsheet_driver"
    assert drv1["pins"] == {"1": "pwm1", "2": "gh1", "3": "gl1"}
    assert sections["DRV1"] == "Phase 1" and sections["DRV2"] == "Phase 2"
    assert groups["DRV1"] == "driver 1" and roles["DRV1"] == roles["DRV2"] == "DRV"
    assert not set(sh.hidden) & set(sections)
    cell, ctl = cells
    assert ctl["cell"] == "buck_adsflow_simsheet_controller" and len(ctl["placed"]) == 50
    assert sections["CTRL"] == "Control" and groups["CTRL"] == "controller"
    assert cell["cell"] == "buck_adsflow_simsheet_driver" and cell["ports"] == ["pwm", "gh", "gl"]
    assert len(cell["placed"]) == 20 and set(cell["groups"]) == {e["name"] for e in cell["placed"]}
    assert all(s == "driver" for s in cell["sections"].values())
    # no model card inside a cell that has no diode: it would define DBODY twice
    assert not any(e["kind"] == "DiodeModel" for e in cell["placed"])
