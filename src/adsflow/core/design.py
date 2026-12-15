"""Design records and the gates between the stages of a design.

A PCB design runs through stages, and the user decides at two gates (the
``ads-design-flow`` skill). The schematic is simulated before any layout work, so a
design problem is fixed while it is still cheap:

    1. specification          requirements, test conditions, pass criteria     -> user accepts
    2. parts + schematic      parts chosen for the specification (draft record), schematic drawn
    3. schematic simulation   the standard suite on the schematic (ideal copper); no FAIL may remain
       schematic review       parts + schematic + simulation results + open items -> user accepts
    4. layout
    5. post-layout verification   the suite again with the board's parasitics; a FAIL sends the
                                  design back to the layout
    6. manufacture            on the user's explicit yes

Each record is rendered as a PDF for people to read (Word on request); its JSON, the source
of truth the tools read, is kept apart in ``records/``:

    design/01_specification.pdf      design/records/01_specification.json
    design/02_part_selection.pdf     design/records/02_part_selection.json
    design/03_schematic_review.pdf   design/records/03_schematic_review.json

Rules the functions enforce, so the gates hold whatever the assistant does:

- A record is written as a *draft*. Only ``approve`` makes it *accepted*, and it needs the
  name of the approver and their statement.
- Changing an accepted record starts a new draft revision; approval does not carry over.
- The part selection can be written only against an accepted specification, and every
  requirement it cites must exist there. It is accepted together with the schematic review.
- The schematic review can be accepted only when the simulation it records has no FAIL and
  the schematic and results are unchanged since it was written. Its acceptance accepts the
  part selection and the listed open items (INCOMPLETE checks).
- Revising the specification reopens the part selection and the review built on it.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

from . import document
from .project import Folders

DRAFT, ACCEPTED = "draft", "accepted"
SPEC, PARTS, REVIEW = "specification", "part_selection", "schematic_review"
STEMS = {SPEC: "01_specification", PARTS: "02_part_selection", REVIEW: "03_schematic_review"}
ORIGINS = ("user", "assumed", "standard", "datasheet")     # who set a requirement's limit


@dataclass
class Requirement:
    id: str                   # "R-01"
    category: str             # "Output ripple"
    parameter: str            # what is measured: "Vout peak-to-peak ripple"
    condition: str            # test condition: "Vin 9-36 V, Iout 0-5 A, 20 MHz bandwidth"
    criterion: str            # proposed pass criterion: "<= 50 mVpp"
    origin: str = "assumed"   # user / assumed (proposed by the assistant) / standard: ... / datasheet: ...
    rationale: str = ""       # why this limit
    verification: str = ""    # simulation (tool or script) and bench test that will check it


@dataclass
class PartChoice:
    role: str                 # "Buck converter IC", "Output inductor"
    part: str                 # manufacturer part number
    reasons: list[str]        # why this part, each reason tied to a requirement or constraint
    requirements: list[str]   # ids of the requirements it serves
    manufacturer: str = ""
    key_values: str = ""      # "4.7 uH, Isat 10 A, DCR 9 mOhm" with the datasheet as source
    alternatives: list[str] = field(default_factory=list)   # "TPS54560: rejected because ..."
    datasheet: str = ""       # document number / URL
    sourcing: str = ""        # "LCSC C12345, basic part, 3k in stock (date)"
    references: str = ""      # planned designators, "U1" or "C10-C13"
    risks: str = ""           # open points to settle before or during the schematic


def _check_origin(r: Requirement) -> None:
    head = r.origin.split(":", 1)[0].strip().lower()
    if head not in ORIGINS:
        raise ValueError(f"{r.id}: origin must be one of {list(ORIGINS)} (standard/datasheet as "
                         f"'standard: <document>'), not {r.origin!r}")


def _path(project: str | Path, kind: str, suffix: str = ".json") -> Path:
    folder = Folders(Path(project)).design
    return (folder / "records" if suffix == ".json" else folder) / f"{STEMS[kind]}{suffix}"


def load(project: str | Path, kind: str) -> dict | None:
    for p in (_path(project, kind), Folders(Path(project)).design / f"{STEMS[kind]}.json"):   # then the old place
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
    return None


def _cell(text) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ") or "–"


def _header(rec: dict, heading: str) -> list[str]:
    status = rec["status"]
    if status == ACCEPTED:
        a = rec["approvals"][-1]
        state = f"**ACCEPTED** by {a['by']} on {a['date']}"
    else:
        state = "**DRAFT, awaiting the user's approval**"
    return [f"# {rec['title']}: {heading}", "", f"Project: `{rec['project']}`  ",
            f"Revision {rec['revision']}, {rec['date']}  ", f"Status: {state}", ""]


def _footer(rec: dict, ask: str) -> list[str]:
    lines = []
    if rec.get("notes"):
        lines += ["## Notes", ""] + [f"- {n}" for n in rec["notes"]] + [""]
    lines += ["## Revision history", "", "| Rev | Date | Change |", "|---|---|---|"]
    lines += [f"| {h['revision']} | {h['date']} | {_cell(h['change'])} |" for h in rec["history"]]
    lines += ["", "## Approval", ""]
    if rec["approvals"]:
        lines += ["| Rev | Date | By | Statement |", "|---|---|---|---|"]
        lines += [f"| {a['revision']} | {a['date']} | {_cell(a['by'])} | {_cell(a['statement'])} |"
                  for a in rec["approvals"]]
        lines.append("")
    if rec["status"] != ACCEPTED:
        lines.append(ask)
    return lines


def spec_markdown(rec: dict) -> str:
    lines = _header(rec, "Design Specification")
    if rec.get("brief"):
        lines += ["## Design brief", "", rec["brief"], ""]
    lines += ["## Requirements and test criteria", "",
              "Origin: **user** = given by the user; **assumed** = proposed by the assistant, the user "
              "accepts or changes it; **standard** / **datasheet** = taken from the named document.", "",
              "| ID | Category | Parameter | Test condition | Pass criterion | Origin |",
              "|---|---|---|---|---|---|"]
    for r in rec["requirements"]:
        lines.append(f"| {r['id']} | {_cell(r['category'])} | {_cell(r['parameter'])} | {_cell(r['condition'])} | "
                     f"**{_cell(r['criterion'])}** | {_cell(r['origin'])} |")
    lines += ["", "## Verification plan and rationale", "",
              "| ID | Verification (simulation, bench) | Rationale |", "|---|---|---|"]
    for r in rec["requirements"]:
        lines.append(f"| {r['id']} | {_cell(r['verification'])} | {_cell(r['rationale'])} |")
    lines.append("")
    lines += _footer(rec, "To continue, the user accepts this specification as it stands, or lists requirements "
                          "to add, change or remove; a change produces the next revision.")
    return "\n".join(lines) + "\n"


def parts_markdown(rec: dict, spec: dict) -> str:
    lines = _header(rec, "Part Selection")
    lines += [f"Based on specification revision {rec['spec_revision']}.", ""]
    lines += ["## Selected parts", "", "| Role | Part | Manufacturer | Key values | Serves |", "|---|---|---|---|---|"]
    for p in rec["parts"]:
        lines.append(f"| {_cell(p['role'])} | {_cell(p['part'])} | {_cell(p['manufacturer'])} | "
                     f"{_cell(p['key_values'])} | {_cell(', '.join(p['requirements']))} |")
    lines += ["", "## Reasons for each choice", ""]
    for p in rec["parts"]:
        lines += [f"### {p['role']}: {p['part']}" + (f" ({p['references']})" if p.get("references") else ""), ""]
        lines += [f"- {r}" for r in p["reasons"]]
        for label, key in (("Alternatives considered", "alternatives"), ("Datasheet", "datasheet"),
                           ("Sourcing", "sourcing"), ("Risks and open points", "risks")):
            v = p.get(key)
            if isinstance(v, list):
                v = "; ".join(v)
            if v:
                lines.append(f"- **{label}:** {v}")
        lines.append("")
    lines += ["## Requirement coverage", "", "| ID | Category | Addressed by |", "|---|---|---|"]
    by = {r["id"]: [p["role"] for p in rec["parts"] if r["id"] in p["requirements"]] for r in spec["requirements"]}
    for r in spec["requirements"]:
        lines.append(f"| {r['id']} | {_cell(r['category'])} | "
                     f"{_cell(', '.join(by[r['id']]) or 'not by a part choice (layout or verification)')} |")
    lines.append("")
    lines += _footer(rec, "This selection is accepted together with the schematic review (after the schematic has "
                          "been drawn and simulated). The user may name parts to change at any time; a change "
                          "produces the next revision.")
    return "\n".join(lines) + "\n"


def _render(project: str | Path, kind: str, rec: dict, documents) -> dict:
    js, md = _path(project, kind), _path(project, kind, ".md")
    js.parent.mkdir(parents=True, exist_ok=True)
    js.write_text(json.dumps(rec, indent=2), encoding="utf-8")
    old = Folders(Path(project)).design / js.name                      # retire a record from the old place
    if old.is_file():
        old.unlink()
    text = (spec_markdown(rec) if kind == SPEC else parts_markdown(rec, load(project, SPEC)) if kind == PARTS
            else review_markdown(rec))
    md.write_text(text, encoding="utf-8")
    out = {"json": str(js)} | document.render(md, [d for d in documents if d != "md"])
    if "md" in documents:
        out["markdown"] = str(md)
    else:
        md.unlink()
    return out


def _content(rec: dict, keys) -> dict:
    return {k: rec.get(k) for k in keys}


def _revise(old: dict | None, new: dict, keys, change: str) -> dict:
    """Keep the old revision when nothing changed; otherwise the next draft revision."""
    today = str(date.today())
    if old and _content(old, keys) == _content(new, keys):
        return old
    rev = old["revision"] + 1 if old else 1
    history = (old["history"] if old else []) + [{"revision": rev, "date": today,
                                                  "change": change or ("first issue" if rev == 1 else "revised")}]
    return new | {"revision": rev, "date": today, "status": DRAFT, "history": history,
                  "approvals": old["approvals"] if old else []}


SPEC_KEYS = ("title", "brief", "requirements", "notes")
PARTS_KEYS = ("title", "parts", "notes", "spec_revision")


def write_spec(project: str | Path, title: str, requirements: list[Requirement], brief: str = "",
               notes: list[str] | None = None, change: str = "", documents=("pdf",)) -> dict:
    ids = [r.id for r in requirements]
    if not requirements:
        raise ValueError("a specification needs at least one requirement")
    if len(set(ids)) != len(ids):
        raise ValueError(f"requirement ids must be unique: {ids}")
    for r in requirements:
        _check_origin(r)
        if not (r.condition.strip() and r.criterion.strip()):
            raise ValueError(f"{r.id}: every requirement needs a test condition and a pass criterion")
    old = load(project, SPEC)
    rec = _revise(old, {"kind": SPEC, "project": str(Path(project)), "title": title, "brief": brief,
                        "requirements": [asdict(r) for r in requirements], "notes": list(notes or [])},
                  SPEC_KEYS, change)
    out = _render(project, SPEC, rec, documents)
    parts = load(project, PARTS)
    if parts and parts["spec_revision"] != rec["revision"] and parts["status"] == ACCEPTED:
        parts["status"] = DRAFT
        parts["history"].append({"revision": parts["revision"], "date": str(date.today()),
                                 "change": f"specification revised to revision {rec['revision']}; "
                                           f"re-check the parts against it"})
        _render(project, PARTS, parts, documents)
        out["part_selection_reopened"] = True
    return out | {"revision": rec["revision"], "status": rec["status"]}


def write_parts(project: str | Path, title: str, parts: list[PartChoice], notes: list[str] | None = None,
                change: str = "", documents=("pdf",)) -> dict:
    spec = load(project, SPEC)
    if not spec or spec["status"] != ACCEPTED:
        raise ValueError("the specification must be accepted by the user before parts are selected "
                         "(design/records/01_specification.json)")
    if not parts:
        raise ValueError("a part selection needs at least one part")
    known = {r["id"] for r in spec["requirements"]}
    for p in parts:
        if not p.reasons:
            raise ValueError(f"{p.role} ({p.part}): give the reasons for choosing it")
        unknown = sorted(set(p.requirements) - known)
        if unknown:
            raise ValueError(f"{p.role} ({p.part}) cites requirements not in the specification: {unknown}")
    old = load(project, PARTS)
    rec = _revise(old, {"kind": PARTS, "project": str(Path(project)), "title": title,
                        "spec_revision": spec["revision"], "parts": [asdict(p) for p in parts],
                        "notes": list(notes or [])}, PARTS_KEYS, change)
    out = _render(project, PARTS, rec, documents)
    uncovered = [r["id"] for r in spec["requirements"] if not any(r["id"] in p.requirements for p in parts)]
    return out | {"revision": rec["revision"], "status": rec["status"], "requirements_not_cited": uncovered}


# ── stage 3: the schematic review ─────────────────────────────────────────

RESULTS = "buck_verification.json"


def _sha(path) -> str | None:
    import hashlib
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12] if path and Path(path).is_file() else None


def _backend(project):
    from ..backend.api import open_backend
    return open_backend(project)


def _schematic(project) -> str | None:
    """The fingerprint of the project's schematic as the backend sees it (None: not drawn yet)."""
    b = _backend(project)
    return b.schematic_fingerprint() if b.has_schematic() else None


