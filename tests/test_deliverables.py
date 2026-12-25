"""Items 4 to 6: the part-number cross-check, the report's shape, and the file split."""
import json

import pytest

from adsflow.core import deliver, partsheet as ps, reportdoc as rd
from adsflow.core.simsheet import SheetDesign


class FakeCtx:
    """Just enough design to exercise the cross-check without ADS."""
    def __init__(self, **vals):
        self.vals = vals
        self.d = {"capacitors": {}}

    class P:
        def __init__(self, v, src=""):
            self.value, self.source = v, src

    @property
    def L(self):
        return self.P(self.vals["L"])

    def pd(self, sec, key, name=""):
        return self.P(self.vals[key])

    def p(self, sec, key, unit="", name=""):
        return self.P(self.vals[key]) if key in self.vals else None

    @property
    def phases(self):
        return self.vals["phases"]

    def refs(self, key):
        return []

    def banks(self, role, v):
        from adsflow.core.buck import CapBank
        return self.vals[role]


def _ctx():
    from adsflow.core.buck import CapBank
    return FakeCtx(L=1.6e-7, dcr=1.15e-3, rds_hs=2.57e-3, rds_ls=0.88e-3,
                   fsw=400e3, vout=1.0, phases=2,
                   cin=[CapBank(2.2e-5, 20, 2.2e-3)], cout=[CapBank(2.2e-5, 64, 1.0e-3)])


def test_the_cross_check_catches_a_sheet_that_drifted_from_the_parts():
    """Two schematics of the same circuit drift silently; this is what notices.

    The first simulation sheet was built from plausible defaults and disagreed with the
    design about six values at once -- an input bank less than half the real one, an ESR
    thirteen times too large. Nothing in either schematic would have said so.
    """
    ctx = _ctx()
    guessed = SheetDesign(l_h=150e-9, l_dcr_ohm=5e-4)       # the defaults, not the design
    bad = {m.what for m in ps.cross_check(guessed, ctx)}
    assert "inductor L" in bad and "inductor DCR" in bad
    assert any("150" in m.detail or "1.5e-07" in m.detail
               for m in ps.cross_check(guessed, ctx))
    # built FROM the design, the two agree
    assert ps.cross_check(ps.sheet_design_from(ctx), ctx) == []


def test_a_sheet_built_from_the_design_takes_the_real_values():
    d = ps.sheet_design_from(_ctx())
    assert d.l_h == pytest.approx(1.6e-7) and d.l_dcr_ohm == pytest.approx(1.15e-3)
    assert d.phases == 2 and d.fsw == pytest.approx(400e3)
    assert d.cin[0] == pytest.approx(2.2e-5 * 20)


def test_the_report_never_says_incomplete_about_the_converter():
    """INCOMPLETE is a statement about the run, not about whether the design meets a limit."""
    checks = [{"name": "R06 x", "meets": True, "status": "INCOMPLETE", "value": 1.0,
               "limit": 1.01, "sense": "max", "to_complete": "needs a board"}]
    row, = rd.one_page(checks)
    assert row["verdict"] == "MEETS"
    assert "board" in row["caveat"]              # the caveat is kept, just not as a verdict


def test_a_requirement_decided_by_an_assumption_is_flagged_for_a_range():
    tight = {"name": "R08 e", "meets": True, "value": 0.9113, "limit": 0.91,
             "sense": "min", "margin": 0.0014, "assumptions": ["theta_JA"]}
    wide = {"name": "R10 r", "meets": True, "value": 0.004, "limit": 0.015,
            "sense": "max", "margin": 0.73, "assumptions": ["ESR"]}
    bare = {"name": "R11 t", "meets": True, "value": 1.0, "limit": 2.0, "sense": "max"}
    names = rd.needs_range([tight, wide, bare])
    assert "R08 e" in names          # a hair above its limit: the assumption decides it
    assert "R10 r" not in names      # miles inside: no assumption changes the verdict
    assert "R11 t" not in names      # nothing assumed


def test_changes_report_both_flipped_verdicts_and_moved_numbers():
    prev = [{"name": "R06", "meets": False, "value": 0.9896},
            {"name": "R14", "meets": False, "value": 55.0}]
    cur = [{"name": "R06", "meets": True, "value": 1.004},
           {"name": "R14", "meets": False, "value": 55.71}]
    out = rd.changes(prev, cur)
    assert any("R06" in c and "->" in c for c in out)
    assert not any("R14" in c for c in out)      # 1.3% is not a change worth a line


def test_the_split_copies_and_names_what_people_need(tmp_path):
    it = tmp_path / "iteration9"
    (it / "reports").mkdir(parents=True)
    (it / "sim" / "results").mkdir(parents=True)
    (it / "reports" / "buck_verification.pdf").write_bytes(b"%PDF-")
    (it / "sim" / "results" / "big.npz").write_bytes(b"\0" * 10)
    res = deliver.split(it, tmp_path / "out")
    assert (res.people / "Verification report.pdf").is_file()
    assert (res.machine / "sim" / "results" / "big.npz").is_file()
    assert res.machine_files == 1
    # the original is untouched, because the split copies
    assert (it / "reports" / "buck_verification.pdf").is_file()
    # and it says what a reader is still missing rather than calling itself a success
    assert not res.everything_people_need
    assert "Parts list.csv" in res.missing
