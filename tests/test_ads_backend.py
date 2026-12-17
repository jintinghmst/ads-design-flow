"""The ADS backend: what can be checked without ADS (rendering, fingerprints from the workspace on
disk, refusing cleanly when ADS is missing), plus integration tests that run only where
HPEESOF_DIR points at an ADS installation."""
import json

import pytest

from adsflow.backend.ads import components, session
from adsflow.backend.ads.session import AdsBackend, render
from adsflow.backend.api import open_backend
from adsflow.core import buck as bk
from adsflow.core.circuit import SimulationUnavailable


def _tb():
    return bk.BuckTestbench(24, 5, 1, 400e3, 22e-6, 0.096, [bk.CapBank(16e-6, 2, 0.002)], [bk.CapBank(4.5e-6, 2, 0.003)],
                            0.1, 0.06)


def _project(tmp_path):
    (tmp_path / "adsflow.json").write_text(json.dumps({"backend": "ads", "workspace": "buck_wrk",
                                                       "library": "buck_lib", "cell": "buck"}), encoding="utf-8")
    return tmp_path


def test_the_buck_testbench_renders_to_ads_components():
    placed, tran = render(_tb().circuit(0.21))
    by = {p["name"]: p for p in placed}
    assert by["L1"]["model"] == "ads_rflib:L" and by["L1"]["params"] == {"L": "2.2e-05 H", "InitCond": "1 A"}
    assert by["RLOAD"]["params"] == {"R": "5 Ohm"} and by["RLOAD"]["pins"] == {"1": "vload", "2": "lgnd"}
    assert by["VGH"]["model"] == "ads_sources:VtPulse" and by["VGH"]["params"]["Period"] == "2.5e-06 s"
    assert by["SHS"]["pins"] == {"1": "vic", "2": "sw", "3": "gh", "4": "0"}
    # ADS holds an SDD's port equations in one repeated parameter, as [port, weight, equation]
    assert by["SHS"]["params"]["SDD"] == [["1", "0", "_v1*(1e-06 + min(max(_v2/5, 0), 1)/0.1)"],
                                          ["2", "0", "_v2/1e9"]]
    assert by["DBODY"]["model"] == "ads_rflib:Diode_Model" and by["DLS"]["params"] == {"Model": "DBODY"}
    assert tran == {"name": "Tran1", "model": "ads_simulation:Tran",
                    "params": {"StopTime": "0.001 s", "MaxTimeStep": "6.25e-09 s"}}
    assert components.unverified() == []        # every row settled on ADS 2026 (build 630)


def test_gates_read_the_workspace_on_disk_without_ads(tmp_path, monkeypatch):
    monkeypatch.delenv("HPEESOF_DIR", raising=False)
    b = open_backend(_project(tmp_path))
    assert isinstance(b, AdsBackend) and not b.has_schematic() and b.schematic_fingerprint() is None
    view = tmp_path / "buck_wrk/buck_lib/buck/schematic"
    view.mkdir(parents=True)
    (view / "sch.oa").write_bytes(b"one")
    fp = b.schematic_fingerprint()
    assert b.has_schematic() and fp and not b.board_laid_out()
    (view / "sch.oa").write_bytes(b"two")
    assert b.schematic_fingerprint() != fp
    with pytest.raises(SimulationUnavailable, match="HPEESOF_DIR"):
        b.transient(_tb().circuit(0.21), tmp_path)
    with pytest.raises(SimulationUnavailable):
        b.components()


def test_an_ads_project_must_name_its_workspace(tmp_path):
    (tmp_path / "adsflow.json").write_text(json.dumps({"backend": "ads"}), encoding="utf-8")
    with pytest.raises(ValueError, match="workspace"):
        open_backend(tmp_path)


def test_the_doctor_says_where_ads_is_missing(monkeypatch):
    from adsflow.backend.ads import doctor
    monkeypatch.delenv("HPEESOF_DIR", raising=False)
    assert doctor.check()["verdict"].startswith("ADS not found")


