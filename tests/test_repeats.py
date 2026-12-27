"""Repeated sections drawn identically, and the roles that make that possible.

Two phase legs that are the same circuit have to be drawn the same way; it is the one
thing a reader can tell at a glance. The placement pass that shortened the wiring broke
it, and the repair -- match the repeats by stripping a trailing digit off each name -- was
only half a repair, because the gate parts carry the phase index in the MIDDLE. These
tests pin down that the index is now carried by the builder rather than recovered, and
that the old rule really did fail, so the fix is not machinery for a problem nobody had.
"""
import re

import pytest

from adsflow.backend.ads import worker as wk
from adsflow.core import simsheet as ss

TRAILING_DIGIT = lambda n: re.sub(r"\d+$", "", n)      # the rule this replaces


def _sheet():
    return ss.build(ss.SheetDesign(), 1200e-6)


def test_every_phase_part_carries_the_role_it_plays():
    sh = _sheet()
    one = [n for n, s in sh.section.items() if s == "Phase 1"]
    two = [n for n, s in sh.section.items() if s == "Phase 2"]
    assert one and len(one) == len(two)
    assert all(n in sh.role for n in one + two), "a phase part with no role"
    # the two legs are the same circuit, so they play exactly the same set of roles
    assert sorted(sh.role[n] for n in one) == sorted(sh.role[n] for n in two)
    assert sh.repeat == {"Phase 1": "phase", "Phase 2": "phase"}


def test_the_trailing_digit_rule_really_did_mismatch_these_parts():
    """The fix is only worth having if the bug was real. It was: the dead-time gates are
    RGH1A and RGH2A, and stripping a trailing digit leaves them as different parts."""
    sh = _sheet()
    one = [n for n, s in sh.section.items() if s == "Phase 1"]
    two = [n for n, s in sh.section.items() if s == "Phase 2"]
    old_one, old_two = {TRAILING_DIGIT(n) for n in one}, {TRAILING_DIGIT(n) for n in two}
    missed = sorted(n for n in one if TRAILING_DIGIT(n) not in old_two)
    assert missed, "the old rule would have matched everything; this test is pointless"
    assert all(n.startswith(("RGH", "RGL")) for n in missed), missed
    # and the roles get every one of them
    assert {sh.role[n] for n in missed} <= {sh.role[n] for n in two}
    assert len(old_one & old_two) < len(one)


def _mini():
    """Two sections that are the same three-part circuit, with the index in the middle."""
    sections, roles, placed = {}, {}, []
    for k in (1, 2):
        for part, role in (("RGH%dA" % k, "RGHA"), ("RGH%dB" % k, "RGHB"), ("L%d" % k, "L")):
            sections[part] = f"Phase {k}"
            roles[part] = role
            placed.append({"name": part, "pins": {"1": f"a{k}", "2": f"b{k}"}})
    repeats = {"Phase 1": "phase", "Phase 2": "phase"}
    # phase 2 starts in a different slot order from phase 1, which is the fault to repair
    pos = {"RGH1A": (0.0, 0.0), "RGH1B": (4.0, 0.0), "L1": (8.0, 0.0),
           "L2": (0.0, -10.0), "RGH2A": (4.0, -10.0), "RGH2B": (8.0, -10.0)}
    return pos, placed, sections, roles, repeats


def _roles_left_to_right(pos, sections, roles, section):
    members = [n for n, s in sections.items() if s == section]
    return [roles[n] for n in sorted(members, key=lambda n: (-pos[n][1], pos[n][0]))]


def test_roles_make_the_two_legs_land_in_the_same_order():
    pos, placed, sections, roles, repeats = _mini()
    out, report = wk._relax(pos, placed, sections, roles, repeats)
    assert (_roles_left_to_right(out, sections, roles, "Phase 1")
            == _roles_left_to_right(out, sections, roles, "Phase 2"))
    assert report["repeat_groups"] == 1
    assert report["repeat_parts_aligned"] == 3
    assert report["repeat_parts_unaligned"] == []


def test_without_roles_the_old_rule_leaves_them_in_different_orders():
    """The same sheet through the fallback, so the difference is demonstrated and not
    asserted. RGH1A and RGH2A are different keys to it, so it cannot pair them."""
    pos, placed, sections, roles, repeats = _mini()
    out, _ = wk._relax(pos, placed, sections, None, repeats)
    assert (_roles_left_to_right(out, sections, roles, "Phase 1")
            != _roles_left_to_right(out, sections, roles, "Phase 2"))


def test_a_part_the_builder_forgot_is_reported_rather_than_filed_somewhere_plausible():
    """A missing role must not fall back to the rule it exists to replace: that would put
    the part somewhere that looks right and say nothing.

    The count is of parts that LANDED in their counterpart's place, not of keys that were
    recognised, so one missing role is allowed to show up as more than one misplaced part
    -- which is what it does: an unkeyed part sorts to the end and shifts the slots after
    it. The first report written here counted keys, said 21 of 27 about a sheet that was
    4 of 27, and had to be replaced.
    """
    pos, placed, sections, roles, repeats = _mini()
    roles.pop("RGH2B")
    _, report = wk._relax(pos, placed, sections, roles, repeats)
    assert "RGH2B" in report["repeat_parts_unaligned"]
    assert report["repeat_parts_aligned"] < 3


def test_the_real_sheet_aligns_every_phase_part():
    """End to end on the actual two-phase sheet, through the actual planner."""
    sh = _sheet()
    from adsflow.backend.ads.session import render
    placed, _ = render(sh.circuit)
    names = [e["name"] for e in placed]
    pos, _frames = wk._section_plan(names, sh.section, ss.SECTION_ORDER,
                                    row2=ss.SECTION_ROW2)
    out, report = wk._relax(pos, placed, sh.section, sh.role, sh.repeat)
    assert report["repeat_parts_unaligned"] == []
    assert report["repeat_parts_aligned"] == len(
        [n for n, s in sh.section.items() if s == "Phase 2"])
    assert (_roles_left_to_right(out, sh.section, sh.role, "Phase 1")
            == _roles_left_to_right(out, sh.section, sh.role, "Phase 2"))


def test_the_sheet_is_drawn_with_both_rows_and_its_roles():
    """f4bdb54 recorded a feature half-built because the call site never passed it. The
    second row and the roles both reached the backend only after this was checked, so the
    check stays: it is the call site, not the parameter, that makes a feature real."""
    import inspect

    from adsflow.core import simcases
    src = inspect.getsource(simcases.run_case)
    assert "section_row2=ss.SECTION_ROW2" in src
    assert "roles=sh.role" in src and "repeats=sh.repeat" in src
