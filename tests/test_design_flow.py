"""The staged flow on the fake backend: the schematic is simulated and reviewed by the user
before any layout, and the board is verified again after layout."""
import json
from pathlib import Path

import pytest

from adsflow.backend.api import Component, Pin
from adsflow.backend.fake import FakeBackend
from adsflow.core import design

REQ = design.Requirement("R-01", "Output ripple", "Vout ripple", "Vin 24 V, Iout 1 A", "<= 50 mVpp", "user")
PART = design.PartChoice("Output inductor", "SRN6045TA-220M", ["22 uH, Isat 3.3 A"], ["R-01"])


def _draw(fake: FakeBackend, inductor: str) -> None:
    fake.build_schematic([Component("L1", "22uH", {"MPN": inductor}, [Pin("1"), Pin("2")]),
                          Component("C1", "22uF", {"MPN": "GRM32ER71E226KE15"}, [Pin("1"), Pin("2")])],
                         [("L1", "1", "SW"), ("L1", "2", "VOUT"), ("C1", "1", "VOUT"), ("C1", "2", "GND")])


def _results(project: Path, n: int, statuses: dict, stage="schematic") -> None:
    fp = FakeBackend(project).schematic_fingerprint()
    js = project / f"iteration{n}" / "sim" / "results" / design.RESULTS
    js.parent.mkdir(parents=True, exist_ok=True)
    checks = [{"name": name, "status": st, "result": f"{name} result", "to_complete": "",
               "assumptions": ["C1 ESL"] if st == "INCOMPLETE" else [], "layout": name.startswith("S-05")}
              for name, st in statuses.items()]
    js.write_text(json.dumps({"checks": checks, "notes": [], "suite": {
        "stage": stage, "schematic_fingerprint": fp}}), encoding="utf-8")


def _step(project) -> tuple[int, str]:
    s = design.status(project)
    return s["stage"], s["next"]


def test_layout_waits_for_a_simulated_and_accepted_schematic(tmp_path):
    fake = FakeBackend.create(tmp_path)
    p = tmp_path
    assert _step(p)[0] == 1
    design.write_spec(p, "Buck", [REQ], documents=[])
    design.approve(p, design.SPEC, "user", "I accept", documents=[])
    assert _step(p) == (2, "select the parts (draft part selection) and draw the schematic (stage 2)")
    design.write_parts(p, "Buck", [PART], documents=[])
    with pytest.raises(ValueError, match="draw the schematic"):
        design.write_review(p, documents=[])
    _draw(fake, "SRN6045TA-220M")
    stage, nxt = _step(p)
    assert stage == 3 and "verify" in nxt
    with pytest.raises(ValueError, match="simulate the schematic first"):
        design.write_review(p, documents=[])

    # a FAIL in the schematic simulation blocks the review and the layout
    _results(p, 1, {"R-01 Output ripple": "PASS", "S-02 Inductor": "FAIL", "S-05 Layout": "INCOMPLETE"})
    stage, nxt = _step(p)
    assert stage == 3 and "FAILs S-02 Inductor" in nxt and "layout is blocked" in nxt
    rev = design.write_review(p, documents=["md"])
    assert rev["fails"] == ["S-02 Inductor"] and rev["after_layout"] == ["S-05 Layout"]
    assert "must be fixed before layout" in Path(rev["markdown"]).read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="FAIL checks: S-02 Inductor"):
        design.approve(p, design.REVIEW, "user", "go ahead", documents=[])

    # the parts are changed, the schematic redrawn and simulated again: no FAIL
    design.write_parts(p, "Buck", [design.PartChoice("Output inductor", "XAL6060-223", ["Isat 4 A"], ["R-01"])],
                       change="Isat 4 A inductor", documents=[])
    _draw(fake, "XAL6060-223")
    assert "verify" in _step(p)[1]                              # iteration 1 ran on the old schematic
    _results(p, 2, {"R-01 Output ripple": "PASS", "S-02 Inductor": "PASS", "R-07 Thermal": "INCOMPLETE",
                    "S-05 Layout": "INCOMPLETE"})
    assert "write the schematic review" in _step(p)[1]
    rev = design.write_review(p, documents=[])
    assert rev["fails"] == [] and rev["open_items"] == 1 and rev["revision"] == 2
    assert "wait for the user to accept it" in _step(p)[1]
    out = design.approve(p, design.REVIEW, "user", "go ahead with the layout", documents=[])
    assert out["part_selection"] == "accepted" and design.load(p, design.PARTS)["status"] == "accepted"
    assert _step(p) == (4, "schematic review accepted: the layout may start (stage 4)")

    # layout: the board must be verified again with its parasitics
    fake.lay_out({"L1": (10.0, 5.0), "C1": (14.0, 5.0)})
    stage, nxt = _step(p)
    assert stage == 5 and "post-layout verification" in nxt
    _results(p, 3, {"R-01 Output ripple": "FAIL", "S-02 Inductor": "PASS"}, stage="layout")
    assert "fix the layout" in _step(p)[1]
    _results(p, 4, {"R-01 Output ripple": "PASS", "S-02 Inductor": "PASS"}, stage="layout")
    assert _step(p)[0] == 6

    # a schematic change after acceptance reopens the review
    fake.set_fields("C1", {"MPN": "GRM32ER71E226KE15L"})
    stage, nxt = _step(p)
    assert stage == 3 and "verify" in nxt
    with pytest.raises(ValueError, match="schematic changed"):
        design.approve(p, design.REVIEW, "user", "ok", documents=[])


def test_fake_backend_reads_back_what_it_drew(tmp_path):
    fake = FakeBackend.create(tmp_path)
    assert not fake.has_schematic() and fake.schematic_fingerprint() is None
    _draw(fake, "SRN6045TA-220M")
    assert fake.nets() == {"SW": [("L1", "1")], "VOUT": [("L1", "2"), ("C1", "1")], "GND": [("C1", "2")]}
    assert fake.components()["L1"].fields["MPN"] == "SRN6045TA-220M"
    from adsflow.core import buck as bk
    from adsflow.core.circuit import SimulationUnavailable
    tb = bk.BuckTestbench(24, 5, 1, 400e3, 22e-6, 0.096, [bk.CapBank(16e-6, 2, 0.002)], [bk.CapBank(4.5e-6, 2, 0.003)],
                          0.1, 0.06)
    with pytest.raises(SimulationUnavailable, match="ADS Transient is needed"):
        tb.run(0.21, lambda c: fake.transient(c, tmp_path))
