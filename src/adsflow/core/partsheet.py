"""The part-number side: real parts, where each of their values came from, and a check
that the simulation sheet is still describing the same converter.

Two schematics that are meant to be the same circuit drift apart silently. The
simulation sheet carries a number -- 150 nH, 2.57 milliohms, 268 uF -- and the
part-number schematic carries a part, and nothing connects them except whoever typed
both. :func:`cross_check` connects them: it reads the values out of the design and
compares them with what the simulation sheet was built from, and it names every
disagreement rather than returning a verdict.

:func:`source_rows` answers the other half: for every value that matters, which document
it came from and which page. A value with no source is reported as having none rather
than quietly treated as known -- the project has already been burned once by a 2 milliohm
ESR that belonged to no part at all.
"""
from __future__ import annotations

from dataclasses import dataclass

from .simsheet import SheetDesign

# (label, how to read it from the design, how to read it from the sheet, tolerance)
# Tolerance is fractional; it is not zero because the sheet lumps banks that the design
# lists one capacitor at a time, and derating is applied at a particular bias.
CHECKS = [
    ("inductor L",        "L",        "l_h",          0.01),
    ("inductor DCR",      "dcr",      "l_dcr_ohm",    0.01),
    ("high-side RDS(on)", "rds_hs",   "rds_hs_ohm",   0.01),
    ("low-side RDS(on)",  "rds_ls",   "rds_ls_ohm",   0.01),
    ("switching freq",    "fsw",      "fsw",          0.01),
    ("output set-point",  "vout",     "vout",         0.01),
    ("phases",            "phases",   "phases",       0.0),
    ("input bank C",      "cin_c",    "cin_c",        0.05),
    ("input bank ESR",    "cin_esr",  "cin_esr",      0.20),
    ("output bank C",     "cout_c",   "cout_c",       0.05),
    ("output bank ESR",   "cout_esr", "cout_esr",     0.20),
]


@dataclass
class Mismatch:
    what: str
    design: float | None
    sheet: float | None
    tolerance: float

    @property
    def detail(self) -> str:
        if self.design is None:
            return f"{self.what}: the design does not give it"
        if self.sheet is None:
            return f"{self.what}: the simulation sheet does not carry it"
        off = abs(self.sheet - self.design) / abs(self.design) if self.design else float("inf")
        return (f"{self.what}: design {self.design:.6g}, sheet {self.sheet:.6g} "
                f"({off * 100:.1f}% apart, {self.tolerance * 100:.0f}% allowed)")


def _val(p):
    return None if p is None else getattr(p, "value", p)


def design_values(ctx) -> dict:
    """What the real parts say, read through the same accessors the suite uses."""
    out: dict = {}
    try:
        out["L"] = _val(ctx.L)
        out["dcr"] = _val(ctx.pd("inductor", "dcr", "inductor DCR"))
        out["rds_hs"] = _val(ctx.p("ic", "rds_hs"))
        out["rds_ls"] = _val(ctx.p("ic", "rds_ls"))
        out["fsw"] = _val(ctx.p("ic", "fsw"))
        out["vout"] = _val(ctx.pd("operating", "vout", "output voltage"))
        out["phases"] = float(ctx.phases)
    except Exception:
        pass
    # Edge and dead time: take the DATASHEET figures where they exist. edge_s had been
    # sitting at an unsourced 10 ns while TDA21472 p.10 gives t_rise = t_fall = 3.94 ns,
    # and a switch-loss model validated at the wrong edge speed is validated against the
    # wrong physics even when the total happens to match.
    for key, name in (("t_rise", "t_rise"), ("t_fall", "t_fall"), ("t_dead", "t_dead")):
        pr = _val(ctx.p("ic", key))
        if pr:
            out[name] = pr
    for role, vref in (("cin", None), ("cout", None)):
        try:
            v = out.get("vout") or 1.0
            banks = ctx.banks(role, out.get("fsw") and v or v)
            out[f"{role}_c"] = sum(b.c_total for b in banks)
            # parallel ESR of the whole bank, which is what the lumped sheet models
            inv = sum(b.count / b.esr_each_ohm for b in banks if b.esr_each_ohm)
            out[f"{role}_esr"] = (1.0 / inv) if inv else None
        except Exception:
            out[f"{role}_c"] = out[f"{role}_esr"] = None
    return out


