"""Bill of materials: grouping, designator order, and refusing to look ready when it isn't."""
import csv

import pytest

from adsflow.core import manufacture as mf


def comp(value, mpn="", mfr="", model="ads_rflib:C", note=""):
    return {"value": value, "model": model,
            "fields": {k: v for k, v in (("MPN", mpn), ("Manufacturer", mfr), ("Note", note)) if v}}


def test_identical_parts_group_onto_one_line_with_every_designator():
    """A fabricator's importer reads designators literally, so a grouped line enumerates
    them. R10 sorts after R9, not between R1 and R2."""
    comps = {f"C{i}": comp("22 uF", "GRM21BR60J226ME39", "Murata") for i in (1, 2, 10, 9)}
    rows, counts = mf.bom_rows(comps)
    assert counts["lines"] == 1 and counts["components"] == 4
    assert rows[0]["Quantity"] == 4
    assert rows[0]["Designator"] == "C1, C2, C9, C10"


def test_same_part_number_but_a_different_value_is_a_different_line():
    rows, counts = mf.bom_rows({"R1": comp("10 kOhm", "CRCW060310K0FKEA", "Vishay", "ads_rflib:R"),
                                "R2": comp("1 kOhm", "CRCW06031K00FKEA", "Vishay", "ads_rflib:R")})
    assert counts["lines"] == 2


def test_a_part_with_no_number_is_reported_not_dropped():
    """Silently dropping it would make the BOM look complete while the board cannot be built."""
    rows, counts = mf.bom_rows({"U1": comp("", "MP2888A", "MPS"), "J9": comp("")})
    assert counts["components"] == 2 and counts["lines"] == 2      # still on the BOM
    assert counts["without_mpn"] == ["J9"]


def test_a_placeholder_part_number_is_called_out_separately():
    """TBD-... is worse than blank: it occupies the MPN column and looks orderable."""
    _, counts = mf.bom_rows({"C1": comp("220 uF", "TBD-POLYMER-220UF-2V")})
    assert counts["without_mpn"] == [] and counts["placeholder_mpn"] == ["C1"]


def test_the_written_file_round_trips(tmp_path):
    out = tmp_path / "bom.csv"
    res = mf.write_bom({"C1": comp("22 uF", "GRM21", "Murata"),
                        "C2": comp("22 uF", "GRM21", "Murata")}, out)
    assert res["bytes"] > 0 and res["lines"] == 1
    got = list(csv.DictReader(out.open(encoding="utf-8")))
    assert got[0]["Designator"] == "C1, C2" and got[0]["Quantity"] == "2"
    assert got[0]["Comment"] == "22 uF" and got[0]["MPN"] == "GRM21"


def test_readiness_is_not_claimed_while_any_line_lacks_a_real_part(tmp_path):
    res = mf.write_bom({"C1": comp("22 uF", "GRM21"), "C2": comp("220 uF", "TBD-POLYMER")},
                       tmp_path / "b.csv")
    assert res["every_line_has_a_part_number"] is False
    assert "NOT READY" in res["note"]
    res2 = mf.write_bom({"C1": comp("22 uF", "GRM21")}, tmp_path / "c.csv")
    assert res2["every_line_has_a_part_number"] is True
    assert "not a check" in res2["note"]        # and it still does not overclaim


def test_an_empty_bom_is_an_error_not_a_success(tmp_path):
    """A zero-row CSV written without complaint is the failure mode this guards."""
    with pytest.raises(ValueError, match="empty"):
        mf.write_bom({}, tmp_path / "empty.csv")


def test_ungrouped_gives_one_line_per_component(tmp_path):
    rows, counts = mf.bom_rows({"C1": comp("22 uF", "G"), "C2": comp("22 uF", "G")}, group=False)
    assert counts["lines"] == 2 and all(r["Quantity"] == 1 for r in rows)
