"""Multiphase: interleaving, current sharing, and losses divided by leg.

The closed-loop model carried one inductor until the two-phase design needed it, so these
pin the behaviour that was added: one phase must behave exactly as it did, and two phases
must interleave and share rather than simply doubling one leg.
"""
import math

import pytest

from adsflow.core import buck as bk
from adsflow.core import circuit as ck
from adsflow.core import converter as cv
from adsflow.core import losses
from adsflow.core.report import Param

FSW = 500e3
VIN, VOUT, IOUT = 12.0, 1.0, 40.0


def build(phases, iout=IOUT, t_end=700e-6):
    plant = cv.Plant(
        l_h=300e-9, dcr_ohm=1.75e-3,
        cin=[cv.Bank(220e-6, 5e-3, 1, esl_h=1.5e-9)],
        cout=[cv.Bank(1.5e-3, 1.2e-3, 1, esl_h=1.0e-9)],
        rds_hs=3.5e-3, rds_ls=1.2e-3, r_top=10e3, r_bot=10e3,
        src_r_ohm=0.02, src_l_h=500e-9)
    common = cv.Common(vref=VOUT / 2, t_ss=200e-6, pulse_skip=False)
    r_i = 1.0 / 32.0
    ctrl = cv.PeakCurrentMode(common, fsw=FSW,
                              comp=cv.type2(4.0e3, 2 * math.pi * 2e3, 2 * math.pi * 60e3),
                              r_i=r_i, slope_v_per_s=r_i * VOUT / 300e-9,
                              i_peak_limit=32.0, t_dead=15e-9, phases=phases)
    ctrl.state, ctrl.vref_now, ctrl.pulsed = "run", VOUT / 2, True
    sim = cv.Sim(plant, ctrl, vin=VIN, load=cv.Load.current(iout), fsw_hint=FSW, v0_out=VOUT)
    for k in range(sim.n):
        sim.x[k] = iout / sim.n
    sim.idle = [False] * sim.n
    return sim.run(t_end)


def test_one_phase_keeps_the_single_inductor_shape():
    """phases=1 must still expose exactly one leg, and the per-leg arrays must be the
    same data the scalar ones carry."""
    w = build(1, iout=10.0, t_end=60e-6)
    assert w.phases == 1
    assert w.il_n.shape == (1, len(w.t))
    assert w.il_n[0] == pytest.approx(w.il)
    assert w.vsw_n[0] == pytest.approx(w.vsw)
    assert w.il_total == pytest.approx(w.il)
    st = cv.steady(w, 40e-6)
    assert st["phases"] == 1
    assert st["il_spread"] == 0.0
    assert st["il_total_avg"] == pytest.approx(st["il_phase_avg"][0])


@pytest.mark.slow
def test_two_phases_interleave_and_share():
    w = build(2)
    st = cv.steady(w, 650e-6)
    assert st["phases"] == 2
    # the legs carry a half each, to well inside the 5 % a specification asks for
    assert st["il_spread"] < 0.01
    assert st["il_total_avg"] == pytest.approx(IOUT, rel=0.05)
    assert st["il_phase_avg"][0] == pytest.approx(IOUT / 2, rel=0.05)

    # leg 1 fires half a period after leg 0
    m = w.t >= 650e-6

    def rises(k):
        hi = w.vsw_n[k][m] > VIN / 2
        return w.t[m][1:][hi[1:] & ~hi[:-1]]

    r0, r1 = rises(0), rises(1)
    assert len(r0) > 5 and len(r1) > 5
    period = float((r0[1:] - r0[:-1]).mean())
    lag = [(x - r0[max((r0 <= x).nonzero()[0])]) / period for x in r1 if x > r0[0]]
    assert sum(lag) / len(lag) == pytest.approx(0.5, abs=0.05)

    # interleaving cancels: the output bank sees less ripple than one leg makes
    assert st["il_total_pp"] < st["il_pp"]


def _op(phases):
    return losses.Operating(vin=VIN, vout=VOUT, iout=IOUT, fsw=FSW, l_h=300e-9,
                            ambient_c=25.0, r_dcr=1.75e-3, phases=phases)


def _stage():
    p = lambda x, u: Param(x, u, "test", "")  # noqa: E731
    return losses.PowerStage(rds_hs=p(3.5e-3, "ohm"), rds_ls=p(1.2e-3, "ohm"),
                             rds_tempco=p(4e-3, "/K"), theta_ja=p(20.5, "K/W"),
                             tj_max=p(150.0, "°C"))


