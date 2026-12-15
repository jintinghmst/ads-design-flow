"""Stage 4: the board. The layout tools are refused until the user has accepted the schematic
review, and what they draw reads back as the stackup, the footprints and the copper that went in.
"""
import json

import pytest

from adsflow import tools
from adsflow.backend.api import Component, Pin, Placement, Pour, StackLayer, Stackup, Trace, ViaPlacement
from adsflow.backend.fake import FakeBackend
from adsflow.core import design

REQ = design.Requirement("R-01", "Output ripple", "Vout ripple", "Vin 24 V, Iout 1 A", "<= 50 mVpp", "user")
PART = design.PartChoice("Output inductor", "XAL6060-223", ["22 uH, Isat 4 A"], ["R-01"])

# a two-layer 1.6 mm FR-4 board, the way a fabricator quotes one
STACK = [{"name": "top", "role": "conductor", "thickness_mm": 0.035, "material": "Copper"},
         {"name": "core", "role": "dielectric", "thickness_mm": 1.6, "material": "FR_4"},
         {"name": "bottom", "role": "conductor", "thickness_mm": 0.035, "material": "Copper"}]
OUTLINE = [[0.0, 0.0], [30.0, 0.0], [30.0, 20.0], [0.0, 20.0]]


def _stackup() -> Stackup:
    return Stackup([StackLayer(**l) for l in STACK], "Fab X stackup rev B")


def _at_stage_4(tmp_path):
    """A project the user has taken through both gates, so the layout may start."""
    fake = FakeBackend.create(tmp_path)
    fake.build_schematic(
        [Component("L1", "22uH", {"MPN": "XAL6060-223"}, [Pin("1"), Pin("2")], "ads_rflib:L"),
         Component("C1", "22uF", {"MPN": "GRM32ER71E226KE15"}, [Pin("1"), Pin("2")], "ads_rflib:C")],
        [("L1", "1", "SW"), ("L1", "2", "VOUT"), ("C1", "1", "VOUT"), ("C1", "2", "GND")])
    design.write_spec(tmp_path, "Buck", [REQ], documents=[])
    design.approve(tmp_path, design.SPEC, "user", "I accept", documents=[])
    design.write_parts(tmp_path, "Buck", [PART], documents=[])
    js = tmp_path / "iteration1" / "sim" / "results" / design.RESULTS
    js.parent.mkdir(parents=True, exist_ok=True)
    js.write_text(json.dumps({"checks": [{"name": "R-01 Output ripple", "status": "PASS",
                                          "result": "ok", "to_complete": "", "assumptions": [],
                                          "layout": False}],
                              "notes": [],
                              "suite": {"stage": "schematic",
                                        "schematic_fingerprint": fake.schematic_fingerprint()}}),
                  encoding="utf-8")
    design.write_review(tmp_path, documents=[])
    design.approve(tmp_path, design.REVIEW, "user", "go ahead with the layout", documents=[])
    assert design.status(tmp_path)["stage"] == 4
    return fake


# ── the gate ──

def test_the_board_is_refused_until_the_review_is_accepted(tmp_path):
    FakeBackend.create(tmp_path)
    for call in (lambda: tools.start_board(str(tmp_path), STACK, OUTLINE),
                 lambda: tools.place_parts(str(tmp_path), [{"ref": "L1", "x_mm": 1.0, "y_mm": 1.0}]),
                 lambda: tools.route_board(str(tmp_path), traces=[])):
        with pytest.raises(PermissionError, match="layout is not allowed yet"):
            call()


def test_a_bare_outline_is_not_a_laid_out_board(tmp_path):
    """Starting the board does not by itself move the design on to stage 5: a stackup and an
    outline with no parts on them is not something to verify."""
    fake = _at_stage_4(tmp_path)
    tools.start_board(str(tmp_path), STACK, OUTLINE, source="Fab X stackup rev B")
    assert not fake.board_laid_out() and design.status(tmp_path)["stage"] == 4
    tools.place_parts(str(tmp_path), [{"ref": "L1", "x_mm": 10.0, "y_mm": 5.0}])
    assert fake.board_laid_out() and design.status(tmp_path)["stage"] == 5


# ── what the board holds ──

def test_the_board_reads_back_what_was_drawn(tmp_path):
    _at_stage_4(tmp_path)
    p = str(tmp_path)
    out = tools.start_board(p, STACK, OUTLINE, source="Fab X stackup rev B")
    assert out["conductors"] == ["top", "bottom"] and out["outline_points"] == 4

    placed = tools.place_parts(p, [{"ref": "L1", "x_mm": 10.0, "y_mm": 5.0, "angle": 90.0},
                                   {"ref": "C1", "x_mm": 14.0, "y_mm": 5.0, "side": "bottom"}])
    assert placed["placed"] == ["L1", "C1"] and placed["without_footprint"] == []

    tools.route_board(p, traces=[{"net": "VOUT", "layer": "top",
                                  "points": [[10.0, 5.0], [14.0, 5.0]], "width_mm": 0.5}],
                      vias=[{"net": "GND", "x_mm": 12.0, "y_mm": 2.0, "drill_mm": 0.3, "pad_mm": 0.6}],
                      pours=[{"net": "GND", "layer": "bottom", "outline": OUTLINE}])

    board = tools.read_board(p)
    assert board["stackup"]["source"] == "Fab X stackup rev B"
    assert [l["name"] for l in board["stackup"]["layers"]] == ["top", "core", "bottom"]
    assert board["footprints"]["L1"]["angle"] == 90.0
    assert board["footprints"]["C1"]["side"] == "bottom"
    assert len(board["traces"]) == 1 and len(board["vias"]) == 1 and len(board["pours"]) == 1
    assert board["fingerprint"]


