"""Declarations derived for a schematic nobody built through a Sheet, and the deliverable
sheet arranged from them: a rail through the power stage, banks under their rails, each
IC's parts at its pins.

The design here is the real one's shape in miniature: a controller, one power stage with
an inductor on its SW pin, an input and an output bank, a bias regulator, two headers, and
a compensation network and a divider on the controller's pins.
"""
import pytest

from adsflow.backend.ads import worker as wk
from adsflow.backend.ads.session import placed_of
from adsflow.backend.api import Component, Pin
from adsflow.core import arrangement as ar
from adsflow.core import declare
from adsflow.core import designnet
from adsflow.core import pinout as po_mod
from adsflow.core import sheetreview as sr
from adsflow.core.pinout import Pin as PPin
from adsflow.core.pinout import Pinout

LYING = {"1": (0.0, 0.0), "2": (1.0, 0.0)}

# the power stage's pinout as its datasheet gives it: VIN pin 1, SW pin 2, GND pin 3,
# BOOT pin 4, PWM pin 5 -- declared, so its symbol is drawn with VIN level with SW
STAGE = Pinout("DRMOS", [PPin("1", "VIN", "vin"), PPin("2", "SW", "sw"), PPin("3", "PGND", "gnd"),
                         PPin("4", "BOOT", "boot"), PPin("5", "PWM", "in")], "DRMOS datasheet", True)
PINOUTS = {"U2": STAGE}