def test_conduction_loss_falls_when_the_load_is_shared():
    """Conduction loss goes as I squared, so two legs at 20 A dissipate about half what
    one stage at 40 A does -- in fact a little less than half, because the cooler junction
    also lowers RDS(on). Before phases existed, a two-phase design was costed as the
    single 40 A stage."""
    b1, eta1 = losses.budget(_stage(), _op(1))
    b2, eta2 = losses.budget(_stage(), _op(2))
    cond1 = b1.parts["ic:conduction high side"] + b1.parts["ic:conduction low side"]
    cond2 = b2.parts["ic:conduction high side"] + b2.parts["ic:conduction low side"]
    assert 0.35 < cond2 / cond1 < 0.55
    assert b2.tj_c < b1.tj_c
    assert b2.parts["inductor copper"] == pytest.approx(b1.parts["inductor copper"] / 2, rel=0.15)
    assert eta2 > eta1


def test_junction_temperature_uses_one_package_not_the_pair():
    b2, _ = losses.budget(_stage(), _op(2))
    assert b2.phases == 2
    assert b2.p_ic_each == pytest.approx(b2.p_ic / 2)
    # Tj = Ta + one package's loss x its own theta_JA
    assert b2.tj_c == pytest.approx(25.0 + b2.p_ic_each * 20.5, rel=1e-3)


# ── constant on-time: sharing and DC correction ────────────────────────────

def build_cot(phases, iout=IOUT, ki=0.0, t_end=3e-3):
    """A two-phase COT leg set started already balanced and already in regulation, so
    anything the run shows is the controller's own doing and not a start-up transient.

    The bank values matter. A low-ESR ceramic output array (tens of microhms, which is
    what two dozen MLCCs at a point of load come to) leaves almost no inductor-current
    information in the output ripple, so the comparator rides on the injected ramp --
    and that ramp is formed from the TOTAL current, which says nothing about how the
    legs divide it. That is precisely when sharing has to be closed deliberately, so it
    is the case worth pinning rather than a comfortable high-ESR one.
    """
    plant = cv.Plant(
        l_h=300e-9, dcr_ohm=1.75e-3,
        cin=[cv.Bank(582e-6, 278e-6, 1, esl_h=1.5e-9)],
        cout=[cv.Bank(1.408e-3, 71e-6, 1, esl_h=1.0e-9)],
        rds_hs=3.5e-3, rds_ls=1.2e-3, r_top=0.0, r_bot=1e6,
        src_r_ohm=0.02, src_l_h=500e-9)
    common = cv.Common(vref=VOUT, t_ss=200e-6, pulse_skip=False)
    ctrl = cv.COT(common, fsw=FSW, vout_set=VOUT, t_off_min=55e-9, i_valley_limit=30.0,
                  k_ramp=0.0054, tau_ramp=10 / FSW, t_on_min=35e-9, t_dead=15e-9,
                  phases=phases, ki=ki)
    ctrl.state, ctrl.vref_now, ctrl.pulsed = "run", VOUT / 2, True
    ctrl.phase, ctrl.il_lp = "ls", iout / phases
    sim = cv.Sim(plant, ctrl, vin=VIN, load=cv.Load.current(iout), fsw_hint=FSW, v0_out=VOUT)
    for k in range(sim.n):
        sim.x[k] = iout / sim.n
    sim.idle = [False] * sim.n
    return sim.run(t_end)


@pytest.mark.slow
def test_two_cot_phases_share_the_load():
    """Rotation alone gives the legs no restoring force: they start balanced and drift
    apart until one carries most of the load. The pulse has to go to the leg carrying the
    least current, which is what the per-phase current sense of a real multiphase
    controller is for."""
    st = cv.steady(build_cot(2), 2.6e-3)
    assert st["phases"] == 2
    assert st["il_spread"] < 0.05
    for leg in st["il_phase_avg"]:
        assert leg == pytest.approx(IOUT / 2, rel=0.05)


@pytest.mark.slow
def test_cot_dc_correction_removes_the_valley_offset():
    """A plain ripple-mode comparator settles wherever the ripple puts it, a percent or
    two above the reference. ki closes the slow DC loop a digitally trimmed part runs on
    top of it, and the offset has to go -- at both ends of the load range."""
    for load in (IOUT, IOUT / 10):
        plain = cv.steady(build_cot(2, iout=load, ki=0.0), 2.6e-3)["vout_avg"]
        trimmed = cv.steady(build_cot(2, iout=load, ki=1.26e4), 2.6e-3)["vout_avg"]
        assert plain > VOUT * 1.005                      # the offset is there to begin with
        assert trimmed == pytest.approx(VOUT, rel=1e-3)  # and the DC loop takes it out
        assert abs(trimmed - VOUT) < abs(plain - VOUT)


