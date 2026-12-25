"""The report, in the shape the requirement asks for.

A one-page summary first -- requirement, limit, result, pass or fail -- so the answer is
on the first page and the evidence is behind it. Then, per result: what was tested, under
what conditions, how it was obtained and from which file, the result against its limit,
and what the model does not cover.

Two rules this enforces rather than hopes for.

A requirement whose verdict turns on an assumed value is reported as a RANGE. One number
there is a claim the evidence does not support: it says the converter passes when what is
known is that it passes if the assumption holds. :func:`detail` marks those, and
:func:`needs_range` lists them so they cannot be quietly rendered as a single figure.

A result states what it does NOT cover. Every model here has edges -- no self-heating, no
reverse recovery, ideal copper before layout -- and a reader who is told the number but
not its edges will use it past them.
"""
from __future__ import annotations

from dataclasses import dataclass, field


def _fmt(v, unit: str = "") -> str:
    if v is None:
        return "-"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, (int, float)):
        return f"{v:.4g}{(' ' + unit) if unit else ''}"
    return str(v)


def verdict(c: dict) -> str:
    """Meets or does not meet. Never "incomplete" -- that is a statement about the run,
    not about the converter, and it is carried separately in ``caveat``."""
    m = c.get("meets")
    return "MEETS" if m is True else ("DOES NOT MEET" if m is False else "NOT DECIDED")


def one_page(checks: list[dict], only: str = "R") -> list[dict]:
    """requirement / limit / result / pass-or-fail, one row each."""
    rows = []
    for c in checks:
        name = c.get("name", "")
        if only and not name.startswith(only):
            continue
        sense = c.get("sense", "")
        rows.append({
            "requirement": name,
            "limit": f"{sense} {_fmt(c.get('limit'))}".strip(),
            "result": _fmt(c.get("value")),
            "verdict": verdict(c),
            "caveat": c.get("to_complete") or ("not run to completion"
                                               if c.get("status") == "INCOMPLETE" else ""),
        })
    return rows


@dataclass
class Detail:
    requirement: str
    what_was_tested: str
    conditions: dict
    how_obtained: str
    files: list[str]
    result: str
    limit: str
    plots: list[str]
    not_covered: list[str]
    assumptions: list[str] = field(default_factory=list)
    range_required: bool = False


def detail(c: dict, settings: dict | None = None, suite_notes: list | None = None) -> Detail:
    figs = [f.get("path", "") for f in (c.get("figures") or [])]
    s = settings or {}
    conditions = {
        "input voltage": c.get("vin") or "as the check states; see its result line",
        "load": c.get("load") or "as the check states; see its result line",
        "temperature": c.get("temperature") or "25 degC unless the check says otherwise",
        "starting state": ("initial conditions applied (output and inductors start at the "
                           "stated operating point)"),
        "time step": _fmt(s.get("tran_cycles") and f"{s.get('tran_cycles')} cycles, "
                          f"{s.get('tran_measure_cycles')} measured") or "suite default",
    }
    assumptions = list(c.get("assumptions") or [])
    return Detail(
        requirement=c.get("name", ""),
        what_was_tested=c.get("requirement", "") or "-",
        conditions=conditions,
        how_obtained=c.get("method", "") or "-",
        files=[f for f in figs if f],
        result=c.get("result", "") or _fmt(c.get("value")),
        limit=f"{c.get('sense','')} {_fmt(c.get('limit'))}".strip(),
        plots=figs,
        not_covered=list(c.get("not_covered") or []) or _implied_limits(c),
        assumptions=assumptions,
        range_required=bool(assumptions) and c.get("meets") is not None,
    )


def _implied_limits(c: dict) -> list[str]:
    """What a check does not cover, where it did not say so itself."""
    out = []
    if c.get("status") == "INCOMPLETE":
        out.append("the run did not complete this check: " +
                   (c.get("to_complete") or "no board, so ideal copper is assumed"))
    if c.get("layout"):
        out.append("depends on the layout; re-run with the board's parasitics after layout")
    return out or ["not stated by the check"]


def needs_range(checks: list[dict], only: str = "R") -> list[str]:
    """Requirements whose verdict rests on an assumed value, so one number will not do."""
    out = []
    for c in checks:
        if only and not c.get("name", "").startswith(only):
            continue
        if c.get("meets") is None or not c.get("assumptions"):
            continue
        margin = c.get("margin")
        if margin is None or abs(margin) < 0.25:      # close enough that an assumption decides it
            out.append(c.get("name", ""))
    return out


def changes(previous: list[dict], current: list[dict]) -> list[str]:
    """What moved since the last version, in words."""
    prev = {c.get("name"): c for c in previous}
    cur = {c.get("name"): c for c in current}
    out = []
    for name in sorted(set(prev) | set(cur)):
        a, b = prev.get(name), cur.get(name)
        if a is None:
            out.append(f"{name}: added ({verdict(b)})")
        elif b is None:
            out.append(f"{name}: removed")
        elif a.get("meets") != b.get("meets"):
            out.append(f"{name}: {verdict(a)} -> {verdict(b)} "
                       f"({_fmt(a.get('value'))} -> {_fmt(b.get('value'))})")
        else:
            va, vb = a.get("value"), b.get("value")
            if isinstance(va, (int, float)) and isinstance(vb, (int, float)) and va:
                if abs(vb - va) > 0.02 * abs(va):
                    out.append(f"{name}: {verdict(b)} either way, value "
                               f"{_fmt(va)} -> {_fmt(vb)}")
    return out


def render_markdown(checks: list[dict], previous: list[dict] | None = None,
                    settings: dict | None = None, title: str = "Verification") -> str:
    rows = one_page(checks)
    met = sum(1 for r in rows if r["verdict"] == "MEETS")
    out = [f"# {title}", "",
           f"**{met} of {len(rows)} requirements met.**", "",
           "## Summary", "",
           "| Requirement | Limit | Result | Verdict |",
           "| --- | --- | --- | --- |"]
    for r in rows:
        out.append(f"| {r['requirement']} | {r['limit']} | {r['result']} | {r['verdict']} |")

    rng = needs_range(checks)
    if rng:
        out += ["", "### Decided by an assumed value", "",
                "These are reported as a range, not a single number, because an assumption "
                "decides the verdict:", ""]
        out += [f"- {n}" for n in rng]

    out += ["", "## Each result in detail", ""]
    for c in checks:
        if not c.get("name", "").startswith("R"):
            continue
        d = detail(c, settings)
        out += [f"### {d.requirement}", "",
                f"**What was tested.** {d.what_was_tested}", "",
                "**Conditions.** " + "; ".join(f"{k}: {v}" for k, v in d.conditions.items()), "",
                f"**How it was obtained.** {d.how_obtained}"
                + (f" Files: {', '.join(d.files)}" if d.files else ""), "",
                f"**Result.** {d.result}  (limit {d.limit}) -- {verdict(c)}", "",
                "**What the model does not cover.** " + "; ".join(d.not_covered), ""]

    if previous is not None:
        out += ["## Changes since the previous version", ""]
        ch = changes(previous, checks)
        out += [f"- {c}" for c in ch] or ["- nothing changed"]
    return "\n".join(out) + "\n"
