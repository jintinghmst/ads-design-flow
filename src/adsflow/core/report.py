"""Spec checks with an explicit evidence trail.

A ``Check`` records what was compared, how the number was obtained, and what it
assumed. Status rules:

- PASS / FAIL only when every input the result depends on is sourced
  (design file, datasheet, user spec) and the method is stated.
- INCOMPLETE when any governing input is assumed, a model is missing, or the
  method cannot answer the question (e.g. loop stability without a controller
  model). The report says what would complete it.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

PASS, FAIL, INCOMPLETE = "PASS", "FAIL", "INCOMPLETE"


@dataclass
class Check:
    name: str
    requirement: str          # human-readable limit, e.g. "<= 50 mVpp"
    result: str               # human-readable observed value
    status: str               # PASS / FAIL / INCOMPLETE
    method: str               # "closed-form", "SPICE transient", ...
    sources: list[str] = field(default_factory=list)      # where inputs came from
    assumptions: list[str] = field(default_factory=list)  # anything not sourced
    to_complete: str = ""     # what evidence would turn INCOMPLETE into PASS/FAIL
    # Machine-readable comparison, used by the optimisation cycle. ``status``
    # says how trustworthy the evidence is; ``meets`` says whether the number,
    # as modelled, is inside the limit. An INCOMPLETE check can still miss.
    value: float | None = None
    limit: float | None = None
    sense: str = "max"        # "max": value <= limit; "min": value >= limit
    layout: bool = False      # result depends on the board, not only the schematic
    lever: str = ""           # the design or layout change that moves the value
    # graphs of this result: [{"title", "path"}] (PNG), drawn by the tool or script that made it
    figures: list[dict] = field(default_factory=list)

    @property
    def meets(self) -> bool | None:
        if self.value is None or self.limit is None:
            return None
        return self.value <= self.limit if self.sense == "max" else self.value >= self.limit

    @property
    def margin(self) -> float | None:
        """Signed fractional margin to the limit; negative means it misses."""
        if self.value is None or self.limit is None or self.limit == 0:
            return None
        m = (self.limit - self.value) / abs(self.limit)
        return m if self.sense == "max" else -m


def _ref_ranges(refs: list[str]) -> str:
    """C1 C2 C3 C7 -> "C1-C3, C7"."""
    groups: dict[str, list[int]] = {}
    loose = []
    for r in refs:
        m = re.fullmatch(r"([A-Za-z]+)(\d+)", r)
        (groups.setdefault(m.group(1), []).append(int(m.group(2))) if m else loose.append(r))
    out = []
    for pre, nums in sorted(groups.items()):
        nums = sorted(set(nums))
        start = prev = nums[0]
        runs = []
        for n in nums[1:] + [None]:
            if n != prev + 1:
                runs.append(f"{pre}{start}" if start == prev else f"{pre}{start}-{pre}{prev}")
                start = n
            prev = n
        out += runs
    return ", ".join(out + sorted(loose))


def condense(items) -> list[str]:
    """Collapse per-part repetition into one line per kind.

    "C1 ESR; C1 ESL; C2 ESR; C2 ESL; ..." over forty capacitors is four hundred entries that
    say one thing: no capacitor has measured ESR or ESL. The reader needs the kind and the
    count, not the enumeration -- which stays in the JSON for anything that wants it."""
    by_kind: dict[str, list[str]] = {}
    bare: list[str] = []
    for raw in items:
        t = str(raw).strip()
        # "<design> (C29 = 22 uF)": one part's schematic value
        m2 = re.match(r"^(.+?)\s*\(([A-Za-z]{1,3}\d+)\s*=[^)]*\)$", t)
        if m2:
            by_kind.setdefault(f"{m2.group(1)} component value", []).append(m2.group(2))
            continue
        m = re.match(r"^([A-Za-z]{1,3}\d+)\s+(.+)$", t)
        if m:
            by_kind.setdefault(m.group(2), []).append(m.group(1))
        else:
            bare.append(t)
    out = list(dict.fromkeys(bare))
    for kind, refs in by_kind.items():
        refs = sorted(set(refs))
        out.append(f"{kind} — {len(refs)} part{'s' if len(refs) > 1 else ''} "
                   f"({_ref_ranges(refs)})" if len(refs) > 1 else f"{refs[0]} {kind}")
    return out


MET, MET_MODEL, NOT_MET, NOT_ASSESSED = ("Met", "Met on the model", "Not met", "Not assessed")


def outcome(check) -> str:
    """Plain-language answer to the only question a reader has: can the design meet this?

    PASS/FAIL/INCOMPLETE are kept in the data because the gates key off them, but they are a
    poor thing to put in front of a person: "INCOMPLETE" says nothing about whether the design
    works. These four say it directly, and keep the distinction that matters -- whether the
    number resting under a "yes" came from a datasheet or from an assumption."""
    if check.meets is None:
        return NOT_ASSESSED
    if not check.meets:
        return NOT_MET
    return MET if check.status == PASS else MET_MODEL


def judge(ok: bool, assumed: bool) -> str:
    """Status for a numeric comparison; an assumed input caps it at INCOMPLETE."""
    if assumed:
        return INCOMPLETE
    return PASS if ok else FAIL


@dataclass(frozen=True)
class Param:
    """A model input with its provenance. ``source`` names the datasheet page,
    measurement, spec file or design file the value came from; an empty source
    means the value is assumed."""
    value: float
    unit: str = ""
    source: str = ""
    name: str = ""

    @property
    def sourced(self) -> bool:
        return bool(self.source)

    def __float__(self) -> float:
        return float(self.value)


def val(x) -> float:
    """Plain number from a ``Param`` or a number."""
    return float(x.value) if isinstance(x, Param) else float(x)


def provenance(params: dict) -> tuple[list[str], list[str]]:
    """Split named inputs into (sources, assumptions) for a ``Check``.
    Plain numbers and unsourced ``Param`` values count as assumptions; ``None``
    entries are skipped."""
    sources, assumed = [], []
    for name, p in params.items():
        if p is None:
            continue
        if isinstance(p, Param) and p.sourced:
            if p.source not in sources:
                sources.append(p.source)
        else:
            assumed.append(name)
    return sources, assumed


def check(name: str, requirement: str, result: str, ok: bool | None, method: str,
          inputs: dict, *, to_complete: str = "", missing_model: str = "", **kw) -> Check:
    """Build a ``Check`` whose status follows from its inputs' provenance.

    ``ok`` None (the method cannot answer) or a ``missing_model`` gives
    INCOMPLETE; so does any assumed input. Otherwise PASS/FAIL from ``ok``.
    """
    sources, assumed = provenance(inputs)
    if missing_model:
        assumed = assumed + [missing_model]
    status = INCOMPLETE if ok is None or assumed else (PASS if ok else FAIL)
    return Check(name, requirement, result, status, method, sources, assumed,
                 to_complete, **kw)


@dataclass
class Report:
    title: str
    design: str
    checks: list[Check] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # (title, image path) pairs not tied to one check; drawn after the tests, paths
    # written relative to the report so the folder can be moved as a whole
    figures: list[tuple[str, str]] = field(default_factory=list)
    summary_figure: str = ""      # the chart of all checks against their limits (set by ``write``)
    # measured data worth tabulating rather than only plotting, as a test report does:
    # [{"title", "columns": [..], "rows": [[..], ..], "note"}]
    tables: list[dict] = field(default_factory=list)
    conditions: list[tuple[str, str]] = field(default_factory=list)   # (parameter, value)

    def add(self, check: Check) -> Check:
        self.checks.append(check)
        return check

    @property
    def verdict(self) -> str:
        states = {c.status for c in self.checks}
        if FAIL in states:
            return FAIL
        if INCOMPLETE in states or not self.checks:
            return INCOMPLETE
        return PASS

    def all_figures(self) -> list[tuple[str, str]]:
        """Every figure once, in report order: the summary chart, each check's, then the rest."""
        out, seen = [], set()
        summary = [(SUMMARY_TITLE, self.summary_figure)] if self.summary_figure else []
        for title, path in summary + [(f["title"], f["path"]) for c in self.checks for f in c.figures] + self.figures:
            if path not in seen:
                seen.add(path)
                out.append((title, path))
        return out

    @property
    def ungraphed(self) -> list[str]:
        """Checks with no graph of their own (the summary chart still shows the numeric ones)."""
        return [c.name for c in self.checks if not c.figures]

    def to_markdown(self) -> str:
        """A test report: what was measured, under what conditions, against which requirement,
        and whether the design meets it.

        Laid out the way a bench test report is: the conditions first, then the measurements
        with their numbers, then an explicit statement of which requirements the design meets
        and which it does not, then the detail. A reader should be able to answer "does this
        work?" from the first page without learning what INCOMPLETE means."""
        def cell(text) -> str:                      # a "|" in a value must not split the row
            return str(text).replace("|", "\\|").replace("\n", " ")

        def margin_of(c) -> str:
            m = c.margin
            return "--" if m is None else f"{m * 100:+.1f}%"

        def summarise(items, cap=6) -> str:
            kinds = condense(items)
            if len(kinds) <= cap:
                return "; ".join(kinds)
            return "; ".join(kinds[:cap]) + f"; and {len(kinds) - cap} more (section 6)"

        def basis(c) -> str:
            n = len(c.assumptions)
            return "datasheet values" if not n else f"{n} assumed input{'s' if n > 1 else ''}"

        groups: dict[str, list] = {k: [] for k in (MET, MET_MODEL, NOT_MET, NOT_ASSESSED)}
        for c in self.checks:
            groups[outcome(c)].append(c)

        lines = [f"# {self.title}", "", f"Design: `{self.design}`  ",
                 f"Date: {date.today()}  ", f"Requirements examined: {len(self.checks)}", "",
                 "*Every number and every figure in this report is computed from a circuit "
                 "model. Nothing here has been measured on hardware, and no result is "
                 "evidence of what a built board will do.*", "",
                 "## 1. Outcome", ""]

        # the headline, in words
        tally = [(k, len(v)) for k, v in groups.items() if v]
        lines += ["| Outcome | Count | Meaning |", "|---|---|---|"]
        meaning = {
            MET: "inside the limit, and every input behind the number is sourced",
            MET_MODEL: "inside the limit, but the number rests on assumed inputs",
            NOT_MET: "outside the limit as modelled",
            NOT_ASSESSED: "no numeric comparison was possible",
        }
        for k, n in tally:
            lines.append(f"| **{k}** | {n} | {meaning[k]} |")
        lines.append("")
        if groups[NOT_MET]:
            lines += ["**Requirements the design does not meet as it stands:** "
                      + "; ".join(f"{c.name} ({margin_of(c)})" for c in groups[NOT_MET]), ""]
        if groups[MET_MODEL]:
            lines += [f"**{len(groups[MET_MODEL])} further requirements are met only on the model.** "
                      "Those results are predictions, not evidence: the inputs behind them are "
                      "assumptions rather than datasheet or measured values. Section 5 lists "
                      "what each one would need.", ""]

        if self.conditions:
            lines += ["## 2. Model and conditions", "", "| Parameter | Value |", "|---|---|"]
            lines += [f"| {cell(k)} | {cell(v)} |" for k, v in self.conditions]
            lines.append("")

        lines += ["## 3. Modelled results", "",
                  "| # | Requirement | Limit | Modelled result | Margin | Outcome | Rests on |",
                  "|---|---|---|---|---|---|---|"]
        for i, c in enumerate(self.checks, 1):
            tag = " *(needs the layout)*" if c.layout else ""
            lines.append(f"| {i} | {cell(c.name)}{tag} | {cell(c.requirement)} | {cell(c.result)} | "
                         f"{margin_of(c)} | **{outcome(c)}** | {basis(c)} |")
        lines.append("")
        shown: dict[str, tuple[int, int]] = {}      # figure path -> (figure number, test number)
        if self.summary_figure:
            lines += [f"![{SUMMARY_TITLE}]({self.summary_figure})", ""]
            shown[self.summary_figure] = (1, 0)

        for t in self.tables:
            lines += [f"### {t.get('title', 'Data')}", ""]
            lines += ["| " + " | ".join(cell(h) for h in t["columns"]) + " |",
                      "|" + "---|" * len(t["columns"])]
            lines += ["| " + " | ".join(cell(v) for v in row) + " |" for row in t["rows"]]
            lines.append("")
            if t.get("note"):
                lines += [t["note"], ""]

        if self.notes:
            lines += ["### Notes", ""] + [f"- {n}" for n in self.notes] + [""]

        lines += ["## 4. Detail by requirement", ""]
        for i, c in enumerate(self.checks, 1):
            lines += [f"### 4.{i} {c.name} — {outcome(c)}", ""]
            verdict = {True: "inside the limit", False: "**outside the limit**",
                       None: "no numeric comparison"}[c.meets]
            for label, text in (("Requirement", c.requirement),
                                ("Result", f"{c.result} ({verdict})"),
                                ("Margin", margin_of(c) if c.margin is not None else ""),
                                ("How this number was computed", c.method),
                                ("Inputs with a source", summarise(c.sources)),
                                ("Inputs assumed", summarise(c.assumptions)),
                                ("What would settle it", c.to_complete),
                                ("What moves the number", c.lever),
                                ("Depends on the layout", "yes" if c.layout else "")):
                if text:
                    lines.append(f"- **{label}:** {text}")
            lines.append("")
            for f in c.figures:
                if f["path"] in shown:
                    n, t_ = shown[f["path"]]
                    lines += [f"Figure {n}" + (f", under 4.{t_}." if t_ else ", above."), ""]
                else:
                    shown[f["path"]] = (len(shown) + 1, i)
                    lines += [f"![{f['title']}]({f['path']})", ""]

        if groups[NOT_MET] or groups[MET_MODEL] or groups[NOT_ASSESSED]:
            lines += ["## 5. What would change these answers", ""]
            for c in groups[NOT_MET]:
                lines.append(f"- **{c.name}** misses by {margin_of(c)}."
                             + (f" {c.lever}" if c.lever else ""))
            for c in groups[NOT_ASSESSED] + groups[MET_MODEL]:
                if c.to_complete:
                    lines.append(f"- **{c.name}**: {c.to_complete}")
            lines.append("")

        prov: dict[str, dict] = {}
        for n, c in enumerate(self.checks, 1):
            for kind in condense(c.sources):
                prov.setdefault(kind, {"p": "sourced", "ids": set()})["ids"].add(n)
            for kind in condense(c.assumptions):
                prov.setdefault(kind, {"p": "assumed", "ids": set()})["ids"].add(n)
        if prov:
            lines += ["## 6. Where every input came from", "",
                      "Section 4 names each requirement's inputs by kind; this is the full list, "
                      "once. An *assumed* input is a number nobody has measured or published for "
                      "this part, so any result resting on one is a prediction.", "",
                      "| Input | Provenance | Requirements using it |", "|---|---|---|"]
            for kind in sorted(prov, key=lambda k: (prov[k]["p"] != "sourced", k.lower())):
                e = prov[kind]
                mark = "sourced" if e["p"] == "sourced" else "**assumed**"
                lines.append(f"| {cell(kind)} | {mark} | {len(e['ids'])} of {len(self.checks)} |")
            lines.append("")

        lines += ["## 7. Limitations", "",
                  "- These are simulated results. Nothing here has been measured on hardware.",
                  "- A requirement marked *Met on the model* is a prediction. It becomes "
                  "evidence only when the inputs under it are sourced and the design is tested.",
                  "- A requirement marked *Not met* misses as modelled; confirm the inputs "
                  "before redesigning around it.", ""]
        if self.ungraphed:
            lines += [f"- No graph of its own: {'; '.join(self.ungraphed)}.", ""]

        rest = [(t, path) for t, path in self.figures if path not in shown]
        if rest:
            lines += ["## 8. Further figures", ""]
            for title, path in rest:
                shown[path] = (len(shown) + 1, 0)
                lines += [f"![{title}]({path})", ""]
        return "\n".join(lines) + "\n"

    def _relative_figures(self, folder: Path) -> None:
        def rel(path) -> str:
            p = Path(path)
            try:
                p = Path(os.path.relpath(p.resolve(), folder.resolve()))
            except ValueError:
                pass                              # another drive: keep as given
            return p.as_posix()

        self.figures = [(title, rel(path)) for title, path in self.figures]
        self.summary_figure = rel(self.summary_figure) if self.summary_figure else ""
        for c in self.checks:
            c.figures = [f | {"path": rel(f["path"])} for f in c.figures]

    @staticmethod
    def default_figures_dir(folder: Path, stem: str) -> Path:
        """See ``project.report_dirs``: ``iteration<N>/sim/figures`` for ``iteration<N>/reports``."""
        from .project import report_dirs
        return report_dirs(folder, stem)[0]

    @staticmethod
    def default_data_dir(folder: Path, stem: str) -> Path:
        """See ``project.report_dirs``: ``iteration<N>/sim/results`` for ``iteration<N>/reports``."""
        from .project import report_dirs
        return report_dirs(folder, stem)[1]

    def to_json(self) -> dict:
        """The checks as data (figure paths absolute), for the optimisation cycle and scripts."""
        def absolute(path) -> str:
            return str(Path(path).resolve())

        return {"title": self.title, "design": self.design, "verdict": self.verdict,
                "checks": [asdict(c) | {"meets": c.meets, "margin": c.margin,
                                        "figures": [f | {"path": absolute(f["path"])} for f in c.figures]}
                           for c in self.checks],
                "notes": self.notes, "summary_figure": absolute(self.summary_figure) if self.summary_figure else "",
                "figures": [{"title": t, "path": absolute(p)} for t, p in self.figures],
                "ungraphed": self.ungraphed}

    def write(self, folder: str | Path, stem: str, documents=("pdf",), figures_dir: str | Path | None = None,
              data_dir: str | Path | None = None) -> tuple[Path, Path]:
        """Write the report as ``<folder>/<stem>.pdf``, the one document people read. ``documents``
        may add "docx" (Word) or "md" (keep the Markdown source); with none, the Markdown is kept.
        The chart of all checks against their limits is drawn into ``figures_dir`` and the checks
        as data go to ``<data_dir>/<stem>.json`` (defaults: ``default_figures_dir``,
        ``default_data_dir``), so the reports folder holds only the documents.
        Returns (the first document, the JSON)."""
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        documents = list(documents) or ["md"]
        from . import document, figures
        fdir = Path(figures_dir) if figures_dir else self.default_figures_dir(folder, stem)
        self.summary_figure = figures.checks_vs_limits(fdir / f"{stem}_checks_vs_limits.png", self.checks) or ""
        self.figures = [(t, p) for t, p in self.figures if t != SUMMARY_TITLE]
        ddir = Path(data_dir) if data_dir else self.default_data_dir(folder, stem)
        ddir.mkdir(parents=True, exist_ok=True)
        js = ddir / f"{stem}.json"
        js.write_text(json.dumps(self.to_json(), indent=2), encoding="utf-8")
        self._relative_figures(folder)
        md = folder / f"{stem}.md"
        md.write_text(self.to_markdown(), encoding="utf-8")
        out = document.render(md, [f for f in documents if f != "md"])
        if "md" in documents:
            out = {"md": str(md)} | out
        else:
            md.unlink()
        return Path(out[documents[0]]), js


SUMMARY_TITLE = "Checks against their limits"