def _schematic_name(project) -> str:
    from ..backend.api import config
    c = config(project)
    return ":".join(x for x in (c.get("library"), c.get("cell")) if x) or "schematic"


def _board_laid_out(project) -> bool:
    return _backend(project).board_laid_out()


def verification_runs(project) -> list[dict]:
    """Every standard-suite result in the project, oldest iteration first: {iteration, json,
    stage ("schematic" before layout, "layout" with the board's parasitics), the schematic hash it
    ran on (None for results written before the suite recorded it), counts, failed check names}."""
    out = []
    for n in Folders.iterations(project):
        js = Folders(Path(project), n).results / RESULTS
        if not js.is_file():
            continue
        data = json.loads(js.read_text(encoding="utf-8"))
        suite = data.get("suite") or {}
        notes = " ".join(data.get("notes") or [])
        stage = suite.get("stage") or ("schematic" if "No board yet" in notes or "Pre-layout" in notes else "layout")
        checks = data.get("checks") or []
        out.append({"iteration": n, "json": str(js), "sha256": _sha(js), "stage": stage,
                    "schematic_sha256": suite.get("schematic_fingerprint") or suite.get("schematic_sha256"),
                    "fails": [c["name"] for c in checks if c["status"] == "FAIL"],
                    "counts": {k: sum(c["status"] == k for c in checks) for k in ("PASS", "FAIL", "INCOMPLETE")},
                    "checks": checks})
    return out


