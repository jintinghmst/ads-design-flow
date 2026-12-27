"""The arranged sheet: a rail with its shunts per power section, clusters for the rest.

The references all draw the current path as a rail with the shunts hanging under their
nodes and whitespace between the groups; rotation alone was measured not to reach that.
These tests pin the derivation (which parts hang where), the planner (that it draws what
was derived), and the two checks that can fail -- against the lattice the sheets used to
be, which both must reject, or they are decoration.
"""
import math

import pytest

from adsflow.backend.ads import worker as wk
from adsflow.backend.ads.session import render
from adsflow.core import arrangement as ar
from adsflow.core import simsheet as ss

# What the symbols look like, pin by pin, relative to the origin. Two-pin parts as ADS
# draws them (measured on ADS 2026: lying down, pin 1 at the origin, pin 2 one unit
# right); the switch as the SDD2P two-port (pins 1 and 2 sharing the left edge).
LYING = {"1": (0.0, 0.0), "2": (1.0, 0.0)}
SDD2P = {"1": (0.0, 0.0), "2": (0.0, -0.25), "3": (1.0, 0.0), "4": (1.0, -0.25)}


def _sheet():
    sh = ss.build(ss.SheetDesign(), 1200e-6)
    placed, _ = render(sh.circuit)
    return sh, placed


def _geom(placed):
    out = {}
    for e in placed:
        if e.get("kind") == "Switch":
            out[e["model"]] = SDD2P
        elif len(e.get("pins") or {}) == 2:
            out[e["model"]] = LYING
    return out


def _pins(placed, geom, pos, angles):
    """Where every pin lands, from the planner's origins and angles: the drawing the
    planner means to produce, for checking the planner against its own checker."""
    out = {}
    for e in placed:
        g = geom.get(e["model"])
        if not g or e["name"] not in pos:
            continue
        ox, oy = pos[e["name"]]
        a = angles.get(e["name"], 0.0)
        out[e["name"]] = {k: list(wk._pin_at(geom, e["model"], k, (ox, oy), a)) for k in g}
    return out


def _plan_all(sh, placed):
    names = [e["name"] for e in placed]
    layout = ar.plan(placed, sh.spine, sh.section)
    geom = _geom(placed)
    pos, frames, angles = wk._arrange(names, sh.section, ss.SECTION_ORDER, ss.SECTION_ROW2,
                                      placed, geom, layout, sh.group)
    return names, layout, geom, pos, frames, angles


# ── the derivation ──

def test_the_half_bridge_falls_out_of_spine_and_shunts_without_being_named():
    """The reference draws the high side in the rail and the low side hanging from the
    switch node to ground. Nothing here says 'half-bridge': it follows from the declared
    spine and the netlist."""
    sh, placed = _sheet()
    lay = ar.plan(placed, sh.spine, sh.section)["Phase 1"]
    assert lay["nodes"] == ["vic", "sw1", "lx1", "vout"]
    assert [s["name"] for s in lay["spine"]] == ["SHS1", "L1", "RDCR1"]
    under_sw = sorted(c[0]["name"] for c in lay["shunts"]["sw1"])
    assert under_sw == ["CSW1", "DLS1", "SLS1"]
    assert [(p["name"], p["left_net"], p["right_net"]) for p in lay["parallel"]] == [("DHS1", "vic", "sw1")]
    assert len(lay["rest"]) == 20 and "RGH1A" in lay["rest"]


def test_banks_and_the_load_are_chains_down_to_ground():
    sh, placed = _sheet()
    lay = ar.plan(placed, sh.spine, sh.section)
    chain = lambda sec, node: [[m["name"] for m in c] for c in lay[sec]["shunts"][node]]
    assert chain("Input", "vin") == [["CIN", "LIN", "RIN"]]
    assert chain("Input", "src") == [["VIN"]]
    assert chain("Output and Load", "vout") == [["COUT", "LOUT", "ROUT"]]
    assert chain("Output and Load", "vload") == [["ILOAD", "RGNDP", "LGNDP"]]
    assert lay["Input"]["rest"] == [] and lay["Output and Load"]["rest"] == []
    # the ground end of every chain member is recorded, so it can be drawn downward
    cin = lay["Input"]["shunts"]["vin"][0]
    assert [(m["top_pin"], m["bottom_pin"]) for m in cin] == [("1", "2")] * 3


def test_a_chain_that_forks_or_ends_on_a_live_node_is_not_a_shunt():
    """A shunt is a path to ground that nothing else shares; anything else belongs to a
    cluster, not under a node where it would assert a meaning it does not have."""
    placed = [{"name": "RS", "kind": "R", "model": "m", "pins": {"1": "a", "2": "b"}},
              {"name": "C1", "kind": "C", "model": "m", "pins": {"1": "b", "2": "x"}},
              {"name": "R1", "kind": "R", "model": "m", "pins": {"1": "x", "2": "0"}},
              {"name": "R2", "kind": "R", "model": "m", "pins": {"1": "x", "2": "0"}},   # fork at x
              {"name": "C2", "kind": "C", "model": "m", "pins": {"1": "b", "2": "a"}}]   # back to a live node
    sections = {n: "S" for n in ("RS", "C1", "R1", "R2", "C2")}
    lay = ar.plan(placed, {"S": ["RS"]}, sections)["S"]
    assert lay["shunts"] == {"a": [], "b": []}
    assert [p["name"] for p in lay["parallel"]] == ["C2"]
    assert sorted(lay["rest"]) == ["C1", "R1", "R2"]


def test_every_part_has_a_declared_group_and_no_group_is_a_blob():
    sh, _ = _sheet()
    assert set(sh.group) == set(sh.section)
    sizes = {}
    for n, g in sh.group.items():
        sizes[g] = sizes.get(g, 0) + 1
    assert max(sizes.values()) <= 6, sizes


