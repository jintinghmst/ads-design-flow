"""Manufacturer data: a value is kept only with a verbatim quote from its page, the cache is
keyed by MPN and document, and recorded values reach the verification inputs."""
import io
import json
import sys
import types
from pathlib import Path

import pytest


from adsflow.core import partdata  # noqa: E402

PAGES = [
    "Buck regulator XYZ1000\nDS99999 Rev. B\nPeak-current-mode control\nPFM at light load",
    "7.1 Absolute Maximum Ratings\nVIN to PGND\n–0.3\n38\nV\nSW to PGND less than 100-ns transients\n–3.5\n38",
    "7.5 Electrical Characteristics\nVFB\nFeedback voltage\n0.985\n1\n1.015\nV\nRDS-ON-HS\nHigh-side MOSFET ON-\n"
    "resistance\n95\n160\nmΩ\nƒSW\nSwitching frequency\n340\n400\n460\nkHz",
]


def _pdf(path: Path, pages=PAGES) -> Path:
    import fitz
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        page.insert_text((50, 72), text, fontname="china-s")       # a font with Ω, ƒ and the en dash
    doc.save(path)
    return path


@pytest.fixture()
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("ADSFLOW_PARTS_DIR", str(tmp_path / "parts"))
    monkeypatch.setenv("ADSFLOW_JLCPCB_DB", str(tmp_path / "none.db"))
    return tmp_path


def test_fetch_keeps_the_text_and_points_at_the_pages(cache):
    out = partdata.fetch("XYZ1000DDA", "ic", pdf_path=str(_pdf(cache / "ds.pdf")))
    assert out["pages"] == 3 and out["document"]["language"] == "en"
    assert out["document"]["doc_id"].startswith("DS99999")
    assert 3 in out["candidates"]["rds_hs"]["pages"] and 2 in out["candidates"]["vin_abs_max"]["pages"]
    assert "=== page 3 ===" in Path(out["text"]).read_text(encoding="utf-8")
    assert out["missing"] == list(partdata.FIELDS["ic"])


def test_record_keeps_only_quoted_values(cache):
    partdata.fetch("XYZ1000DDA", "ic", pdf_path=str(_pdf(cache / "ds.pdf")))
    out = partdata.record("XYZ1000DDA", [
        {"field": "rds_hs", "value": 0.095, "page": 3, "quote": "High-side MOSFET ON- resistance 95 160 mΩ"},
        {"field": "vin_abs_max", "value": 38, "page": 2, "quote": "VIN to PGND -0.3 38 V"},     # en dash in the PDF
        {"field": "controller", "value": "peak_current", "page": 1, "quote": "Peak-current-mode control"},
        {"field": "vref_typ", "value": 1.0, "page": 2, "quote": "Feedback voltage 0.985 1 1.015 V"},   # wrong page
        {"field": "fsw", "value": 450e3, "page": 3, "quote": "Switching frequency 340 400 460 kHz"},   # not in quote
        {"field": "fsw", "value": 0.4, "page": 3, "quote": "Switching frequency 340 400 460 kHz"},     # wrong unit
        {"field": "light_load_mode", "value": "burst", "page": 1, "quote": "PFM at light load"},       # not allowed
        {"field": "bogus", "value": 1, "page": 1, "quote": "Buck regulator"},
    ])
    assert out["accepted"] == ["rds_hs", "vin_abs_max", "controller"]
    reasons = {r["field"] + str(i): r["reason"] for i, r in enumerate(out["rejected"])}
    assert any("verbatim" in r for r in reasons.values())
    assert any("does not contain 450000" in r for r in reasons.values())
    assert any("outside" in r for r in reasons.values())
    rec = partdata.part("XYZ1000DDA")["fields"]
    assert rec["rds_hs"]["value"] == 0.095 and rec["rds_hs"]["source"].startswith("XYZ1000DDA datasheet DS99999")
    assert "p.3" in rec["rds_hs"]["source"] and rec["controller"]["value"] == "peak_current"


def test_a_new_document_drops_values_read_from_the_old_one(cache):
    partdata.fetch("XYZ1000DDA", "ic", pdf_path=str(_pdf(cache / "a.pdf")))
    partdata.record("XYZ1000DDA", [{"field": "vin_abs_max", "value": 38, "page": 2, "quote": "VIN to PGND -0.3 38 V"}])
    pages = PAGES[:2] + [PAGES[2] + "\nRevised table"]
    out = partdata.fetch("XYZ1000DDA", "ic", pdf_path=str(_pdf(cache / "b.pdf", pages)))
    assert out["recorded"] == [] and partdata.part("XYZ1000DDA")["fields"] == {}


def test_fill_inputs_by_mpn_and_role(cache):
    partdata.fetch("XYZ1000DDA", "ic", pdf_path=str(_pdf(cache / "ds.pdf")))
    partdata.record("XYZ1000DDA", [
        {"field": "rds_hs", "value": 0.095, "page": 3, "quote": "High-side MOSFET ON- resistance 95 160 mΩ"},
        {"field": "vin_abs_max", "value": 38, "page": 2, "quote": "VIN to PGND -0.3 38 V"},
        {"field": "controller", "value": "peak_current", "page": 1, "quote": "Peak-current-mode control"}])
    comp = lambda mpn: types.SimpleNamespace(fields={"MPN": mpn})  # noqa: E731
    doc = {"refs": {"ic": "U1", "inductor": "L1", "cin": ["C1"], "cout": []},
           "ic": {"controller": None, "rds_hs": {"value": None, "unit": "ohm", "source": ""},
                  "vin_abs_max": {"value": 36, "unit": "V", "source": "my own notes"}}}
    filled = partdata.fill_inputs(doc, {"U1": comp("XYZ1000DDA"), "C1": comp("UNKNOWN"), "R1": types.SimpleNamespace(fields={})})
    assert filled == {"U1": ["rds_hs", "controller"]}                 # a sourced entry is kept
    assert doc["ic"]["rds_hs"]["value"] == 0.095 and "p.3" in doc["ic"]["rds_hs"]["source"]
    assert doc["ic"]["vin_abs_max"]["value"] == 36 and doc["ic"]["controller"] == "peak_current"
    partdata.fill_inputs(doc, {"U1": comp("XYZ1000DDA")}, overwrite=True)
    assert doc["ic"]["vin_abs_max"]["value"] == 38