def _current(run: dict, project) -> bool:
    """The run verified the schematic as it is now (results without a fingerprint never do)."""
    return bool(run["schematic_sha256"]) and run["schematic_sha256"] == _schematic(project)


def review_markdown(rec: dict) -> str:
    lines = _header(rec, "Schematic Review")
    lines += [f"Specification revision {rec['spec_revision']}, part selection revision {rec['parts_revision']}, "
              f"schematic `{rec['schematic']}` (fingerprint {rec['schematic_sha256']}), simulation results of "
              f"iteration {rec['iteration']} ({rec['stage']} stage).", "",
              "Accepting this review accepts the part selection, the schematic, and the open items listed "
              "below; the layout may then start.", "",
              f"**Simulation: {rec['counts']['PASS']} PASS, {rec['counts']['FAIL']} FAIL, "
              f"{rec['counts']['INCOMPLETE']} INCOMPLETE.**", ""]
    if rec["fails"]:
        lines += ["## FAIL: must be fixed before layout", "", "| Check | Result |", "|---|---|"]
        lines += [f"| {_cell(c['name'])} | {_cell(c['result'])} |" for c in rec["fails"]]
        lines += ["", "This review cannot be accepted until the parts or schematic are changed and a "
                      "new simulation shows no FAIL.", ""]
    lines += ["## Checks", "", "| Check | Status | Result |", "|---|---|---|"]
    lines += [f"| {_cell(c['name'])} | {c['status']} | {_cell(c['result'][:160])} |" for c in rec["checks"]]
    lines += ["", "## Open items (INCOMPLETE): accepted with this review", "",
              "| Check | What would decide it |", "|---|---|"]
    lines += [f"| {_cell(c['name'])} | {_cell(c['needs'])} |" for c in rec["open_items"]] or ["| – | – |"]
    lines += ["", "## Re-checked after layout", "",
              "Layout-dependent checks, re-run with the board's parasitics in the post-layout verification:", ""]
    lines += [f"- {c}" for c in rec["after_layout"]] or ["- none"]
    lines.append("")
    lines += _footer(rec, "To continue to layout, the user accepts this review (and with it the part selection "
                          "and the open items), or asks for changes to the parts or schematic.")
    return "\n".join(lines) + "\n"


