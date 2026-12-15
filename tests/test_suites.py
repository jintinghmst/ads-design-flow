"""Standard verification suites: every design of a circuit class gets the same checks,
in the same order, with the same charts, whatever its inputs and whatever fails."""
import json
from pathlib import Path

import pytest

from adsflow.backend.fake import FakeBackend
from adsflow.core.report import FAIL, INCOMPLETE, PASS, Check
from adsflow.core.suites import base, buck

BUCK_CHECKS = ["R-01 Input range", "R-02 Output accuracy", "R-03 Output ripple", "R-04 Load transient",
               "R-05 Startup", "R-06 Loop stability", "R-07 Efficiency", "R-08 Thermal",
               "R-09 Short-circuit protection", "S-01 Switch-node and pin stress", "S-02 Inductor",
               "S-03 Input capacitor RMS current", "S-04 Input network", "S-05 Layout copper and parasitics",
               "S-06 Model validation"]
BUCK_CHARTS = ["Output voltage vs input voltage", "Output voltage window at the load",
               "Inductor ripple current vs input voltage",
              "Input capacitor RMS current and inductor peak current vs input voltage",
               "Output voltage ripple (AC part)", "Input voltage ripple at the IC (AC part)", "Inductor current",
               "Switch-node voltage", "Load step response", "Start-up and restart", "Loop gain",
               "Efficiency vs input voltage", "Losses at Vin max, full load", "Board temperature",
               "Overload and output short", "Switch node and VIN pin", "Inductor currents against ratings",
               "Input capacitor RMS current vs input voltage", "Input network impedance", "Lumped layout parasitics",
               "Transient against closed form"]


def test_an_empty_project_still_gets_every_check_and_chart(tmp_path):
    FakeBackend.create(tmp_path)
    out = buck.run(tmp_path, 1)
    assert out["checks"] == BUCK_CHECKS
    assert out["charts"] == BUCK_CHARTS
    assert out["counts"] == {"PASS": 0, "FAIL": 0, "INCOMPLETE": len(BUCK_CHECKS)}
    data = json.loads(Path(out["json"]).read_text(encoding="utf-8"))
    assert all(c["to_complete"].startswith("needs ") for c in data["checks"])
    assert all(Path(f["path"]).is_file() for c in data["checks"] for f in c["figures"])
    assert data["suite"]["name"] == "buck" and data["suite"]["inputs_hash"] != "none"
    assert Path(out["pdf"]).read_bytes()[:5] == b"%PDF-"
    assert Path(out["inputs"]) == tmp_path / "iteration1/sim/inputs/buck_design.json"
    again = buck.run(tmp_path, 1)                      # same inputs: same list, same charts
    assert again["checks"] == out["checks"] and again["charts"] == out["charts"]


def test_a_failing_slot_is_reported_never_dropped(tmp_path):
    def boom(ctx):
        raise RuntimeError("ngspice gave up")

    def ok(ctx):
        c = Check("x", "<= 1", "0.5", PASS, "m", value=0.5, limit=1.0)
        return [c], {}

    slots = [base.Slot("R-01", "A", "m", ["Chart A"], boom), base.Slot("R-02", "B", "m", ["Chart B"], ok)]
    out = base.run_slots(slots, None, tmp_path)
    assert [c.name for c in out] == ["R-01 A", "R-02 B"]
    assert out[0].status == INCOMPLETE and "ngspice gave up" in out[0].to_complete
    assert out[1].status == PASS and [f["title"] for f in out[1].figures] == ["Chart B"]   # placeholder kept
    assert all(Path(f["path"]).is_file() for c in out for f in c.figures)


def test_combine_takes_the_worst_status_and_the_binding_margin():
    a = Check("a", "<= 1", "0.5", PASS, "m", sources=["s1"], value=0.5, limit=1.0)
    b = Check("b", "<= 1", "0.9", INCOMPLETE, "m", assumptions=["x"], value=0.9, limit=1.0)
    c = Check("c", "<= 1", "1.2", FAIL, "m", value=1.2, limit=1.0)
    assert base.combine("R", [a, b]).status == INCOMPLETE
    assert base.combine("R", [a, b]).value == 0.9                  # the smaller margin
    assert base.combine("R", [a, b, c]).status == FAIL
    assert base.combine("R", []).status == INCOMPLETE


def test_worst_case_bounds_decide_only_what_all_corners_agree_on(tmp_path):
    from adsflow.core.project import Folders
    FakeBackend.create(tmp_path)
    ctx = buck.Context(tmp_path, Folders(tmp_path, 1), {}, buck.SETTINGS)

    def mk(assumed):
        return Check("Output ripple", "<= 50 mVpp", "x", INCOMPLETE, "m", assumptions=list(assumed),
                     value=0.01, limit=0.05)
    seen = []
    c = buck.bounded(ctx, mk(["C1 ESL", "C2 DC-bias curve", "C4 DC-bias curve (none: nominal C)"]),
                     lambda cc: seen.append(cc.corner) or 0.01 / cc.corner["cbias"] * 0.2, lambda x: x * 1e3, "mVpp", "")
    assert len(seen) == 4 and {s["cbias"] for s in seen} == {0.07, 1.0}       # every corner of both bounds
    assert c.status == PASS and all(a.startswith("bounded: ") for a in c.assumptions)
    assert any("Fortunato" in s for s in c.sources) and c.value == pytest.approx(0.002 / 0.07)
    c = buck.bounded(ctx, mk(["C2 DC-bias curve"]), lambda cc: 0.004 / cc.corner["cbias"], lambda x: x, "V", "")
    assert c.status == INCOMPLETE and "depends on where" in c.to_complete         # corners disagree
    c = buck.bounded(ctx, mk(["C2 DC-bias curve"]), lambda cc: 0.2, lambda x: x, "V", "")
    assert c.status == FAIL                                                          # misses at every corner
    c = buck.bounded(ctx, mk(["C2 DC-bias curve", "source R"]), lambda cc: 0.0, lambda x: x, "V", "")
    assert c.status == INCOMPLETE and c.assumptions == ["C2 DC-bias curve", "source R"]   # not boundable: untouched
