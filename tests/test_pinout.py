"""A declared pinout: every datasheet pin with its name and its function, quoted from the
cached datasheet; the symbol planned from it with the pins grouped by side; and the check
that reads a drawn symbol back against the declaration."""
import json

import pytest

from adsflow.core import partdata, pinout
from adsflow.core.pinout import Pin, Pinout

STAGE = Pinout("DRMOS", [
    Pin("25", "VIN", "vin"), Pin("26", "VIN", "vin"), Pin("27", "VIN", "vin"),
    Pin("4", "VDRV", "supply"), Pin("3", "VCC", "supply"),
    Pin("34", "PWM", "in"), Pin("35", "EN", "in"), Pin("1", "VOS", "in"),
    Pin("10", "SW", "sw"), Pin("11", "SW", "sw"), Pin("33", "BOOT", "boot"), Pin("32", "PHASE", "boot"),
    Pin("36", "TOUT", "out"),
    Pin("5", "PGND", "gnd"), Pin("7", "PGND", "gnd"), Pin("2", "LGND", "gnd"), Pin("31", "NC", "nc"),
], "DRMOS datasheet 2.0", True)


def test_the_sides_follow_the_groups_and_the_order_the_numbers():
    s = pinout.sides(STAGE)
    assert [q.name for q in s["left"]] == ["VIN", "VIN", "VIN", "VCC", "VDRV", "VOS", "PWM", "EN"]
    assert [q.number for q in s["right"]] == ["10", "11", "32", "33", "36"]
    assert [q.name for q in s["bottom"]] == ["LGND", "PGND", "PGND", "NC"]
    assert pinout.rail_pins(STAGE) == ("25", "10")
    assert pinout.rail_pins(STAGE, ["26", "11", "5"]) == ("26", "11"), "the first connected one"


def test_the_plan_puts_vin_and_sw_level_at_the_top_and_the_grounds_along_the_bottom():
    plan = pinout.symbol_plan(STAGE)
    xy = pinout.plan_pins(plan)
    assert xy["25"][1] == xy["10"][1] == 0.0
    assert xy["25"][0] < plan["body"][0] < 0 < plan["body"][2] < xy["10"][0]
    assert pinout.symbol_faults(xy, STAGE) == []
    bottoms = {n: xy[n] for n in ("2", "5", "7", "31")}
    assert len({y for _, y in bottoms.values()}) == 1
    assert min(y for _, y in bottoms.values()) < plan["body"][1]
    # a run of one name along the bottom is named once, over the run
    named = [q for q in plan["pins"] if q["side"] == "bottom" and q["show_name"]]
    assert [q["name"] for q in named] == ["LGND", "PGND", "NC"]
    # term names are unique per pin where the datasheet name repeats, and ADS-safe:
    # the slash of TOUT/FLT and the hash of TALERT# stay in the drawn text only
    odd = Pinout("X", [Pin("1", "TOUT/FLT", "out"), Pin("2", "TALERT#", "out"), Pin("3", "TOUT_FLT", "out")])
    terms = [q["term"] for q in plan["pins"]]
    assert len(terms) == len(set(terms)) and "VIN_25" in terms and "VOS" in terms
    odd_terms = [q["term"] for q in pinout.symbol_plan(odd)["pins"]]
    assert odd_terms == ["TOUT_FLT", "TALERT_", "TOUT_FLT_3"]
    assert [q["name"] for q in pinout.symbol_plan(odd)["pins"]] == ["TOUT/FLT", "TALERT#", "TOUT_FLT"]


def test_a_pin_that_carries_parts_gets_room_under_it():
    tight = pinout.plan_pins(pinout.symbol_plan(STAGE))
    roomy = pinout.plan_pins(pinout.symbol_plan(STAGE, roomy={"4"}))
    left = [q.number for q in pinout.sides(STAGE)["left"]]
    i = left.index("4")
    assert tight[left[i]][1] - tight[left[i + 1]][1] == pinout.PITCH
    assert roomy[left[i]][1] - roomy[left[i + 1]][1] == pinout.ROOM
    assert roomy["25"][1] == roomy["10"][1] == 0.0, "the rail pins stay where they are"
    assert pinout.symbol_faults(roomy, STAGE) == []


def test_the_readback_check_rejects_a_symbol_drawn_otherwise():
    xy = pinout.plan_pins(pinout.symbol_plan(STAGE))
    swapped = dict(xy)
    swapped["10"], swapped["36"] = xy["36"], xy["10"]            # SW no longer level with VIN
    faults = {f["fault"] for f in pinout.symbol_faults(swapped, STAGE)}
    assert any("not level" in f for f in faults)
    gone = {k: v for k, v in xy.items() if k != "31"}
    assert [f["pin"] for f in pinout.symbol_faults(gone, STAGE)] == ["31"]
    off = dict(xy)
    off["36"] = (xy["36"][0], xy["36"][1] + 0.1)
    assert any(f["fault"] == "off the grid" for f in pinout.symbol_faults(off, STAGE))
    close = dict(xy)
    close["36"] = (xy["11"][0], xy["11"][1] - 0.5)
    assert any("closer than the pitch" in f["fault"] for f in pinout.symbol_faults(close, STAGE))


def test_the_declaration_check_names_what_the_schematic_connects_and_it_lacks():
    assert pinout.check(STAGE, ["25", "10", "5"]) == []
    bad = pinout.check(STAGE, ["25", "99"])
    assert bad == ["the schematic connects pin 99, which the pinout does not declare"]
    twice = Pinout("X", [Pin("1", "A", "in"), Pin("1", "B", "out"), Pin("2", "C", "sideways")])
    msgs = pinout.check(twice)
    assert any("declared twice" in m for m in msgs) and any("sideways" in m for m in msgs)
    assert pinout.unconnected(STAGE, ["25", "10", "5", "2"]) and \
        "31" not in [q.number for q in pinout.unconnected(STAGE, ["25"])], "NC is not an open pin"


