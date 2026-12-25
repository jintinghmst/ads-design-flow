"""The ADS-side constant-on-time modulator.

These pin the two things that were measured rather than assumed, because both were not
what the part's name suggests and both decide how the loop has to be built.
"""
import math

import pytest

from adsflow.core import adscot as ac
from adsflow.core import circuit as ck


def test_the_comparator_is_used_as_a_window_not_a_schmitt_trigger():
    """ads_behavioral:Comparator has no hysteresis, so nothing here may assume it latches.

    Measured on ADS 2026 with Vlow 0.2 and Vhigh 0.8: the output rose at 0.2002 going up,
    fell at 0.8002 going up, rose again at 0.7992 coming down and fell at 0.1992 going
    down. That is a window, and a control loop that expected a Schmitt trigger would have
    been built on a latch that does not exist.
    """
    hi, = [e for e in ac.threshold("T", "a", "b", 0.5) if isinstance(e, ck.Comparator)]
    assert (hi.lo, hi.hi) == (0.5, ac.BIG)          # one-sided: no upper edge in range
    lo, = [e for e in ac.below("U", "a", "b", 0.5) if isinstance(e, ck.Comparator)]
    assert (lo.lo, lo.hi) == (-ac.BIG, 0.5)
    # and where hysteresis IS wanted it is made, not assumed
    s = {e.name: e for e in ac.schmitt("S", "a", "b", 0.3)}
    assert isinstance(s["RSF"], ck.R) and {s["RSF"].n1, s["RSF"].n2} == {"b", "sS"}


def test_the_on_time_follows_the_input_voltage_through_the_exponential():
    """The ramp is not a straight line, and treating it as one is a 10% error.

    Constant-on-time wants Ton = Vout / (Vin * Fs). The ramp charges from the input rail
    through an RC, so it reaches the threshold at -RC*ln(1 - Vth/Vin), not at the linear
    RC*Vth/Vin. At the first RC tried the two differed by 10% and the simulated on-time
    followed the exponential, not the line.
    """
    p = ac.CotParams(fsw=400e3, vout=1.0, vin_nom=12.0)
    for vin in (9.6, 12.0, 14.4):
        linear = p.rc * p.v_th / vin
        exact = -p.rc * math.log(1 - p.v_th / vin)
        assert exact > linear                              # the line always runs early
        # what the modulator produces is within 1.5% of what the control law asks for
        assert p.on_time_modelled(vin) == pytest.approx(p.on_time(vin), rel=0.015)
    # and the on-time falls as the input rises -- the feed-forward that steadies Fsw
    assert p.on_time_modelled(9.6) > p.on_time_modelled(14.4)


def test_the_one_shot_holds_itself_up_and_the_ramp_is_emptied_between_pulses():
    """Without both, it chattered: 568 transitions in 5 us instead of two per pulse."""
    p = ac.CotParams(fsw=400e3, vout=1.0, vin_nom=12.0)
    els = {e.name: e for e in ac.one_shot("1", "vin", "fire", "pwm", p)}
    # pwm feeds its own OR: that feedback is the only memory in the circuit
    assert {els["RM1B"].n1, els["RM1B"].n2} == {"pwm", "sM1"}
    # and the ramp is shorted to ground whenever pwm is low, so each pulse starts at zero
    sd = els["SD1"]
    assert isinstance(sd, ck.Switch) and (sd.n1, sd.n2, sd.ctrl) == ("ramp1", "0", "n1")


def test_a_switch_with_no_gate_threshold_shoots_through_on_a_real_gate_drive():
    """The gate threshold is not cosmetic once the gate is driven by a resistance.

    A linear gate ramp reaches exactly zero, so conduction windows separated by dead time
    never overlap however the switch model behaves below threshold. A real driver is a
    resistance into the gate capacitance, so the edge is exponential and has a tail -- and
    a switch that conducts in proportion to its gate all the way down to zero volts is
    still only 69 milliohms at 3.7% of drive. Measured across the rail with the other side
    already on, that was 326 A of shoot-through and 19 W a phase; with a threshold at half
    the swing it is zero, and the conduction gap comes out at the dead time asked for.
    """
    s = ck.Switch("S", "a", "b", "g", 2.57e-3, v_full=1.0, v_th=0.5)
    conduct = lambda v: max(min((v - s.v_th) / (s.v_full - s.v_th), 1.0), 0.0)
    assert conduct(0.037) == 0.0           # the tail of a released gate carries nothing
    assert conduct(0.5) == 0.0
    assert conduct(0.75) == pytest.approx(0.5)
    assert conduct(1.0) == 1.0
    # and the default stays the straight ramp the validated switch model was measured with
    d = ck.Switch("D", "a", "b", "g", 2.57e-3)
    assert d.v_th == 0.0


def test_dead_time_never_lets_both_gates_be_high():
    """Each gate is its own demand ANDed with a delayed copy, so it rises late and falls at once."""
    els = {e.name: e for e in ac.dead_time("1", "pwm", "gh", "gl", 15e-9)}
    assert isinstance(els["DH1"], ck.Delay) and els["DH1"].delay == 15e-9
    assert isinstance(els["DL1"], ck.Delay) and els["DL1"].n_in == "nd1"
    # the AND thresholds are what make it an AND rather than an OR
    assert els["GH1"].lo == 0.75 and els["GL1"].lo == 0.75
