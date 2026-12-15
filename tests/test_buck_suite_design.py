"""A complete buck on the fake backend: the closed-loop checks run on the converter model, and
every check that needs the switched transient waits for ADS instead of being guessed."""
import json
from dataclasses import replace
from pathlib import Path

import pytest

from adsflow.backend.api import Component, Pin
from adsflow.backend.fake import FakeBackend
from adsflow.core.suites import buck

SRC = "test datasheet"


def _e(value, unit):
    return {"value": value, "unit": unit, "source": SRC}


def _buck(tmp_path) -> Path:
    fake = FakeBackend.create(tmp_path)
    two = lambda ref, value: Component(ref, value, {"MPN": f"P-{ref}"}, [Pin("1"), Pin("2")])  # noqa: E731
    fake.build_schematic(
        [Component("U1", "LMR33620", {"MPN": "LMR33620ADDAR"}, [Pin(n) for n in "123456"]),
         two("L1", "22uH"), two("C1", "10uF"), two("C2", "47uF"), two("R1", "100k"), two("R2", "24.9k")],
        [("U1", "1", "VIN"), ("U1", "2", "SW"), ("U1", "3", "GND"), ("U1", "4", "FB"), ("U1", "5", "VIN"),
         ("U1", "6", "BOOT"), ("L1", "1", "SW"), ("L1", "2", "VOUT"), ("C1", "1", "VIN"), ("C1", "2", "GND"),
         ("C2", "1", "VOUT"), ("C2", "2", "GND"), ("R1", "1", "VOUT"), ("R1", "2", "FB"), ("R2", "1", "FB"),
         ("R2", "2", "GND")])
    buck.template(tmp_path, 1)
    path = tmp_path / "iteration1/sim/inputs/buck_design.json"
    d = json.loads(path.read_text(encoding="utf-8"))
    d["operating"] |= {"vin_min": _e(18, "V"), "vin_nom": _e(24, "V"), "vin_max": _e(32, "V"),
                       "vout": _e(5.0, "V"), "iout_max": _e(1.0, "A")}
    d["ic"] |= {"fsw": _e(400e3, "Hz"), "rds_hs": _e(0.1, "ohm"), "rds_ls": _e(0.06, "ohm"),
                "vref_typ": _e(1.0, "V"), "vref_min": _e(0.985, "V"), "vref_max": _e(1.015, "V"),
                "controller": "peak_current", "i_peak_limit": _e(2.9, "A")}
    path.write_text(json.dumps(d, indent=1), encoding="utf-8")
    return path


def test_the_template_reads_the_buck_from_the_backend(tmp_path):
    d = json.loads(_buck(tmp_path).read_text(encoding="utf-8"))
    r = d["refs"]
    assert (r["ic"], r["inductor"], r["cin"], r["cout"]) == ("U1", "L1", ["C1"], ["C2"])
    assert (r["r_top"], r["r_bot"], r["ic_vin"], r["ic_sw"], r["ic_gnd"]) == ("R1", "R2", "1", "2", "3")


@pytest.mark.slow
def test_switching_checks_wait_for_ads_and_closed_loop_checks_run(tmp_path):
    _buck(tmp_path)
    light = replace(buck.SETTINGS, cl_load_fractions=(1.0,), stability_points=3, settle_periods=150)
    out = buck.run(tmp_path, 1, settings=light, documents=())
    data = json.loads(Path(out["json"]).read_text(encoding="utf-8"))
    checks = {c["name"]: c for c in data["checks"]}
    for name in ("R-03 Output ripple", "S-01 Switch-node and pin stress", "S-03 Input capacitor RMS current",
                 "S-06 Model validation"):
        assert checks[name]["status"] == "INCOMPLETE"
        assert "ADS Transient is needed" in checks[name]["to_complete"], (name, checks[name]["to_complete"])
    r01 = checks["R-01 Input range"]
    assert "needs" not in r01["to_complete"] and "V over Vin" in r01["result"]     # the converter model ran
    assert data["suite"]["backend"] == "fake" and data["suite"]["stage"] == "schematic"
    assert data["suite"]["schematic_fingerprint"] == FakeBackend(tmp_path).schematic_fingerprint()
