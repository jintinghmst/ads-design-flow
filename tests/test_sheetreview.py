"""The render-and-critique loop as one function, and its verdict as a thing that can fail.

The loop found both layout faults the geometric checks had passed, and it was run by
hand each time. These tests cover the checking half without a licence -- on the sheet
the planner draws and on the lattice it replaced -- and that the loop refuses rather
than invents when nothing can draw.
"""
import json

import pytest

from adsflow.backend.ads import worker as wk
from adsflow.backend.ads.session import render
from adsflow.backend.fake import FakeBackend
from adsflow.core import arrangement as ar
from adsflow.core import orient
from adsflow.core import sheetreview as sr
from adsflow.core import simsheet as ss
from adsflow.core.circuit import SimulationUnavailable

LYING = {"1": (0.0, 0.0), "2": (1.0, 0.0)}
SDD2P = {"1": (0.0, 0.0), "2": (0.0, -0.25), "3": (1.0, 0.0), "4": (1.0, -0.25)}


def _sheet():
    sh = ss.build(ss.SheetDesign(), 1200e-6)
    placed, _ = render(sh.circuit)
    return sh, placed


def _geom_of(sh, placed, pos, angles, frames):
    """What read_sheet would return for a sheet drawn at these origins and angles."""
    geom = {}
    for e in placed:
        g = SDD2P if e.get("kind") == "Switch" else (LYING if len(e.get("pins") or {}) == 2 else None)
        if g:
            geom[e["model"]] = g
    # the parts the planner did not anchor by their pins are turned by the per-part rule,
    # as the worker turns them: a synthetic drawing that left them lying down was judged
    # wrong in 42 places where the real one was judged right
    layout = ar.plan(placed, sh.spine, sh.section)
    intent = orient.plan(placed, layout)
    pins, parts = {}, {}
    for e in placed:
        g = geom.get(e["model"])
        if not g or e["name"] not in pos:
            continue
        a = angles.get(e["name"])
        if a is None:
            o = intent.get(e["name"])
            a = wk._angle_for(o.as_json() if o else None, g)
        pts = {k: list(wk._pin_at(geom, e["model"], k, pos[e["name"]], a)) for k in g}
        pins[e["name"]] = pts
        xs, ys = [p[0] for p in pts.values()], [p[1] for p in pts.values()]
        parts[e["name"]] = [min(xs), min(ys), max(xs), max(ys)]
    return {"parts": parts, "pins": pins, "rects": [list(f[1:]) for f in frames],
            "texts": [], "wires": []}


def _arranged(sh, placed):
    names = [e["name"] for e in placed]
    layout = ar.plan(placed, sh.spine, sh.section)
    geom = {e["model"]: (SDD2P if e.get("kind") == "Switch" else LYING)
            for e in placed if e.get("kind") == "Switch" or len(e.get("pins") or {}) == 2}
    return wk._arrange(names, sh.section, ss.SECTION_ORDER, ss.SECTION_ROW2, placed, geom,
                       layout, sh.group)


def test_the_arranged_sheet_is_judged_readable():
    sh, placed = _sheet()
    pos, frames, angles = _arranged(sh, placed)
    aligned = {"repeat_groups": 1, "repeat_parts_aligned": 27, "repeat_parts_unaligned": []}
    rep = sr.assess(_geom_of(sh, placed, pos, angles, frames), placed, sh.section, sh.group, sh.spine, aligned)
    assert rep["verdict"] == "readable", rep
    assert rep["parts_off_their_rail"] == [] and rep["sections_still_a_lattice"] == []
    assert rep["parts_drawn_the_wrong_way"] == []


def test_the_old_lattice_is_judged_not_readable_and_the_verdict_says_why():
    """The verdict must name what is wrong, because 'not readable' alone is an argument
    and a list of faults is a work list."""
    sh, placed = _sheet()
    names = [e["name"] for e in placed]
    pos, frames = wk._section_plan(names, sh.section, ss.SECTION_ORDER, row2=ss.SECTION_ROW2)
    pos, aligned = wk._relax(pos, placed, sh.section, sh.role, sh.repeat)
    rep = sr.assess(_geom_of(sh, placed, pos, {}, frames), placed, sh.section, sh.group, sh.spine, aligned)
    assert rep["verdict"].startswith("not readable: ")
    assert "parts_off_their_rail" in rep["verdict"]
    assert "sections_still_a_lattice" in rep["verdict"]
    # not the orientation: this lattice is drawn with the rotation rule applied, so its
    # parts stand the right way up and only their arrangement is wrong. The rule has its
    # own tests against a sheet with every part at angle 0.
    assert "parts_drawn_the_wrong_way" not in rep["verdict"]


def test_unaligned_repeats_make_the_sheet_not_readable():
    """Two phase legs drawn differently is the one thing a reader notices first, and
    readability() does not see it: it comes from the alignment report, so the verdict
    has to fold it in."""
    sh, placed = _sheet()
    pos, frames, angles = _arranged(sh, placed)
    geom = _geom_of(sh, placed, pos, angles, frames)
    bad = {"repeat_groups": 1, "repeat_parts_aligned": 21, "repeat_parts_unaligned": ["RGH2A"] * 6}
    rep = sr.assess(geom, placed, sh.section, sh.group, sh.spine, bad)
    assert not rep["readable"] and "repeat_parts_unaligned: 6" in rep["verdict"]


def test_the_loop_refuses_without_a_backend_that_draws(tmp_path):
    (tmp_path / "adsflow.json").write_text(json.dumps({"backend": "fake"}), encoding="utf-8")
    with pytest.raises(SimulationUnavailable):
        sr.review(FakeBackend(tmp_path), ss.SheetDesign(), tmp_path / "review")
