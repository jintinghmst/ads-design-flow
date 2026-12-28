"""The picture is drawn from what ADS keeps: each symbol's own strokes placed by the
instance's orientation, wires by their vertices, names and values and net labels where
ADS put them. The placement rule is the one measured on ADS 2026."""
from pathlib import Path

from adsflow.core import sheetview as sv


def test_placement_matches_what_ads_reads_back_for_a_turned_capacitor():
    # a C placed at angle -90 reads back as R270 with its body at (y, -x) from the origin
    assert sv.place(1.0, 0.0, "R270", (-16.0, -2.0)) == (-16.0, -3.0)
    assert sv.place(0.0, 0.125, "R270", (-16.0, -2.0)) == (-15.875, -2.0)
    assert sv.place(1.0, 0.0, "R0", (3.0, 4.0)) == (4.0, 4.0)
    assert sv.place(1.0, 0.0, "R90") == (0.0, 1.0) and sv.place(1.0, 0.0, "R180") == (-1.0, 0.0)
    assert sv.place(1.0, 0.5, "MX") == (1.0, -0.5) and sv.place(1.0, 0.5, "MY") == (-1.0, 0.5)
    assert sv.place(1.0, 0.0, "MYR90") == (0.0, -1.0)
    assert sv.rotation_of("MXR90") == 90 and sv.rotation_of("R0") == 0


def test_symbol_strokes_follow_the_instance():
    shapes = [{"kind": "line", "points": [[0.0, 0.0], [0.25, 0.0]]},
              {"kind": "arc", "center": [0.5, 0.0], "radius": 0.075, "start": 0.0, "sweep": 180.0},
              {"kind": "ellipse", "bbox": [0.2, 0.0, 0.3, 0.1]},
              {"kind": "rect", "bbox": [-1.0, -1.0, 1.0, 1.0]},
              {"kind": "text", "text": "VIN", "bbox": [0, 0, 1, 0.3], "height": 0.3}]
    strokes = sv.symbol_polylines(shapes, "R270", (10.0, 10.0))
    assert len(strokes) == 4, "texts are not strokes"
    assert strokes[0] == [(10.0, 10.0), (10.0, 9.75)]
    arc = strokes[1]
    assert abs(arc[0][0] - 10.0) < 1e-9 and abs(arc[0][1] - 9.425) < 1e-9          # (0.575, 0) turned
    assert max(x for x, _ in arc) > 10.0 + 0.07, "the bump lies to the right once turned"


def test_wires_are_read_as_vertices_or_as_the_box_of_a_straight_one():
    assert sv.wire_points([[0, 0], [0, 2], [3, 2]]) == [(0.0, 0.0), (0.0, 2.0), (3.0, 2.0)]
    assert sv.wire_points([1.0, 2.0, 4.0, 2.0]) == [(1.0, 2.0), (4.0, 2.0)]
    assert sv.wire_points([]) == []


def test_the_picture_draws_symbols_values_and_net_names(tmp_path):
    geom = {
        "parts": {"C1": [-0.125, -1.0, 0.125, 0.0], "U1": [4.0, -3.0, 9.0, 0.0]},
        "pins": {"C1": {"1": [0.0, 0.0], "2": [0.0, -1.0]}},
        "rects": [[-2.0, -5.0, 12.0, 2.0]],
        "texts": [{"text": "Input", "bbox": [-2.0, 2.0, 0.0, 2.5]}],
        "wires": [[[0.0, 0.0], [0.0, 1.0], [4.0, 1.0]], [0.0, -1.0, 0.0, -1.5]],
        "labels": [{"text": "VIN", "bbox": [0.1, 1.0, 0.8, 1.3]}],
        "instances": {"C1": {"cell": "ads_rflib:C", "origin": [0.0, 0.0], "orient": "R270", "value": "22 uF",
                             "annotation": [0.2, -0.6, 0.9, 0.0], "sim": False},
                      "U1": {"cell": "vrm_lib:CTRL", "origin": [6.5, -1.0], "orient": "R0", "value": "",
                             "annotation": [4.0, -3.5, 4.6, -3.1], "sim": False},
                      "G1": {"cell": "ads_rflib:GROUND", "origin": [0.0, -1.5], "orient": "R270", "value": "",
                             "annotation": None, "sim": True}},
        "symbols": {"ads_rflib:C": {"shapes": [{"kind": "line", "points": [[0.0, 0.0], [0.4375, 0.0]]},
                                               {"kind": "arc", "center": [0.2625, 0.0], "radius": 0.175,
                                                "start": 315.0, "sweep": 90.0}]},
                    "vrm_lib:CTRL": {"shapes": [{"kind": "rect", "bbox": [-1.5, -1.0, 1.5, 1.0]},
                                                {"kind": "text", "text": "VIN", "bbox": [-1.3, -0.15, -0.6, 0.15], "height": 0.3}]},
                    "ads_rflib:GROUND": {"shapes": [{"kind": "line", "points": [[0.0, 0.0], [0.125, 0.0]]}]}},
    }
    out = sv.render(geom, tmp_path / "sheet.png", "test")
    assert Path(out).is_file() and Path(out).stat().st_size > 1000
    # a part whose symbol is unknown is still drawn, as its box
    geom["symbols"].pop("vrm_lib:CTRL")
    out = sv.render(geom, tmp_path / "sheet2.png")
    assert Path(out).is_file()


def test_texts_are_anchored_as_ads_aligns_them_and_frames_are_named():
    assert sv.anchor([0.0, 0.0, 1.0, 0.3], "CENTER_LEFT") == (0.0, 0.15, "left", "center")
    assert sv.anchor([0.0, 0.0, 1.0, 0.3], "CENTER_RIGHT") == (1.0, 0.15, "right", "center")
    assert sv.anchor([0.0, 0.0, 1.0, 0.3], "LOWER_CENTER") == (0.5, 0.0, "center", "bottom")
    assert sv.anchor([0.0, 0.0, 1.0, 0.3], "whatever") == (0.5, 0.15, "center", "center")
    geom = {"rects": [[0.0, -10.0, 20.0, 0.0], [25.0, -10.0, 40.0, 0.0]],
            "texts": [{"text": "Phase 1", "bbox": [0.0, 0.6, 3.0, 1.2]}]}
    assert sv.frames_of(geom) == [("Phase 1", [0.0, -10.0, 20.0, 0.0]), ("frame 2", [25.0, -10.0, 40.0, 0.0])]


def test_a_crop_draws_one_section_at_its_own_scale(tmp_path):
    geom = {"parts": {"C1": [-0.125, -1.0, 0.125, 0.0]}, "pins": {},
            "rects": [[-2.0, -5.0, 12.0, 2.0], [20.0, -5.0, 40.0, 2.0]],
            "texts": [{"text": "Input", "bbox": [-2.0, 2.6, 0.0, 3.1]}],
            "wires": [[[0.0, 0.0], [0.0, 1.0], [4.0, 1.0]]], "labels": [],
            "instances": {"C1": {"cell": "ads_rflib:C", "origin": [0.0, 0.0], "orient": "R270", "value": "22 uF",
                                 "annotation": [0.2, -0.6, 0.9, 0.0], "sim": False}},
            "symbols": {"ads_rflib:C": {"shapes": [{"kind": "line", "points": [[0.0, 0.0], [0.4375, 0.0]]}]}}}
    whole = sv.render(geom, tmp_path / "whole.png")
    part = sv.render(geom, tmp_path / "input.png", "Input", crop=[-2.0, -5.0, 12.0, 2.0])
    assert whole.is_file() and part.is_file()