def sheet_values(d: SheetDesign) -> dict:
    cin_c, cin_esr, _ = d.cin
    cout_c, cout_esr, _ = d.cout
    return {"l_h": d.l_h, "l_dcr_ohm": d.l_dcr_ohm, "rds_hs_ohm": d.rds_hs_ohm,
            "rds_ls_ohm": d.rds_ls_ohm, "fsw": d.fsw, "vout": d.vout,
            "phases": float(d.phases), "cin_c": cin_c, "cin_esr": cin_esr,
            "cout_c": cout_c, "cout_esr": cout_esr}


def cross_check(d: SheetDesign, ctx) -> list[Mismatch]:
    """Every value the two schematics disagree about. Empty means they agree."""
    dv, sv = design_values(ctx), sheet_values(d)
    bad = []
    for what, dkey, skey, tol in CHECKS:
        a, b = dv.get(dkey), sv.get(skey)
        if a is None or b is None:
            bad.append(Mismatch(what, a, b, tol))
        elif abs(b - a) > tol * abs(a) + 1e-15:
            bad.append(Mismatch(what, a, b, tol))
    return bad


def source_rows(ctx) -> list[dict]:
    """Every part value with the document it came from, or a plain statement that it has none."""
    rows: list[dict] = []

    def add(ref, what, param, mpn=None):
        v = _val(param)
        src = getattr(param, "source", "") if param is not None else ""
        rows.append({"ref": ref, "mpn": mpn or "", "parameter": what,
                     "value": v, "source": src or "NO SOURCE RECORDED",
                     "sourced": bool(src)})

    caps = (ctx.d.get("capacitors") or {})
    for role in ("cin", "cout"):
        for ref in (ctx.refs(role) or []):
            mpn = (caps.get(ref) or {}).get("mpn") or "NO PART NUMBER"
            try:
                add(ref, "capacitance", ctx.value(ref), mpn)
            except Exception:
                add(ref, "capacitance", None, mpn)
            for key in ("esr", "esl"):
                add(ref, key.upper(), ctx.cap_param(ref, key), mpn)
    try:
        add(ctx.refs("inductor"), "inductance", ctx.L)
        add(ctx.refs("inductor"), "DCR", ctx.pd("inductor", "dcr", "inductor DCR"))
    except Exception:
        pass
    for key in ("rds_hs", "rds_ls", "fsw", "vin_abs_max", "sw_abs_max", "sw_abs_min"):
        add(ctx.refs("ic") or "U?", key, ctx.p("ic", key))
    return rows


def unsourced(ctx) -> list[dict]:
    return [r for r in source_rows(ctx) if not r["sourced"]]


def sheet_design_from(ctx, **overrides) -> SheetDesign:
    """Build the simulation sheet's values FROM the real parts.

    Typing them by hand is how the two schematics drift: the first version of the sheet
    was built from plausible-looking defaults and disagreed with the design about six
    values at once, including an input bank that was less than half the real one and an
    ESR thirteen times too large. Reading them through the same accessors the verification
    suite uses means the sheet and the parts cannot disagree unless the design itself does.
    """
    dv = design_values(ctx)
    cin = (dv.get("cin_c"), dv.get("cin_esr"), _bank_esl(ctx, "cin"))
    cout = (dv.get("cout_c"), dv.get("cout_esr"), _bank_esl(ctx, "cout"))
    d = SheetDesign(
        vout=dv.get("vout") or 1.0,
        fsw=dv.get("fsw") or 400e3,
        phases=int(dv.get("phases") or 2),
        l_h=dv.get("L") or 150e-9,
        l_dcr_ohm=dv.get("dcr") or 5e-4,
        rds_hs_ohm=dv.get("rds_hs") or 2.57e-3,
        rds_ls_ohm=dv.get("rds_ls") or 0.88e-3,
        cin=cin, cout=cout,
    )
    edge = dv.get("t_rise") or dv.get("t_fall")
    if edge:
        d.edge_s = edge
    if dv.get("t_dead"):
        d.dead_s = dv["t_dead"]
    for k, v in overrides.items():
        setattr(d, k, v)
    return d


def _bank_esl(ctx, role: str) -> float:
    """Parallel ESL of a bank: n capacitors each with their own, side by side."""
    try:
        inv = sum(b.count / (b.esl_each_h + b.l_mount_h)
                  for b in ctx.banks(role, 1.0) if (b.esl_each_h + b.l_mount_h))
        return 1.0 / inv if inv else 5e-10
    except Exception:
        return 5e-10