def test_copper_may_only_go_on_a_layer_of_the_stackup(tmp_path):
    _at_stage_4(tmp_path)
    p = str(tmp_path)
    tools.start_board(p, STACK, OUTLINE)
    with pytest.raises(ValueError, match="unknown layer 'inner1'"):
        tools.route_board(p, traces=[{"net": "VOUT", "layer": "inner1",
                                      "points": [[0.0, 0.0], [1.0, 0.0]], "width_mm": 0.3}])


def test_a_part_that_is_not_on_the_schematic_is_refused(tmp_path):
    _at_stage_4(tmp_path)
    p = str(tmp_path)
    tools.start_board(p, STACK, OUTLINE)
    with pytest.raises(ValueError, match="R9 is not on the schematic"):
        tools.place_parts(p, [{"ref": "R9", "x_mm": 1.0, "y_mm": 1.0}])


def test_a_stackup_must_make_sense(tmp_path):
    _at_stage_4(tmp_path)
    p = str(tmp_path)
    with pytest.raises(ValueError, match="at least three points"):
        tools.start_board(p, STACK, [[0.0, 0.0], [1.0, 0.0]])
    with pytest.raises(ValueError, match="repeats a layer name"):
        tools.start_board(p, [STACK[0], dict(STACK[1]), dict(STACK[2], name="top")], OUTLINE)
    with pytest.raises(ValueError, match="thickness_mm must be positive"):
        tools.start_board(p, [dict(STACK[0], thickness_mm=0.0)] + STACK[1:], OUTLINE)
    with pytest.raises(ValueError, match="at least one conductor"):
        tools.start_board(p, [STACK[1]], OUTLINE)


def test_the_board_must_be_started_before_anything_is_placed(tmp_path):
    _at_stage_4(tmp_path)
    with pytest.raises(ValueError, match="no board yet"):
        tools.place_parts(str(tmp_path), [{"ref": "L1", "x_mm": 1.0, "y_mm": 1.0}])


# ── the real thing ──

@pytest.mark.ads
@pytest.mark.slow
def test_a_board_is_built_in_ads(tmp_path):
    """The whole of stage 4 in ADS: substrate, outline, footprints and copper, read back."""
    from adsflow.backend.api import CONFIG, open_backend
    (tmp_path / CONFIG).write_text(json.dumps({"backend": "ads", "workspace": "wrk",
                                               "library": "blib", "cell": "board"}), encoding="utf-8")
    b = open_backend(tmp_path)
    b.build_schematic(
        [Component("L1", "22 uH", {"MPN": "XAL6060-223"}, [Pin("1", "", "SW"), Pin("2", "", "VOUT")],
                   "ads_rflib:L"),
         Component("C1", "22 uF", {"MPN": "GRM32ER71E226KE15"}, [Pin("1", "", "VOUT"), Pin("2", "", "GND")],
                   "ads_rflib:C")], [])
    assert not b.board_laid_out()

    out = b.start_board(_stackup(), [(0.0, 0.0), (30.0, 0.0), (30.0, 20.0), (0.0, 20.0)])
    assert out["conductors"] == ["top", "bottom"]
    assert [n for n, _, _ in out["substrate"]["layers"]] == [1, 2]       # cond and cond2
    assert not b.board_laid_out()                                       # an outline is not a board

    placed = b.place([Placement("L1", 10.0, 5.0, 90.0), Placement("C1", 14.0, 5.0)])
    assert placed["placed"] == ["L1", "C1"] and placed["without_footprint"] == []
    assert b.board_laid_out() and b.board_fingerprint()

    counts = b.add_copper([Trace("VOUT", "top", [(10.0, 5.0), (14.0, 5.0)], 0.5)],
                          [ViaPlacement("GND", 12.0, 2.0, 0.3, 0.6)],
                          [Pour("GND", "bottom", [(0.0, 0.0), (30.0, 0.0), (30.0, 20.0), (0.0, 20.0)])])
    assert counts == {"traces": 1, "vias": 1, "pours": 1}

    board = b.read_board()
    assert sorted(p["ref"] for p in board["placements"]) == ["C1", "L1"]
    assert board["stackup"]["source"] == "Fab X stackup rev B"
    assert (tmp_path / "wrk" / "blib" / "board" / "layout").is_dir()
