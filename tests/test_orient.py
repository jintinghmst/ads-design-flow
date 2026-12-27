"""Which way round each part is drawn, and the check that says when it is drawn wrong.

The sheets this project generates placed every part at angle 0 and passed every geometric
check while doing it. These tests cover the rule that changes that and, more importantly,
the check that can fail: a rule nothing verifies is a preference.
"""
import pytest

from adsflow.backend.ads import session as sess
from adsflow.backend.ads import worker as wk
from adsflow.core import orient as ori
from adsflow.core import simsheet as ss

# What a symbol's pins look like relative to its own origin. Measured on ADS 2026, R, L,
# C, Diode and V_DC are all drawn lying down, pin 1 left and pin 2 right -- so STANDING_UP
# is not any ADS symbol checked so far. It is here because the conversion from intent to
# angle must not assume otherwise: nothing promises that the next symbol, library or
# release is drawn the same way, and a table of orientations would be one more unsourced
# constant that is wrong silently.
LYING_DOWN = {"1": (-0.5, 0.0), "2": (0.5, 0.0)}
STANDING_UP = {"1": (0.0, 0.5), "2": (0.0, -0.5)}


def test_a_part_with_one_end_on_ground_stands_up_with_the_ground_at_the_bottom():
    """The single rule every reference schematic obeys and the generated sheets did not."""
    o = ori.orient({"1": "vout", "2": "0"})
    assert o.axis == ori.VERTICAL and o.bottom_pin == "2"
    # and the other way round, so the rule is about the ground end and not about pin 2
    o = ori.orient({"1": "0", "2": "vout"})
    assert o.axis == ori.VERTICAL and o.bottom_pin == "1"


def test_a_part_between_two_live_nodes_lies_along_the_path_it_serves():
    o = ori.orient({"1": "vin", "2": "vic"})
    assert o.axis == ori.HORIZONTAL and o.bottom_pin is None


@pytest.mark.parametrize("net", ["0", "GND", "gnd", "gnd!", " GnD "])
def test_every_spelling_of_ground_counts_as_ground(net):
    """The worker and the core each carry a list of ground names. If they disagree the
    part is left lying down beside a ground symbol, which is wrong and silent."""
    assert ori.is_ground(net)
    assert ori.orient({"1": "vout", "2": net}).axis == ori.VERTICAL


def test_nothing_is_said_about_parts_that_are_not_two_terminal():
    """A 26-pin controller's pins are where the vendor grouped them, and turning it on its
    side helps nobody. No opinion has to be absent, not a default of zero, or a caller
    cannot tell 'leave it alone' from 'it happens to be zero'."""
    assert ori.orient({"1": "a", "2": "b", "3": "c"}) is None
    assert ori.orient({"1": "a"}) is None
    assert ori.orient({"1": "0", "2": "0"}) is None            # a short, not a direction


def test_the_same_intent_gives_a_different_angle_to_a_different_symbol():
    """Why the core never decides an angle.

    "Upright, ground at the bottom" is 270 degrees for a symbol drawn lying down and 0 for
    one already drawn standing up. The obvious shortcut -- pick 270 once, because every
    ADS symbol measured so far happens to be horizontal -- lays the second one on its side
    and nothing on the sheet says so.
    """
    want = ori.orient({"1": "vout", "2": "0"}).as_json()
    assert wk._angle_for(want, LYING_DOWN) == 270.0
    assert wk._angle_for(want, STANDING_UP) == 0.0
    # the shortcut, written out so the difference is not theoretical
    assert wk._angle_for(want, STANDING_UP) != wk._angle_for(want, LYING_DOWN)


def test_a_source_whose_ground_is_on_top_is_turned_over_rather_than_left():
    """A symbol drawn standing up but the wrong way up is still wrong."""
    upside_down = {"1": (0.0, -0.5), "2": (0.0, 0.5)}
    want = ori.orient({"1": "vout", "2": "0"}).as_json()
    assert wk._angle_for(want, upside_down) == 180.0


def test_no_opinion_and_no_measurement_leave_the_part_where_it_was():
    """A part turned on a guess is wrong; a part left at zero is merely conventional."""
    assert wk._angle_for(None, LYING_DOWN) == 0.0
    assert wk._angle_for({"axis": "vertical", "bottom_pin": "2"}, {}) == 0.0
    assert wk._angle_for({"axis": "vertical", "bottom_pin": "2"},
                         {"1": (0, 0), "2": (1, 0), "3": (2, 0)}) == 0.0