REVIEW_KEYS = ("spec_revision", "parts_revision", "schematic_sha256", "results_sha256")


def write_review(project: str | Path, iteration: int | None = None, documents=("pdf",)) -> dict:
    """Write the schematic review from the latest standard-suite results (or those of
    ``iteration``): the gate between the schematic and the layout."""
    spec, parts = load(project, SPEC), load(project, PARTS)
    if not spec or spec["status"] != ACCEPTED:
        raise ValueError("the specification must be accepted first")
    if not parts or parts["spec_revision"] != spec["revision"]:
        raise ValueError("write the part selection for the current specification revision first")
    sch = _schematic(project)
    if sch is None:
        raise ValueError("draw the schematic first")
    runs = verification_runs(project)
    if iteration is not None:
        runs = [r for r in runs if r["iteration"] == int(iteration)]
    if not runs:
        raise ValueError("simulate the schematic first (verify)")
    run = runs[-1]
    if not _current(run, project):
        raise ValueError(f"the simulation in iteration {run['iteration']} predates the current schematic: "
                         f"re-run verify")
    checks = run["checks"]
    after = [c["name"] for c in checks if c.get("layout") or "decided after layout" in (c.get("to_complete") or "")]
    open_items = [{"name": c["name"],
                   "needs": c.get("to_complete") or ("unsourced: " + "; ".join(c.get("assumptions") or []))}
                  for c in checks if c["status"] == "INCOMPLETE" and c["name"] not in after]
    old = load(project, REVIEW)
    rec = _revise(old, {"kind": REVIEW, "project": str(Path(project)), "title": spec["title"],
                        "spec_revision": spec["revision"], "parts_revision": parts["revision"],
                        "schematic": _schematic_name(project), "schematic_sha256": sch, "results": run["json"],
                        "results_sha256": run["sha256"], "iteration": run["iteration"], "stage": run["stage"],
                        "counts": run["counts"],
                        "fails": [{"name": c["name"], "result": c["result"]} for c in checks if c["status"] == "FAIL"],
                        "checks": [{"name": c["name"], "status": c["status"], "result": c["result"]} for c in checks],
                        "open_items": open_items, "after_layout": after}, REVIEW_KEYS,
                  f"simulation iteration {run['iteration']}")
    out = _render(project, REVIEW, rec, documents)
    return out | {"revision": rec["revision"], "status": rec["status"], "fails": [f["name"] for f in rec["fails"]],
                  "open_items": len(open_items), "after_layout": after}


