"""The sectioned simulation sheet and its electronic load."""
import pytest

from adsflow.core import circuit as ck
from adsflow.core import simsheet as ss
from adsflow.core.loadprofile import LoadProfile


def test_every_part_belongs_to_exactly_one_labelled_section():
    """A frame per section is only meaningful if nothing falls outside one.

    Membership is recorded as each part is added rather than matched from its name
    afterwards, because the names genuinely collide: the gate driver's RGH1 and the
    dead-time AND gate's RGH1 are different parts, and a prefix rule reads them as one.
    """
    sh = ss.build(ss.SheetDesign(), 1200e-6)
    assert sh.unassigned() == []
    assert set(sh.section.values()) <= set(ss.SECTION_ORDER)
    for title in ss.SECTION_ORDER:
        assert sh.members(title), f"{title} has no parts"
    sh.circuit.check()           # and no name is used twice


def test_both_phases_are_built_by_the_same_function():
    """"Phase 1 and Phase 2 use the same model" has to be structural, not a promise."""
    sh = ss.build(ss.SheetDesign(), 1200e-6)
    one, two = sh.members("Phase 1"), sh.members("Phase 2")
    assert len(one) == len(two)
    kind = {e.name: type(e).__name__ for e in sh.circuit.elements}
    assert sorted(kind[n] for n in one) == sorted(kind[n] for n in two)
    # the POWER switches carry a gate threshold, or a real gate drive shoots through them.
    # The one-shot's ramp-discharge switches are driven by clean logic and need none.
    power = [e for e in sh.circuit.elements
             if isinstance(e, ck.Switch) and e.name.startswith(("SHS", "SLS"))]
    assert len(power) == 4 and all(e.v_th > 0 for e in power)


def test_one_phase_only_leaves_no_empty_second_frame():
    sh = ss.build(ss.SheetDesign(phases=1), 1200e-6)
    assert sh.members("Phase 2") == [] and sh.unassigned() == []


def test_the_load_is_a_current_source_with_a_slew_rate():
    """A resistor cannot be a load step: its current follows the droop it should expose."""
    lp = LoadProfile(i_low=2.0, i_high=38.0, slew_a_per_s=2e6,
                     connect_s=200e-6, start_s=400e-6, duration_s=200e-6,
                     period_s=500e-6, repeats=2)
    pts = lp.points()
    assert lp.rise_s == pytest.approx(18e-6)            # 36 A at 2 A/us
    assert pts[0] == (0.0, 0.0)                          # nothing drawn before connection
    assert pts[1] == (200e-6, 0.0)
    at = lambda t: next(i for s, i in reversed(pts) if s <= t)
    assert at(300e-6) == pytest.approx(2.0)              # settled low, output already up
    assert at(399e-6) == pytest.approx(2.0)
    assert at(418e-6) == pytest.approx(38.0)             # full step one rise time later
    assert at(918e-6) == pytest.approx(38.0)             # and again one period later
    # the ramp really is slewed, not a jump
    a = next(t for t, i in pts if i == 38.0)
    b = max(t for t, i in pts if t < a and i == 2.0)      # the point the ramp leaves from
    assert (38.0 - 2.0) / (a - b) == pytest.approx(2e6, rel=1e-6)
    assert any("2 A/us" in line for line in lp.settings_text())


def test_the_display_covers_every_signal_the_requirement_names():
    want = {"VIN", "input current", "SW1", "SW2", "IL1", "IL2",
            "PWM1", "PWM2", "VOUT", "load current", "5 V", "3.3 V"}
    assert {label for label, _, _ in ss.DISPLAY_SIGNALS} == want
    # currents are read across copper the board already has, not across added probes
    sh = ss.build(ss.SheetDesign(), 1200e-6)
    names = {e.name for e in sh.circuit.elements}
    for label, kind, how in ss.DISPLAY_SIGNALS:
        if kind == "shunt":
            assert how[2] in ("r_src", "l_dcr_ohm", "r_out_path_ohm")
    assert {"RSRC", "RDCR1", "RDCR2", "ROUTP"} <= names


def test_the_sheet_says_it_is_not_the_vendor_model():
    assert "not MP2888A" in ss.LABEL
    assert ss.LABEL in ss.build(ss.SheetDesign(), 1e-3).circuit.title