def _ic_geom(n_pins: int):
    """Pins as _generate_symbol lays them without a declaration: alternating left and
    right, two units apart."""
    out = {}
    for i in range(n_pins):
        left = i % 2 == 0
        out[str(i + 1)] = (-2.25 if left else 2.25, -(i // 2) * 2.0 - (0.0 if left else 1.0))
    return out


def _planned(model: str, roomy=()):
    """The stage's symbol as the session plans it and the worker draws it: pin
    geometry, bounding box and the side of each pin."""
    plan = po_mod.symbol_plan(STAGE, title=model, roomy=roomy)
    xs = [q["x"] for q in plan["pins"]] + [plan["body"][0], plan["body"][2]]
    ys = [q["y"] for q in plan["pins"]] + [plan["body"][1], plan["title_at"][1] + plan["title_h"]]
    return (po_mod.plan_pins(plan), (min(xs), min(ys), max(xs), max(ys)),
            {q["number"]: q["side"] for q in plan["pins"]})


def _design():
    """A two-phase buck's worth of parts, keyed as designnet reads them back."""
    comps = {}

    def add(ref, pins, mpn=""):
        comps[ref] = designnet.Component(ref, "", {"MPN": mpn}, pins)
    # the power stage: VIN pin 1, SW pin 2, GND pin 3, BOOT pin 4, PWM pin 5
    add("U2", {"1": "VIN", "2": "SW1", "3": "GND", "4": "BOOT1", "5": "PWM1"}, "DRMOS")
    add("L1", {"1": "SW1", "2": "VOUT"}, "COIL")
    add("CB1", {"1": "BOOT1", "2": "SW1"})                     # bootstrap, at the BOOT pin
    # the controller: VCC pin 1, PWM pin 2, COMP pin 3, FB pin 4, GND pin 5, EN pin 6
    add("U1", {"1": "V3P3", "2": "PWM1", "3": "COMP", "4": "FB", "5": "GND", "6": "EN"}, "CTRL")
    add("RC", {"1": "COMP", "2": "CMID"})                     # compensation: R then C to ground
    add("CC", {"1": "CMID", "2": "GND"})
    add("RT", {"1": "VOUT", "2": "FB"})                       # the divider, at FB
    add("RB", {"1": "FB", "2": "GND"})
    add("REN", {"1": "EN", "2": "V3P3"})                      # pull-up, at EN
    # the bias regulator, VIN to V3P3, and its decoupling
    add("U5", {"1": "VIN", "2": "GND", "3": "V3P3"}, "LDO")
    for i in (3, 4, 5, 6):                                    # V3P3 is a rail: eight pins
        add(f"C{i}", {"1": "V3P3", "2": "GND"})
    for i in range(9):                                        # the banks and the rails' fanout
        add(f"CI{i}", {"1": "VIN", "2": "GND"})
        add(f"CO{i}", {"1": "VOUT", "2": "GND"})
    add("J1", {"1": "VIN", "2": "GND"})
    add("J2", {"1": "VOUT", "2": "GND"})
    add("J3", {"1": "EN", "2": "GND", "3": "V3P3"})
    nets = {}
    for ref, c in comps.items():
        for pin, net in c.pins.items():
            nets.setdefault(net, []).append((ref, pin))
    return designnet.Design("test", comps, nets)


INPUTS = {"refs": {"ic": "U2", "ic_vin": "1", "ic_sw": "2", "ic_gnd": "3", "inductor": "L1",
                   "cin": [f"CI{i}" for i in range(9)], "cout": [f"CO{i}" for i in range(9)]}}


def test_the_records_decide_what_they_record_and_the_netlist_the_rest():
    d = declare.derive(_design(), INPUTS)
    assert d.spine["Phase 1"] == [{"name": "U2", "left_pin": "1", "right_pin": "2"}, "L1"]
    assert d.spine["Input"] == [{"net": "VIN"}] and d.spine["Output"] == [{"net": "VOUT"}]
    assert d.sections["U2"] == d.sections["L1"] == d.sections["CB1"] == "Phase 1"
    assert d.sections["U1"] == "Controller"
    assert {d.sections[r] for r in ("RC", "CC", "RT", "RB", "REN")} == {"Controller"}
    assert all(d.sections[f"CI{i}"] == "Input" for i in range(9))
    assert all(d.sections[f"CO{i}"] == "Output" for i in range(9))
    assert d.sections["J1"] == "Input" and d.sections["J2"] == "Output"
    assert d.sections["J3"] == "Controller"
    assert d.sections["U5"] == "U5 LDO" and d.sections["C3"] == "U5 LDO", "a rail's bank goes to its source"
    assert d.order == ["Input", "Phase 1", "Output"]
    assert d.row2[0] == "Controller" and "U5 LDO" in d.row2
    assert any("from the suite's inputs" in n for n in d.notes)


def test_without_the_records_the_power_path_is_still_found():
    """The inductor on an IC pin makes the stage; the widest rail on the IC that is not
    the inductor's output is its input. Guessed, and said so."""
    d = declare.derive(_design(), None)
    assert d.spine["Phase 1"][0] == {"name": "U2", "left_pin": "1", "right_pin": "2"}
    assert sum(1 for r, s in d.sections.items() if s == "Input" and r.startswith("CI")) == 9
    assert any("taken as pin" in n for n in d.notes)


def test_the_plan_hangs_each_ics_parts_from_its_pins():
    design = _design()
    d = declare.derive(design, INPUTS)
    comps = [Component(r, "", c.fields, [Pin(k, "", v) for k, v in c.pins.items()],
                       "vrm_lib:" + r if len(c.pins) > 2 else "ads_rflib:R")
             for r, c in design.components.items()]
    placed = placed_of(comps, kinds=d.kinds)
    lay = ar.plan(placed, d.spine, d.sections)
    ph = lay["Phase 1"]
    assert ph["nodes"] == ["VIN", "SW1", "VOUT"]
    assert ph["spine"][0]["kind"] == "IC" and ph["spine"][1]["name"] == "L1"
    assert ph["periphery"] == {"U2": {"4": [{"name": "CB1", "near_pin": "1", "far_pin": "2"}]}}
    # nine capacitors under the input rail, and the header is not a tenth: a two-pin
    # connector looks exactly like a capacitor to the netlist and hung there until it
    # was declared a connector
    assert len(lay["Input"]["shunts"]["VIN"]) == 9 and "J1" in lay["Input"]["rest"]
    # a section with no rail is still planned: the controller's parts hang from its pins
    assert lay["Controller"]["spine"] == [] and lay["Controller"]["nodes"] == []
    hang = lay["Controller"]["periphery"]["U1"]
    assert [m["name"] for m in hang["3"]] == ["RC", "CC"], "the RC at COMP, R then C"
    assert hang["3"][1] == {"name": "CC", "near_pin": "1", "far_pin": "2"}
    assert {m["name"] for m in hang["4"]} == {"RT", "RB"}
    assert hang["6"] == [{"name": "REN", "near_pin": "1", "far_pin": "2"}]


def _arranged():
    design = _design()
    d = declare.derive(design, INPUTS, PINOUTS)
    comps = [Component(r, "", c.fields, [Pin(k, "", v) for k, v in c.pins.items()],
                       "vrm_lib:" + r if len(c.pins) > 2 else "ads_rflib:R")
             for r, c in design.components.items()]
    placed = placed_of(comps, kinds=d.kinds)
    geom = {e["model"]: (_ic_geom(len(e["pins"])) if len(e["pins"]) > 2 else LYING) for e in placed}
    boxes = {e["model"]: (-1.25, -(len(e["pins"]) + 1) // 2 * 2.0, 1.25, 1.0)
             for e in placed if len(e["pins"]) > 2}
    layout = ar.plan(placed, d.spine, d.sections)
    # the stage is drawn from its declared pinout, with room under the pins that
    # carry parts, exactly as the session plans it
    roomy = set(layout["Phase 1"]["periphery"].get("U2", {}))
    geom["vrm_lib:U2"], boxes["vrm_lib:U2"], u2_sides = _planned("vrm_lib:U2", roomy)
    names = [e["name"] for e in placed]
    pos, frames, angles = wk._arrange(names, d.sections, d.order, d.row2, placed, geom,
                                      layout, d.groups, boxes=boxes, sides={"vrm_lib:U2": u2_sides})
    return design, d, placed, geom, layout, pos, frames, angles


def _pins(placed, geom, pos, angles, layout):
    """Where every pin lands: the planner's angle where it anchored the part by its pins,
    else the angle the worker gives it from the layout-aware intent, as the worker does.
    A helper that left those parts lying down judged the drawing wrong in three places
    where the worker's drawing is right."""
    from adsflow.core import orient
    intent = orient.plan(placed, layout)
    out = {}
    for e in placed:
        g = geom.get(e["model"])
        if not g or e["name"] not in pos:
            continue
        a = angles.get(e["name"])
        if a is None:
            o = intent.get(e["name"])
            a = wk._angle_for(o.as_json() if o else None, g)
        out[e["name"]] = {k: list(wk._pin_at(geom, e["model"], k, pos[e["name"]], a)) for k in g}
    return out


def test_the_deliverable_is_drawn_as_a_rail_through_the_stage_with_banks_under_their_rails():
    design, d, placed, geom, layout, pos, frames, angles = _arranged()
    assert set(pos) == {e["name"] for e in placed}
    pins = _pins(placed, geom, pos, angles, layout)
    assert ar.faults(pins, layout) == []
    # the rail runs straight: in at VIN, out at SW at the same height, on to the
    # inductor to its right; the bootstrap hangs at BOOT
    assert pins["L1"]["1"][0] > pins["U2"]["2"][0]
    assert abs(pins["U2"]["1"][1] - pins["U2"]["2"][1]) < 1e-6 and abs(pins["L1"]["1"][1] - pins["U2"]["2"][1]) < 1e-6
    assert abs(pins["CB1"]["1"][1] - pins["U2"]["4"][1]) < 1e-6
    # the frame makes room for the body above the rail line, and the symbol read back
    # is the one declared
    assert po_mod.symbol_faults(pins["U2"], STAGE) == []
    # nine input capacitors under one node wrap into two rows of at most eight columns
    tops = sorted({round(pins[f"CI{i}"]["1"][1], 3) for i in range(9)})
    assert len(tops) == 2
    rects = [list(f[1:]) for f in frames]
    boxes = {ref: [min(x for x, _ in pp.values()), min(y for _, y in pp.values()),
                   max(x for x, _ in pp.values()), max(y for _, y in pp.values())]
             for ref, pp in pins.items()}
    from adsflow.core import simsheet as ss
    rep = ss.readability({"parts": boxes, "rects": rects, "texts": []}, d.sections)
    assert rep["parts_outside_any_frame"] == [] and rep["frames_that_overlap"] == []
    # and the whole review agrees with the drawing, orientation included: the parts hung
    # from pins stand upright, and the per-part rule has to know that
    full = sr.assess({"parts": boxes, "pins": pins, "rects": rects, "texts": [], "wires": []},
                     placed, d.sections, d.groups, d.spine, pinouts=PINOUTS)
    assert full["parts_drawn_the_wrong_way"] == [], full["parts_drawn_the_wrong_way"]
    assert full["symbol_faults"] == []
    assert full["verdict"] == "readable", full["verdict"]
    seen = {}
    for ref, pp in pins.items():
        for k, (x, y) in pp.items():
            key = (round(x, 6), round(y, 6))
            assert key not in seen or seen[key] == ref, f"{seen.get(key)} and {ref} share a pin"
            seen[key] = ref


def test_the_check_rejects_a_part_drawn_away_from_its_pin():
    """The part-selection sheet as it stands has the controller's parts in a field around
    it; the check must say so, or it is decoration."""
    design, d, placed, geom, layout, pos, frames, angles = _arranged()
    lay = layout
    pins = _pins(placed, geom, pos, angles, layout)
    far = {k: v for k, v in pins.items()}
    far["RC"] = {"1": [pins["U1"]["3"][0] - 30.0, pins["U1"]["3"][1] - 7.0], "2": [pins["U1"]["3"][0] - 30.0, pins["U1"]["3"][1] - 8.0]}
    bad = ar.faults(far, lay)
    assert {b["fault"] for b in bad if b["ref"] == "RC"} == {"not on its pin's row", "too far from the pin it serves"}


def test_a_stage_drawn_without_its_pinout_bends_the_rail_and_the_check_says_so():
    """The generic symbol alternates pins by number: VIN and SW land at different
    heights, the rail bends through the body, and the fault names the fix."""
    design = _design()
    d = declare.derive(design, INPUTS)
    comps = [Component(r, "", c.fields, [Pin(k, "", v) for k, v in c.pins.items()],
                       "vrm_lib:" + r if len(c.pins) > 2 else "ads_rflib:R")
             for r, c in design.components.items()]
    placed = placed_of(comps, kinds=d.kinds)
    geom = {e["model"]: (_ic_geom(len(e["pins"])) if len(e["pins"]) > 2 else LYING) for e in placed}
    boxes = {e["model"]: (-1.25, -(len(e["pins"]) + 1) // 2 * 2.0, 1.25, 1.0)
             for e in placed if len(e["pins"]) > 2}
    layout = ar.plan(placed, d.spine, d.sections)
    names = [e["name"] for e in placed]
    pos, frames, angles = wk._arrange(names, d.sections, d.order, d.row2, placed, geom,
                                      layout, d.groups, boxes=boxes)
    pins = _pins(placed, geom, pos, angles, layout)
    bad = ar.faults(pins, layout)
    assert [b["ref"] for b in bad] == ["U2"] and bad[0]["fault"].startswith("rail bends through the IC")


def test_the_declared_pinout_names_the_rail_pins_and_a_disagreement_with_the_inputs():
    d = declare.derive(_design(), INPUTS, PINOUTS)
    assert d.spine["Phase 1"][0] == {"name": "U2", "left_pin": "1", "right_pin": "2"}
    assert any("from its declared pinout (DRMOS datasheet)" in n for n in d.notes)
    assert not any("inputs say" in n for n in d.notes)
    said = {"refs": dict(INPUTS["refs"], ic_vin="4")}
    d2 = declare.derive(_design(), said, PINOUTS)
    assert d2.spine["Phase 1"][0]["left_pin"] == "1", "the datasheet's pin, not the inputs' guess"
    assert any("the suite's inputs say VIN is pin 4; the pinout says 1" in n for n in d2.notes)


def test_fanout_counts_parts_so_a_stage_with_all_its_pins_is_still_a_stage():
    """Drawn with every datasheet pin, a power stage puts six VIN pins on the input rail
    and ten SW pins on its switch node. Counted in pins, the switch node had eleven and
    passed for a rail; the stage vanished and the sheet lost its phases."""
    design = _design()
    u2 = design.components["U2"]
    for n in range(25, 31):
        u2.pins[str(n)] = "VIN"
    for n in range(10, 20):
        u2.pins[str(n)] = "SW1"
    del u2.pins["1"], u2.pins["2"]
    nets = {}
    for ref, c in design.components.items():
        for pin, net in c.pins.items():
            nets.setdefault(net, []).append((ref, pin))
    design = designnet.Design("test", design.components, nets)
    full = Pinout("DRMOS", [PPin(str(n), "VIN", "vin") for n in range(25, 31)]
                  + [PPin(str(n), "SW", "sw") for n in range(10, 20)]
                  + [PPin("3", "PGND", "gnd"), PPin("4", "BOOT", "boot"), PPin("5", "PWM", "in")],
                  "DRMOS datasheet", True)
    d = declare.derive(design, {"refs": {"ic": "U2", "inductor": "L1"}}, {"U2": full})
    assert d.spine["Phase 1"] == [{"name": "U2", "left_pin": "25", "right_pin": "10"}, "L1"]
    assert d.sections["U1"] == "Controller"
    comps = [Component(r, "", c.fields, [Pin(k, "", v) for k, v in c.pins.items()],
                       "vrm_lib:" + r if len(c.pins) > 2 else "ads_rflib:R")
             for r, c in design.components.items()]
    lay = ar.plan(placed_of(comps, kinds=d.kinds), d.spine, d.sections)
    assert ar.fanout(placed_of(comps))["SW1"] == 3, "U2, L1 and the bootstrap capacitor: parts, not the twelve pins"
    assert lay["Phase 1"]["periphery"] == {"U2": {"4": [{"name": "CB1", "near_pin": "1", "far_pin": "2"}]}}