# ── the checks, against the lattice they must reject ──

def _lattice(sh, placed):
    """The old sheet: a uniform grid, every part at angle 0."""
    names = [e["name"] for e in placed]
    pos, _ = wk._section_plan(names, sh.section, ss.SECTION_ORDER, row2=ss.SECTION_ROW2)
    pos, _ = wk._relax(pos, placed, sh.section, sh.role, sh.repeat)
    return pos


def test_the_spacing_check_rejects_the_lattice_and_accepts_clusters():
    """'Whitespace between groups, not between parts', as a number: the nearest part
    outside a part's group against the nearest inside it. The first version of this
    check measured nearest-neighbour spread and could not tell clusters drawn at one
    pitch from a lattice -- both have every nearest neighbour at the same distance -- and
    it called the arranged Control section a lattice. That is the second check in this
    project found grading the wrong thing by the sheet it was built to pass."""
    sh, placed = _sheet()
    layout = ar.plan(placed, sh.spine, sh.section)
    old = ar.spacing(_lattice(sh, placed), sh.section, sh.group, layout)
    assert "Phase 1" in old["sections_still_a_lattice"]
    assert "Control" in old["sections_still_a_lattice"]
    assert all(r < ar.GROUP_SEPARATION for r in old["group_separation"].values()), old
    _, _, _, pos, _, _ = _plan_all(sh, placed)
    new = ar.spacing(pos, sh.section, sh.group, layout)
    assert new["sections_still_a_lattice"] == [], new
    assert min(new["group_separation"].values()) >= ar.GROUP_SEPARATION


def test_the_rail_check_rejects_the_lattice():
    """On the grid the spine parts sit wherever insertion order put them, nowhere near a
    line, and no shunt stands on its node. If this check passes that sheet it is nothing."""
    sh, placed = _sheet()
    layout = ar.plan(placed, sh.spine, sh.section)
    geom = _geom(placed)
    pins = _pins(placed, geom, _lattice(sh, placed), {})
    bad = ar.faults(pins, layout)
    kinds = {b["fault"] for b in bad}
    assert "spine part off the rail line" in kinds or "spine out of order" in kinds
    assert "shunt not upright, ground down" in kinds
    assert len(bad) > 10


def test_the_rail_check_is_silent_about_parts_the_sheet_does_not_carry():
    sh, placed = _sheet()
    layout = ar.plan(placed, sh.spine, sh.section)
    assert ar.faults({}, layout) == []


# ── the planner ──

def test_the_planner_draws_what_was_derived():
    """Every spine part on its rail in order, every chain upright under its node, the
    parallel diode under the high side -- as the checker reads it off the pins the planner
    puts there. Grading intent, yes: the ADS run is the real check, and this is what makes
    that run worth a licence."""
    sh, placed = _sheet()
    names, layout, geom, pos, frames, angles = _plan_all(sh, placed)
    assert set(pos) == set(names), sorted(set(names) - set(pos))
    pins = _pins(placed, geom, pos, angles)
    assert ar.faults(pins, layout) == []
    # pin-anchored parts came back with the angle that put them there
    assert angles["CIN"] in (90.0, 270.0) and angles["RSRC"] in (0.0, 180.0)
    assert angles["SLS1"] == 0.0                     # a switch is never turned


def test_no_two_parts_share_a_pin_and_nothing_leaves_its_frame():
    """_draw_nets refuses a sheet where two pins coincide, so the planner must never make
    one; and every part must sit inside its section's frame, which is what readability
    has always checked."""
    sh, placed = _sheet()
    names, layout, geom, pos, frames, angles = _plan_all(sh, placed)
    pins = _pins(placed, geom, pos, angles)
    seen = {}
    for ref, pp in pins.items():
        for k, (x, y) in pp.items():
            key = (round(x, 6), round(y, 6))
            assert key not in seen or seen[key] == ref, f"{seen.get(key)} and {ref} share a pin at {key}"
            seen[key] = ref
    # bounding boxes from the pins, which the frame has to hold with its padding
    boxes = {ref: [min(x for x, _ in pp.values()), min(y for _, y in pp.values()),
                   max(x for x, _ in pp.values()), max(y for _, y in pp.values())]
             for ref, pp in pins.items()}
    rects = [[x0, y0, x1, y1] for _, x0, y0, x1, y1 in frames]
    rep = ss.readability({"parts": boxes, "rects": rects, "texts": []}, sh.section)
    assert rep["parts_outside_any_frame"] == []
    assert rep["frames_that_overlap"] == []


def test_both_phases_are_arranged_identically_by_construction():
    sh, placed = _sheet()
    _, _, _, pos, _, _ = _plan_all(sh, placed)
    rel = {}
    for k in (1, 2):
        members = [n for n, s in sh.section.items() if s == f"Phase {k}"]
        x0 = min(pos[n][0] for n in members)
        y0 = max(pos[n][1] for n in members)
        rel[k] = {sh.role[n]: (round(pos[n][0] - x0, 6), round(pos[n][1] - y0, 6)) for n in members}
    assert rel[1] == rel[2]


def test_a_horizontal_intent_can_say_which_pin_goes_left():
    """The spine part's pin on the upstream node must be the left one, or the rail reads
    backwards through it. A lying symbol with pin 1 at the origin needs a half turn when
    pin 2 is upstream."""
    assert wk._angle_for({"axis": "horizontal", "left_pin": "1"}, LYING) == 0.0
    assert wk._angle_for({"axis": "horizontal", "left_pin": "2"}, LYING) == 180.0