def test_the_check_notices_a_sheet_drawn_the_way_the_sheets_used_to_be_drawn():
    """The point of the whole exercise: break the drawing and confirm the check says so.

    Every part at angle 0 is exactly what the sheets did before this, and it passed
    `readable: True`. If this check cannot fail on that sheet it is decoration.
    """
    intent = {"COUT": ori.orient({"1": "vout", "2": "0"})}
    all_lying_down = {"COUT": {"1": [-0.5, 0.0], "2": [0.5, 0.0]}}
    bad = ori.violations(intent, all_lying_down)
    assert [b["fault"] for b in bad] == ["axis"]
    assert bad[0]["wanted"] == "vertical" and bad[0]["drawn"] == "horizontal"

    # upright, but ground at the top: the subtler fault, and it is caught separately
    upside_down = {"COUT": {"1": [0.0, -0.5], "2": [0.0, 0.5]}}
    bad = ori.violations(intent, upside_down)
    assert [b["fault"] for b in bad] == ["bottom_pin"]

    # and drawn as asked, it reports nothing
    assert ori.violations(intent, {"COUT": {"1": [0.0, 0.5], "2": [0.0, -0.5]}}) == []


def test_the_check_is_silent_about_parts_the_sheet_does_not_carry():
    """A bench need not contain every part, and a check noisy enough to be ignored is the
    same as no check."""
    intent = {"COUT": ori.orient({"1": "vout", "2": "0"})}
    assert ori.violations(intent, {}) == []


def test_the_rule_changes_a_substantial_part_of_the_real_simulation_sheet():
    """A rule that fires on nothing real is not worth the machinery.

    This runs the actual two-phase sheet through the actual renderer, so it fails if the
    circuit stops reaching ground through two-terminal parts or the renderer stops
    carrying the intent.
    """
    sh = ss.build(ss.SheetDesign(), 1200e-6)
    placed, _ = sess.render(sh.circuit)
    assert all("orient" in e for e in placed)

    intent = ori.plan(placed)
    upright = [n for n, o in intent.items() if o.axis == ori.VERTICAL]
    assert len(upright) >= 10, f"only {len(upright)} parts stand up: {sorted(upright)}"
    # the parts a reader most expects to see standing on a ground symbol
    assert {"CSW1", "CSW2", "CVIC", "RIN", "ROUT"} <= set(upright)
    # and the series power path is not stood on end
    assert intent["LHOT"].axis == ori.HORIZONTAL
    assert intent["RDCR1"].axis == ori.HORIZONTAL


def test_a_chain_to_ground_stands_upright_though_only_its_last_part_touches_ground():
    """The rule from commit b51c3e3 looked at one part at a time, so a bank's C-ESL-ESR
    chain was 'two live nodes, lie flat' for all but the ESR. The reference draws the
    chain as a stack, the planner draws it as a stack, and the first arranged sheet was
    reported wrong in six places for being right. The layout now informs the intent."""
    from adsflow.core import arrangement as ar
    sh = ss.build(ss.SheetDesign(), 1200e-6)
    placed, _ = sess.render(sh.circuit)
    alone = ori.plan(placed)
    assert alone["CIN"].axis == ori.HORIZONTAL           # the per-part rule, on its own
    layout = ar.plan(placed, sh.spine, sh.section)
    informed = ori.plan(placed, layout)
    for n in ("CIN", "LIN", "RIN", "COUT", "LOUT", "ROUT", "ILOAD", "RGNDP", "LGNDP"):
        assert informed[n].axis == ori.VERTICAL and informed[n].bottom_pin == "2", n
    assert informed["LHOT"].axis == ori.HORIZONTAL       # a spine part lies along the rail
    assert informed["DHS1"].axis == ori.HORIZONTAL       # in parallel with the high side
    assert "SLS1" not in informed                        # a switch is still nobody's to turn


def test_both_phases_are_oriented_identically():
    """Repeated sections drawn identically is the one thing a reader could tell at a
    glance, and the last placement change traded it away for shorter wire. Orientation
    must not do the same."""
    sh = ss.build(ss.SheetDesign(), 1200e-6)
    placed, _ = sess.render(sh.circuit)
    intent = ori.plan(placed)
    one = {n[:-1]: o.axis for n, o in intent.items() if n.endswith("1") and n[:-1]}
    two = {n[:-1]: o.axis for n, o in intent.items() if n.endswith("2") and n[:-1]}
    shared = set(one) & set(two)
    assert shared, "the two phases share no part names"
    assert [one[k] for k in sorted(shared)] == [two[k] for k in sorted(shared)]