def test_a_quote_names_a_pin_by_number_by_range_or_as_the_pad():
    assert pinout.pin_in_quote("25-30 VIN POWER", "27")
    assert pinout.pin_in_quote("5, 7-9, 20- 24, 40 PGND GND", "22")
    assert pinout.pin_in_quote("5, 7-9, 20- 24, 40 PGND GND", "40")
    assert not pinout.pin_in_quote("5, 7-9, 20- 24, 40 PGND GND", "6")
    assert pinout.pin_in_quote("PAD AGND Power Analog ground.", "41")
    assert not pinout.pin_in_quote("11 PWM1 D [O]", "1")


@pytest.fixture()
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("ADSFLOW_PARTS_DIR", str(tmp_path / "parts"))
    d = tmp_path / "parts" / "XYZ1000DDA"
    d.mkdir(parents=True)
    (d / "part.json").write_text(json.dumps({"mpn": "XYZ1000DDA", "role": "ic", "manufacturer": "Acme",
                                             "document": {"doc_id": "Rev. B"}, "fields": {}}))
    (d / "datasheet.txt").write_text(
        "=== page 1 ===\nBuck regulator XYZ1000\n"
        "=== page 2 ===\nPIN FUNCTIONS\nPin #\nName\n1\nVIN\nPower\n2\nSW\nOutput\n"
        "3, 4\nPGND\nGround\n5\nFB\nInput\nPAD\nAGND\nPower\n", encoding="utf-8")
    return tmp_path


def test_a_pinout_is_recorded_only_with_every_pin_quoted_from_its_page(cache):
    pins = [{"number": 1, "name": "VIN", "group": "vin", "page": 2, "quote": "1 VIN Power"},
            {"number": 2, "name": "SW", "group": "sw", "page": 2, "quote": "2 SW Output"},
            {"number": 3, "name": "PGND", "group": "gnd", "page": 2, "quote": "3, 4 PGND Ground"},
            {"number": 4, "name": "PGND", "group": "gnd", "page": 2, "quote": "3, 4 PGND Ground"},
            {"number": 5, "name": "FB", "group": "in", "page": 2, "quote": "5 FB Input"},
            {"number": 6, "name": "AGND", "group": "gnd", "page": 2, "quote": "PAD AGND Power",
             "note": "the exposed pad, pad 6 on the footprint"}]
    out = partdata.record_pinout("XYZ1000DDA", pins)
    assert out["recorded"] and out["pins"] == 6 and out["sourced"]
    assert out["sides"]["left"] == ["1 VIN", "5 FB"] and out["sides"]["bottom"] == ["3 PGND", "4 PGND", "6 AGND"]
    po = partdata.pinout("XYZ1000DDA")
    assert po.sourced and "Acme XYZ1000DDA datasheet Rev. B" == po.source
    assert po.by_number()["6"].note.startswith("the exposed pad")
    # one bad quote and nothing is recorded: a half declaration draws a wrong symbol
    bad = pins[:5] + [{"number": 6, "name": "AGND", "group": "gnd", "page": 2, "quote": "6 AGND Power"}]
    out = partdata.record_pinout("XYZ1000DDA", bad)
    assert not out["recorded"] and out["rejected"] == [
        {"number": "6", "name": "AGND", "reason": "quote not found verbatim on page 2"}]
    assert len(partdata.pinout("XYZ1000DDA").pins) == 6, "the earlier declaration stands"
    wrong_pin = [{"number": 7, "name": "VIN", "group": "vin", "page": 2, "quote": "1 VIN Power"}]
    assert partdata.record_pinout("XYZ1000DDA", wrong_pin)["rejected"][0]["reason"] == "the quote does not name pin 7"
    wrong_name = [{"number": 1, "name": "PVIN", "group": "vin", "page": 2, "quote": "1 VIN Power"}]
    assert "does not contain the name" in partdata.record_pinout("XYZ1000DDA", wrong_name)["rejected"][0]["reason"]


def test_a_hand_declaration_is_kept_and_says_so(cache, monkeypatch):
    monkeypatch.setenv("ADSFLOW_PARTS_DIR", str(cache / "parts"))
    with pytest.raises(ValueError, match="fetch the datasheet first"):
        partdata.record_pinout("NOSHEET", [{"number": 1, "name": "A", "group": "in"}])
    out = partdata.record_pinout("NOSHEET", [{"number": 1, "name": "A", "group": "in"},
                                             {"number": 2, "name": "G", "group": "gnd"}], hand=True)
    assert out["recorded"] and not out["sourced"]
    po = partdata.pinout("NOSHEET")
    assert not po.sourced and "by hand" in po.source and po.pins[0].page is None
    assert partdata.part("NOSHEET")["pinout"]["digest"] == pinout.digest(po)


def test_the_tool_declares_through_the_cache(cache):
    from adsflow import tools
    with pytest.raises(ValueError, match="pinout needs pins"):
        tools.fetch_part_data("pinout", mpn="XYZ1000DDA")
    out = tools.fetch_part_data("pinout", mpn="XYZ1000DDA",
                                pins=[{"number": 1, "name": "VIN", "group": "vin", "page": 2, "quote": "1 VIN Power"},
                                      {"number": 2, "name": "SW", "group": "sw", "page": 2, "quote": "2 SW Output"}])
    assert out["recorded"] and tools.fetch_part_data("status", mpn="XYZ1000DDA")["pinout"]["sourced"]