def _review_stale(project, rec: dict) -> str:
    """Why a review no longer matches the design ('' when it does)."""
    spec, parts = load(project, SPEC), load(project, PARTS)
    if not spec or rec["spec_revision"] != spec["revision"]:
        return "the specification was revised"
    if not parts or rec["parts_revision"] != parts["revision"]:
        return "the part selection was revised"
    if rec["schematic_sha256"] != _schematic(project):
        return "the schematic changed"
    if rec["results_sha256"] != _sha(rec["results"]):
        return "the simulation results changed"
    return ""


def approve(project: str | Path, kind: str, approved_by: str, statement: str, documents=("pdf",)) -> dict:
    """Record the user's acceptance of the current revision of a record."""
    if kind not in STEMS:
        raise ValueError(f"record must be one of {list(STEMS)}")
    if not approved_by.strip() or not statement.strip():
        raise ValueError("approval needs the approver and their statement (the user's own words)")
    rec = load(project, kind)
    if rec is None:
        raise ValueError(f"no {kind} has been written yet")
    if kind == PARTS:
        spec = load(project, SPEC)
        if not spec or spec["status"] != ACCEPTED or spec["revision"] != rec["spec_revision"]:
            raise ValueError("the part selection was written against specification revision "
                             f"{rec['spec_revision']}, which is not the accepted current one; rewrite it first")
    if kind == REVIEW:
        if rec["fails"]:
            raise ValueError("the schematic simulation has FAIL checks: " + ", ".join(f["name"] for f in rec["fails"])
                             + "; change the parts or schematic, re-simulate and rewrite the review")
        why = _review_stale(project, rec)
        if why:
            raise ValueError(f"{why} since the review was written: re-simulate and rewrite it")
    if rec["status"] == ACCEPTED:
        return {"status": ACCEPTED, "revision": rec["revision"], "already": True}
    rec["status"] = ACCEPTED
    rec["approvals"].append({"revision": rec["revision"], "date": str(date.today()), "by": approved_by,
                             "statement": statement})
    out = _render(project, kind, rec, documents) | {"status": ACCEPTED, "revision": rec["revision"]}
    if kind == REVIEW:                              # the review accepts the parts it was written on
        parts = load(project, PARTS)
        if parts["status"] != ACCEPTED:
            parts["status"] = ACCEPTED
            parts["approvals"].append({"revision": parts["revision"], "date": str(date.today()), "by": approved_by,
                                       "statement": f"{statement} (with schematic review revision {rec['revision']})"})
            _render(project, PARTS, parts, documents)
        out["part_selection"] = ACCEPTED
    return out