@pytest.mark.slow
def test_cot_dc_loop_does_not_wind_up_through_a_fault():
    """A fault holds the output below the reference for milliseconds. An unclamped DC
    integrator treats that as error to be corrected and winds up to VOLTS, and the moment
    the fault clears it dumps them onto the load -- on a 1 V rail this modelled as a 5 V
    spike and a reverse inductor current past Isat, while the fault check, which looked
    only at the fault window, scored it as a clean recovery.

    The trim loop of a real part has finite authority. Clamped, the overshoot on release
    has to stay the size of a load-step overshoot rather than the size of the rail.
    """
    plant = cv.Plant(
        l_h=300e-9, dcr_ohm=1.75e-3,
        cin=[cv.Bank(582e-6, 278e-6, 1, esl_h=1.5e-9)],
        cout=[cv.Bank(1.408e-3, 71e-6, 1, esl_h=1.0e-9)],
        rds_hs=2.57e-3, rds_ls=0.88e-3, r_top=0.0, r_bot=1e6,
        src_r_ohm=0.02, src_l_h=500e-9)

    def after_a_short(ki_clamp):
        ctrl = cv.COT(cv.Common(vref=VOUT, t_ss=200e-6, pulse_skip=False),
                      fsw=FSW, vout_set=VOUT, t_off_min=55e-9, i_valley_limit=30.0,
                      k_ramp=0.0054, tau_ramp=3.18e-6, t_on_min=35e-9, t_dead=15e-9,
                      phases=2, ki=1.26e4, ki_clamp=ki_clamp)
        ctrl.state, ctrl.vref_now, ctrl.pulsed = "run", VOUT, True
        ctrl.phase, ctrl.il_lp = "ls", 0.25
        sim = cv.Sim(plant, ctrl, vin=12.0, load=cv.Load.current(0.5), fsw_hint=FSW, v0_out=VOUT)
        for k in range(sim.n):
            sim.x[k] = 0.25
        sim.idle = [False] * sim.n
        sim.load = cv.Load.resistor(0.010)          # short the output
        w1 = sim.run(sim.t + 1.0e-3, record_every=2)
        sim.load = cv.Load.current(0.5)             # and clear it
        w2 = sim.run(sim.t + 1.5e-3, record_every=4)
        return max(float(w1.vload.max()), float(w2.vload.max())), \
            min(float(w1.il.min()), float(w2.il.min()))

    v_unbounded, i_unbounded = after_a_short(1e9)   # what an unclamped integrator does
    v_clamped, i_clamped = after_a_short(None)      # the 5 %-of-vref default

    assert v_unbounded > 2.0 * VOUT                 # the failure this pins is real
    assert v_clamped < 1.25 * VOUT                  # and the clamp has to contain it
    assert abs(i_clamped) < abs(i_unbounded)
    assert abs(i_clamped) < 41.0                    # XAL7030-301ME Isat, either polarity


def test_the_two_switches_of_a_leg_never_conduct_together():
    """Dead time has to separate conduction, not the starts of the gate edges.

    A switch whose gate is ramping is still carrying current. Timing the low side from the
    end of the high side's flat top therefore let the two overlap for the whole of the high
    side's fall -- both devices part-on across the full rail. It cost a peak of 929 A and
    about 20 W a phase, and it was invisible from the waveforms that get looked at: the
    switch node was clean, the inductor ripple was within a few percent of the closed form,
    and the only symptom was a stage that appeared to lose five times its datasheet loss.
    """
    tb = bk.BuckTestbench(12, 1.8, 20, 600e3, 150e-9, 1e-4,
                          [bk.CapBank(1e-4, 1, 1e-3)], [bk.CapBank(2.2e-4, 1, 2e-3)],
                          2.57e-3, 0.88e-3, phases=2, edge_s=10e-9, dead_time_s=15e-9)
    period = 1 / tb.fsw
    pulses = {e.name: e for e in tb.circuit(bk.duty(12, 1.8)).elements
              if isinstance(e, ck.VPulse)}
    for k in range(tb.n_phases):
        q = tb.suffix(k)
        hs, ls = pulses[f"VGH{q}"], pulses[f"VGL{q}"]
        # a switch conducts from the moment its gate leaves zero to the moment it returns
        def window(v):
            start = v.delay
            return start, start + v.rise + v.width + v.fall
        for a in window(hs):
            for shift in (-period, 0.0, period):
                lo, hi = window(ls)
                assert not (lo + shift < a < hi + shift), (
                    f"phase {k + 1}: high side conducts at {a * 1e9:.1f} ns, inside the low "
                    f"side's {(lo + shift) * 1e9:.1f}-{(hi + shift) * 1e9:.1f} ns")
        # and the gap between them is the dead time that was asked for
        gap = window(ls)[0] - window(hs)[1]
        assert gap == pytest.approx(tb.dead_time_s, rel=1e-9)