def test_download_follows_a_viewer_page_and_refuses_html(cache, monkeypatch):
    pdf = _pdf(cache / "ds.pdf").read_bytes()
    pages = {"https://dist.example/ds.pdf": b"<html><a href='https://files.example/real.pdf?id=1'>x</a></html>",
             "https://files.example/real.pdf?id=1": pdf,
             "https://dist.example/stub.pdf": b"<!DOCTYPE html><html>no file here</html>"}

    class R(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(partdata.urllib.request, "urlopen", lambda req, timeout=60: R(pages[req.full_url]))
    partdata.download("https://dist.example/ds.pdf", cache / "got.pdf")
    assert (cache / "got.pdf").read_bytes().startswith(b"%PDF")
    with pytest.raises(ValueError, match="did not return a PDF"):
        partdata.download("https://dist.example/stub.pdf", cache / "nope.pdf")


def test_language_and_manufacturer_links():
    assert partdata._language(["Electrical Characteristics"]) == "en"
    assert partdata._language(["电气特性 开关频率 反馈电压"]) == "zh"
    assert partdata.manufacturer_urls("LMR33620ADDAR", "Texas Instruments") == [
        "https://www.ti.com/lit/ds/symlink/lmr33620.pdf"]
    assert partdata.manufacturer_urls("CL31A226KAHNNNE", "Samsung") == []


def test_vendor_model_esr_esl_from_a_netlist(cache, monkeypatch):
    import math
    import zipfile
    import numpy as np
    # a series R-L-C: |Z| is minimum at 1/(2 pi sqrt(LC)), Re(Z) = R at every frequency
    R, L, C = 0.004, 0.5e-9, 10e-6
    net = "\n".join(["* Murata P/N :GRM00TEST", "*   Temperature = 25 degC", "*   DC Bias Voltage = 0V",
                     ".SUBCKT GRM00TEST Port1 Port2", f"C01 Port1 N01 {C:.6e}", f"L02 N01 N02 {L:.6e}",
                     f"R03 N02 Port2 {R:.6e}", ".ENDS"])
    z = partdata.netlist_impedance(net, [1e6])[0]
    w = 2 * math.pi * 1e6
    assert z == pytest.approx(R + 1j * (w * L - 1 / (w * C)), rel=1e-9)
    lib = cache / "vendor" / "murata" / "static-test"
    lib.mkdir(parents=True)
    with zipfile.ZipFile(lib / "test.zip", "w") as zf:
        zf.writestr("High_dielectric_constant/GRM00TEST.mod", net)
    monkeypatch.setenv("ADSFLOW_VENDOR_DIR", str(cache / "vendor"))
    out = partdata.model("GRM00TESTL")                      # the packaging letter is not in the model name
    assert out["c0_uF"] == pytest.approx(10, rel=1e-3)
    assert out["esl_nH"] == pytest.approx(0.5, rel=0.02)    # from the resonance on a 1500-point grid
    assert out["esr_mohm"]["400 kHz"] == pytest.approx(4.0, rel=1e-6)
    rec = partdata.part("GRM00TESTL")
    assert "Murata static SPICE model GRM00TEST.mod" in rec["models"]["esl"]["source"]
    comp = types.SimpleNamespace(fields={"MPN": "GRM00TESTL"})
    doc = {"refs": {"cout": ["C8"]}, "ic": {"fsw": {"value": 400e3}}, "capacitors": {"C8": {}}}
    partdata.fill_inputs(doc, {"C8": comp})
    assert doc["capacitors"]["C8"]["esr"]["value"] == pytest.approx(0.004, rel=1e-6)
    assert "fSW 400 kHz" in doc["capacitors"]["C8"]["esr"]["source"]
    with pytest.raises(ValueError, match="no plain-text vendor model"):
        partdata.model("GRM99NOPE")


def test_a_value_written_with_a_space_keeps_its_prefix():
    """"22 uF" is 22 microfarads, not 22 farads.

    ADS writes component values with a space between the number and the unit, and so does a
    person. Parsed as two tokens the prefix was dropped, and the suite simulated a 22 F
    capacitor -- a million times the part. The simulator's only complaint was that the
    capacitor was "unusually large", on a line nothing reads.
    """
    from adsflow.core import units
    F, H, R = units.default_unit_for("C1"), units.default_unit_for("L1"), units.default_unit_for("R1")
    assert units.parse_value("22 uF", F).value == pytest.approx(22e-6)
    assert units.parse_value("22uF", F).value == pytest.approx(22e-6)
    assert units.parse_value("220 uF", F).value == pytest.approx(220e-6)
    assert units.parse_value("300 nH", H).value == pytest.approx(300e-9)
    assert units.parse_value("100 kOhm", R).value == pytest.approx(100e3)
    # "nF" is nanofarad after a number, and "not fitted" only once the unit is settled
    assert units.parse_value("22 nF", F).value == pytest.approx(22e-9)
    assert units.parse_value("22 nF", F).dnp is False
    v = units.parse_value("470pF DNP", F)
    assert v.value == pytest.approx(470e-12) and v.dnp is True