def status(project: str | Path) -> dict:
    """Where the design stands, its stage, and the next step the gates allow."""
    spec, parts, review = load(project, SPEC), load(project, PARTS), load(project, REVIEW)

    def brief(r):
        return None if r is None else {"revision": r["revision"], "status": r["status"],
                                       "json": str(_path(project, r["kind"]))}

    runs = verification_runs(project)
    pre = [r for r in runs if r["stage"] == "schematic"]
    post = [r for r in runs if r["stage"] == "layout"]
    stage = 1
    if spec is None:
        nxt = "write the specification (stage 1), then wait for the user to accept it"
    elif spec["status"] != ACCEPTED:
        nxt = "the specification is a draft: wait for the user to accept it or change it"
    elif parts is not None and parts["spec_revision"] != spec["revision"]:
        stage = 2
        nxt = (f"the part selection is based on specification revision {parts['spec_revision']}, now "
               f"{spec['revision']}: revise the parts and the schematic (stage 2)")
    elif parts is None or _schematic(project) is None:
        stage = 2
        nxt = "select the parts (draft part selection) and draw the schematic (stage 2)"
    elif review is None or review["status"] != ACCEPTED or _review_stale(project, review):
        stage = 3
        latest = runs[-1] if runs else None             # a run with the board's parasitics also counts
        if latest is None or not _current(latest, project):
            nxt = "simulate the schematic with verify (stage 3)"
        elif latest["fails"]:
            nxt = ("the schematic simulation FAILs " + ", ".join(latest["fails"])
                   + ": change the parts or schematic and re-simulate (stage 3); layout is blocked")
        elif review is None or _review_stale(project, review):
            nxt = ("write the schematic review (write_schematic_review), then wait for the user to accept it"
                   + (f" ({_review_stale(project, review)} since the last review)" if review else ""))
        else:
            nxt = ("the schematic review is a draft: wait for the user to accept it (with its open items) "
                   "or ask for changes")
    elif not _board_laid_out(project):
        stage, nxt = 4, "schematic review accepted: the layout may start (stage 4)"
    else:
        stage = 5
        latest = post[-1] if post else None
        if latest is None or not _current(latest, project) or (pre and latest["iteration"] < pre[-1]["iteration"]):
            nxt = ("run the post-layout verification: verify with the board's parasitics in a new "
                   "iteration (stage 5)")
        elif latest["fails"]:
            nxt = ("the post-layout verification FAILs " + ", ".join(latest["fails"])
                   + ": fix the layout (ads-layout skill) and re-verify")
        else:
            stage, nxt = 6, "verified after layout: manufacturing outputs may be prepared on the user's explicit yes"
    return {"stage": stage, "specification": brief(spec), "part_selection": brief(parts),
            "schematic_review": brief(review), "next": nxt,
            "verification": [{k: r[k] for k in ("iteration", "stage", "counts", "fails")} for r in runs]}


STAGE_WORK = {2: "parts and the schematic", 4: "layout"}


def require_stage(project: str | Path, stage: int) -> dict:
    """Refuse work the gates do not allow yet: the schematic (stage 2) needs an accepted
    specification, the layout (stage 4) an accepted schematic review on the current schematic."""
    s = status(project)
    if s["stage"] < stage:
        raise PermissionError(f"{STAGE_WORK.get(stage, f'stage {stage} work')} is not allowed yet "
                              f"(design at stage {s['stage']}): {s['next']}")
    return s