@pytest.mark.ads
def test_doctor_finds_every_component_the_backend_places():
    from adsflow.backend.ads import doctor
    res = doctor.check()
    assert res["verdict"].startswith("every"), json.dumps(res["components"], indent=1)


@pytest.mark.ads
def test_schematic_round_trip_in_ads(tmp_path):
    from adsflow.backend.api import Component, Pin
    b = open_backend(_project(tmp_path))
    b.build_schematic([Component("R1", "10 Ohm", {"MPN": "RC0603FR-0710RL"}, [Pin("1"), Pin("2")], "ads_rflib:R"),
                       Component("C1", "1 uF", {}, [Pin("1"), Pin("2")], "ads_rflib:C")],
                      [("R1", "1", "VIN"), ("R1", "2", "VOUT"), ("C1", "1", "VOUT"), ("C1", "2", "GND")])
    comps = b.components()
    assert comps["R1"].fields.get("MPN") == "RC0603FR-0710RL"
    assert {p.net for p in comps["C1"].pins} == {"VOUT", "GND"}
    assert b.schematic_fingerprint()


@pytest.mark.ads
@pytest.mark.slow
def test_buck_testbench_runs_in_ads_transient(tmp_path):
    b = open_backend(_project(tmp_path))
    r = _tb().run_at_setpoint(lambda c: b.transient(c, tmp_path), 2)
    assert r["vout_avg"] == pytest.approx(5.0, rel=0.02)
    assert 0 < r["vout_pp"] < 0.05


@pytest.mark.ads
def test_a_drawn_schematic_reads_back_as_the_netlist_it_was_given(tmp_path):
    """The drawing must mean what it was asked to mean.

    ADS takes connectivity from the geometry, so a wire that runs over a pin, turns on one, or
    ends on another net's wire joins them without complaint. Every one of those produced a
    silently wrong netlist while this was being written, and none of them is visible from the
    call's return value: only reading the sheet back catches them.
    """
    from adsflow.backend.api import Component, Pin
    b = open_backend(_project(tmp_path))
    # a divider and its decoupling, placed so the router has to turn corners and avoid pins
    comps = [
        Component("R1", "1 kOhm", {"MPN": "A"}, [Pin("1", "", "VIN"), Pin("2", "", "MID")],
                  "ads_rflib:R", x=0.0, y=0.0),
        Component("R2", "2 kOhm", {"MPN": "B"}, [Pin("1", "", "MID"), Pin("2", "", "GND")],
                  "ads_rflib:R", x=0.0, y=-3.0),
        Component("C1", "1 uF", {"MPN": "C"}, [Pin("1", "", "MID"), Pin("2", "", "GND")],
                  "ads_rflib:C", x=4.0, y=-3.0),
        Component("C2", "10 uF", {"MPN": "D"}, [Pin("1", "", "VIN"), Pin("2", "", "GND")],
                  "ads_rflib:C", x=4.0, y=0.0),
    ]
    out = b.build_schematic(comps, [])
    assert out["components"] == 4
    nets = {n: sorted(f"{r}.{p}" for r, p in pins) for n, pins in b.nets().items()}
    assert nets == {"VIN": ["C2.1", "R1.1"],
                    "MID": ["C1.1", "R1.2", "R2.1"],
                    "GND": ["C1.2", "C2.2", "R2.2"]}


@pytest.mark.ads
def test_parts_placed_on_top_of_each_other_are_refused(tmp_path):
    """Overlapping parts share pin points, which joins their nets and defeats every label."""
    from adsflow.backend.api import Component, Pin
    b = open_backend(_project(tmp_path))
    comps = [Component(r, "1 kOhm", {"MPN": r}, [Pin("1", "", f"N{r}"), Pin("2", "", "GND")],
                       "ads_rflib:R", x=0.0, y=0.0) for r in ("R1", "R2")]
    with pytest.raises(RuntimeError, match="overlap"):
        b.build_schematic(comps, [])
