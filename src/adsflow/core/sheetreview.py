"""Draw a sheet, read it back, check it, render it, and write the review.

This is the render-and-critique loop (PLAN 1.6). It found both layout faults the
geometric checks had passed -- a sheet that was `readable: True` and read as a parts bin,
and a second row that was never drawn -- and it was run by hand each time, from a scratch
script, with the checks assembled afresh. A loop that has to be remembered is not run
after every change, which is the only time it is worth running.

:func:`review` is the loop: draw the sheet without simulating it, read the geometry back
out of ADS, run every check against that geometry, draw the picture, and write both as
``<bench>.png`` and ``<bench>_review.json`` beside each other. :func:`assess` is the
checking half on its own, pure, so the verdict can be tested without a licence and so a
sheet drawn by anything else can be judged the same way.

Every check reads the drawing, never the request that produced it: frames and labels from
the shapes, orientation and arrangement from the pin coordinates, alignment of repeated
sections from the positions. The picture is not a check -- it is what the checks cannot
reach, and the reason this exists.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import arrangement, orient, pinout, sheetview
from . import simsheet as ss
from .circuit import SimulationUnavailable


def assess(geom: dict, placed: list[dict], sections: dict, groups: dict,
           spine: dict | None = None, aligned: dict | None = None,
           pinouts: dict | None = None) -> dict:
    """Every check the project has for a drawn sheet, against ``geom`` as read back.

    ``placed`` is the circuit as rendered for the backend (names, kinds, pins), from which
    the arrangement and the orientation intent are derived exactly as the backend derived
    them; the checks then compare the drawing with that, not the drawing with itself.
    ``pinouts`` ({ref: pinout.Pinout}) are the declarations the ICs' symbols were drawn
    from; each symbol is read back off the sheet and judged against its declaration.
    """
    layout = arrangement.plan(placed, spine or {}, sections)
    intent = orient.plan(placed, layout)
    rep = ss.readability(geom, sections, intent, layout, groups)
    rep["repeat_alignment"] = aligned or {}
    rep["wire_segments"] = len(geom.get("wires") or [])
    rep["labels_on_top_of_each_other"] = rep.get("labels_on_top_of_each_other") or []
    rep["symbol_faults"] = [{"ref": ref} | f for ref, po in sorted((pinouts or {}).items())
                            for f in pinout.symbol_faults((geom.get("pins") or {}).get(ref) or {}, po)]
    problems = []
    for key in ("parts_outside_any_frame", "frames_that_overlap", "labels_on_top_of_each_other",
                "parts_drawn_the_wrong_way", "parts_off_their_rail", "sections_still_a_lattice",
                "symbol_faults"):
        if rep.get(key):
            problems.append(f"{key}: {len(rep[key])}")
    una = (aligned or {}).get("repeat_parts_unaligned") or []
    if una:
        problems.append(f"repeat_parts_unaligned: {len(una)}")
    rep["readable"] = bool(rep.get("readable")) and not una
    rep["verdict"] = "readable" if rep["readable"] else "not readable: " + "; ".join(problems)
    return rep


def review(backend, d: ss.SheetDesign, out_dir: str | Path, bench: str = "simsheet",
           title: str = "", tstop_s: float = 1200e-6) -> dict:
    """The loop, end to end, for the two-phase simulation sheet built from ``d``.

    Writes ``<out_dir>/<bench>.png`` and ``<out_dir>/<bench>_review.json`` and returns the
    review. Needs a backend that draws and reads sheets back; the fake one refuses, as it
    refuses to simulate, rather than inventing a drawing to judge.
    """
    if not hasattr(backend, "draw") or not hasattr(backend, "read_sheet"):
        raise SimulationUnavailable("reviewing a sheet needs a backend that draws one: Keysight ADS")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    sh = ss.build(d, tstop_s)
    drawn = backend.draw(sh.circuit, bench=bench, sections=sh.section,
                         section_order=ss.SECTION_ORDER, section_row2=ss.SECTION_ROW2,
                         roles=sh.role, repeats=sh.repeat, groups=sh.group, spine=sh.spine,
                         subs=list(sh.sub.values()), hidden=sh.hidden)
    geom = backend.read_sheet(bench)
    rep = assess(geom, drawn["placed"], drawn.get("sections") or sh.section,
                 drawn.get("groups") or sh.group, sh.spine, drawn.get("aligned"))
    rep["drawn"] = {k: v for k, v in drawn.items()
                    if k not in ("placed", "aligned", "subcells", "sections", "groups")}
    rep["picture"] = str(sheetview.render(geom, out / f"{bench}.png",
                                          title or f"{bench}: {rep['verdict']}"))
    # the cells drawn apart are sheets too, and each is judged as the sheet above is;
    # a cell nobody can read is the same complaint moved one level down
    rep["subsheets"] = {}
    for sc in drawn.get("subcells") or []:
        g = backend.read_sheet(bench, sub=sc["sub"])
        r = assess(g, sc["placed"], sc["sections"], sc["groups"])
        r["picture"] = str(sheetview.render(g, out / f"{bench}_{sc['sub']}.png",
                                            f"{sc['sub']}: {r['verdict']}"))
        rep["subsheets"][sc["sub"]] = r
        if not r["readable"]:
            rep["readable"] = False
            rep["verdict"] = f"{rep['verdict']}; {sc['sub']}: {r['verdict']}"
    rep["review"] = str(out / f"{bench}_review.json")
    Path(rep["review"]).write_text(json.dumps(rep, indent=1, default=str), encoding="utf-8")
    return rep
