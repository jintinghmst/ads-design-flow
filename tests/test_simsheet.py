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
    # SECTION_ORDER is now only the power path; the rest are drawn on a second row below
    assert set(sh.section.values()) <= set(ss.ALL_SECTIONS)
    for title in ss.ALL_SECTIONS:
        assert sh.members(title), f"{title} has no parts"
    # the power path reads left to right, and control is NOT part of it -- it is feedback
    assert ss.SECTION_ORDER == ["Input", "Phase 1", "Phase 2", "Output and Load"]
    assert "Control" in ss.SECTION_ROW2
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


def test_a_result_that_fails_a_gate_is_not_a_measurement():
    """Steady state, time step and a sane switch node come BEFORE any number is reported.

    This project has already published a 63 V pin stress and an 89 V one that were both
    artefacts of an unresolved ring, and a 45 A ripple that was really drift. Each of them
    was a perfectly confident number. The gates exist so a result carries its own verdict
    on whether it means anything, rather than a reader having to know the history.
    """
    from adsflow.core import simcases as sc
    good = sc.Result(case="x", drift=0.004, step_change=0.003, sw_min=-1.5, sw_max=13.0)
    good.settled, good.sw_sane = True, True
    assert good.trustworthy
    for bad in (sc.Result(case="x", failures=["not in steady state"]),
                sc.Result(case="x", error="SimulationUnavailable")):
        assert not bad.trustworthy


def test_the_five_tests_the_requirement_names_are_all_present():
    from adsflow.core import simcases as sc
    names = " | ".join(c.name for c in sc.standard_cases())
    for want in ("9.6", "12 V", "14.4", "Start-up", "2-38 A", "Repeated", "short"):
        assert want in names, want
    # the repeated step really is near the crossover, not just called that
    fast = next(c for c in sc.standard_cases(crossover_hz=57e3) if "Repeated" in c.name)
    assert fast.load.period_s == pytest.approx(1 / 57e3)
    # and the load step is the one the requirement specifies
    step = next(c for c in sc.standard_cases() if "2-38" in c.name)
    assert (step.load.i_low, step.load.i_high) == (2.0, 38.0)
    assert step.load.slew_a_per_s == 2e6


def test_readability_is_checked_geometrically_not_asserted():
    """"Parts isolated, text stacked" is a geometric claim, so it is checked as one."""
    ok = ss.readability({"parts": {"A": [0, 0, 1, 1], "B": [10, 0, 11, 1]},
                         "rects": [[-1, -2, 3, 2], [9, -2, 13, 2]],
                         "texts": [{"text": "Input", "bbox": [-1, 2, 2, 3]},
                                   {"text": "Phase 1", "bbox": [9, 2, 12, 3]}]}, {})
    assert ok["readable"]
    bad = ss.readability({"parts": {"A": [20, 0, 21, 1]},
                          "rects": [[-1, -2, 3, 2], [2, -2, 6, 2]],
                          "texts": [{"text": "x", "bbox": [0, 0, 2, 1]},
                                    {"text": "y", "bbox": [1, 0, 3, 1]}]}, {})
    assert not bad["readable"]
    assert bad["parts_outside_any_frame"] == ["A"]      # a part adrift between frames
    assert bad["frames_that_overlap"]                    # frames running into each other
    assert bad["labels_on_top_of_each_other"]            # the stacked-text complaint
