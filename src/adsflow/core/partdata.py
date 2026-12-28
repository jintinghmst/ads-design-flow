"""Manufacturer data for simulation, fetched once per part and kept with its evidence.

A simulation input is only sourced when it names where it came from. This module turns a
part number into sourced values without a human typing them:

1. ``fetch``: find the part's datasheet (the URL given, the JLCPCB/LCSC database by MPN or
   LCSC number, or a PDF already on disk), keep the PDF and its text, page by page, in the
   parts cache, and point at the pages most likely to hold each field the simulation needs.
2. ``record``: the reader (the assistant) submits each value with the page and the line it
   quotes. A value is kept only when the quote appears verbatim on that page and contains
   the number; anything else is rejected with the reason, so a misread never becomes
   evidence.
3. ``fill_inputs`` / ``apply``: copy the recorded values into a project's verification
   inputs (``iteration<N>/sim/inputs/buck_design.json``) for every schematic part whose
   MPN has a record, each with its source "<document>, p.N: '<quote>'".

The cache is keyed by MPN, in the user's data folder (``%APPDATA%/adsflow/parts`` or
``~/.adsflow/parts``; ``ADSFLOW_DATA_DIR`` points it elsewhere, for example at an existing
Konnect cache): a part fetched for one design is ready for the next. A new
datasheet (another hash) is a new document; values recorded from the old one are dropped.

Curves (capacitor DC bias, ESR(f), inductor L(I), core loss) are not read from datasheet
images: a value digitised from a plot cannot be checked against the text. They come from
vendor model files or stay unsourced.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

# field -> (unit, what it is, words to look for)
FIELDS: dict[str, dict[str, tuple[str, str, list[str]]]] = {
    "ic": {
        "fsw": ("Hz", "switching frequency, typ (this variant)", ["switching frequency", "fSW", "ƒSW", "oscillator"]),
        "vref_min": ("V", "feedback reference, min", ["feedback voltage", "VFB", "reference voltage"]),
        "vref_typ": ("V", "feedback reference, typ (fixed-output parts: the output set-point)",
                     ["feedback voltage", "VFB", "reference voltage", "output voltage"]),
        "vref_max": ("V", "feedback reference, max", ["feedback voltage", "VFB", "reference voltage"]),
        "rds_hs": ("ohm", "high-side switch on-resistance, typ (this package)", ["RDS", "on-resistance", "ON-resistance"]),
        "rds_ls": ("ohm", "low-side switch on-resistance, typ (this package)", ["RDS", "on-resistance", "ON-resistance"]),
        "rds_tempco": ("1/K", "on-resistance temperature coefficient", ["temperature coefficient", "RDS"]),
        "i_peak_limit": ("A", "high-side (peak) current limit, max", ["current limit", "ISC", "ILIM", "peak current"]),
        "i_valley_limit": ("A", "low-side (valley) current limit, max", ["low-side current limit", "valley", "ILIMIT"]),
        "t_ss": ("s", "internal soft-start time, typ", ["soft-start", "soft start", "tSS"]),
        "uvlo_on": ("V", "input UVLO rising threshold", ["UVLO", "undervoltage", "rising"]),
        "uvlo_off": ("V", "input UVLO falling threshold", ["UVLO", "undervoltage", "falling"]),
        "t_on_min": ("s", "minimum on-time, typ (this package)", ["minimum on-time", "minimum switch on-time", "tON"]),
        "t_off_min": ("s", "minimum off-time, typ (this package)", ["minimum off-time", "minimum switch off-time", "tOFF"]),
        "t_dead": ("s", "switch dead time", ["dead time", "dead-time"]),
        "vin_abs_max": ("V", "VIN absolute maximum", ["Absolute Maximum", "VIN"]),
        "sw_abs_max": ("V", "SW absolute maximum (transient if stated)", ["Absolute Maximum", "SW"]),
        "sw_abs_min": ("V", "SW absolute minimum (transient if stated)", ["Absolute Maximum", "SW"]),
        "sw_abs_min_duration": ("s", "duration allowed below the SW minimum", ["transient", "ns"]),
        "theta_ja": ("K/W", "junction-to-ambient thermal resistance (state the board)", ["RθJA", "θJA", "junction-to-ambient"]),
        "tj_max": ("°C", "maximum junction temperature", ["junction temperature", "TJ"]),
        "iq": ("A", "quiescent current", ["quiescent", "IQ"]),
        "qg_total": ("C", "total gate charge of both switches", ["gate charge", "Qg"]),
        "t_rise": ("s", "switch-node rise time", ["rise time"]),
        "t_fall": ("s", "switch-node fall time", ["fall time"]),
        "controller": ("text", "control mode: peak_current, voltage_mode or cot", ["current mode", "current-mode",
                                                                                  "constant on-time", "voltage mode"]),
        "light_load_mode": ("text", "light-load mode: pfm or fpwm", ["PFM", "pulse skipping", "forced PWM", "FPWM"]),
    },
    "inductor": {
        "tol": ("", "inductance tolerance (fraction)", ["tolerance", "±"]),
        "dcr": ("ohm", "DC resistance, typ", ["DCR", "DC resistance", "Rdc"]),
        "dcr_max": ("ohm", "DC resistance, max", ["DCR", "DC resistance", "Rdc", "max"]),
        "isat": ("A", "saturation current (quote its definition, e.g. 30 % drop)", ["saturation", "Isat", "Isat"]),
        "irms": ("A", "rated (heating) current (quote its temperature rise)", ["rated current", "Irms", "heat", "temperature rise"]),
        "irms_rise": ("K", "temperature rise that defines Irms", ["temperature rise", "ΔT", "rise"]),
    },
    "capacitor": {
        "esr": ("ohm", "ESR at the switching frequency range", ["ESR", "equivalent series resistance"]),
        "esl": ("H", "ESL", ["ESL", "equivalent series inductance"]),
        "v_rating": ("V", "rated voltage", ["rated voltage", "Rated Voltage", "WV"]),
        "irms_rating": ("A", "ripple-current rating", ["ripple current", "Irms", "allowable"]),
    },
}
ROLES = tuple(FIELDS)
# plausible magnitude per SI unit: catches a value entered in the wrong unit (0.4 for 400 kHz),
# which the power-of-ten quote match alone would accept
RANGES = {"Hz": (1e3, 1e8), "V": (1e-2, 2e3), "ohm": (1e-5, 1e3), "A": (1e-9, 500), "s": (1e-12, 10),
          "K/W": (0.1, 1e3), "°C": (-60, 300), "H": (1e-12, 0.1), "C": (1e-12, 1e-5), "": (1e-4, 1),
          "1/K": (1e-5, 0.05), "K": (1, 200), "F": (1e-15, 1)}
TEXT_FIELDS = {"controller": ("peak_current", "voltage_mode", "cot"), "light_load_mode": ("pfm", "fpwm")}
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def data_root() -> Path:
    if os.environ.get("ADSFLOW_DATA_DIR"):
        return Path(os.environ["ADSFLOW_DATA_DIR"])
    base = os.environ.get("APPDATA")
    return Path(base) / "adsflow" if base else Path.home() / ".adsflow"


def cache_root() -> Path:
    return Path(os.environ.get("ADSFLOW_PARTS_DIR") or data_root() / "parts")


def _safe(mpn: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", mpn.strip())


def part_dir(mpn: str) -> Path:
    return cache_root() / _safe(mpn)


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


# ── locate and download ────────────────────────────────────────────────────

def lookup(mpn: str | None = None, lcsc: str | None = None, db: Path | None = None) -> dict | None:
    """The JLCPCB/LCSC database row for an LCSC number or an exact MPN (datasheet URL,
    manufacturer, description), or None."""
    db = Path(db or os.environ.get("ADSFLOW_JLCPCB_DB") or data_root() / "jlcpcb.db")
    if not db.is_file():
        return None
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        cols = "LCSC, MFR_Part, Manufacturer, Description, Datasheet, Package"
        row = None
        if lcsc:
            row = con.execute(f"select {cols} from components where LCSC = ?", (lcsc,)).fetchone()
        if row is None and mpn:
            row = con.execute(f"select {cols} from components where MFR_Part = ? order by Stock desc",
                              (mpn,)).fetchone()
    finally:
        con.close()
    if row is None:
        return None
    return dict(zip(("lcsc", "mpn", "manufacturer", "description", "datasheet", "package"), row))


def download(url: str, dest: Path, timeout: float = 60) -> Path:
    """Download ``url`` to ``dest``; refuse anything that is not a PDF (distributor pages often
    answer a datasheet link with an HTML stub)."""
    seen = set()
    for _ in range(4):
        seen.add(url)
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/pdf,*/*"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
        if data.startswith(b"%PDF"):
            break
        # distributors answer some datasheet links with a script redirect or a viewer page that
        # embeds the real file: follow the first PDF link not tried yet
        head = data[:20000].decode("utf-8", "replace")
        links = re.findall(r"location\.href\s*=\s*['\"]([^'\"]+)['\"]", head) + \
            re.findall(r"https?://[^\"'\s<>]+?\.pdf(?:\?[^\"'\s<>]*)?", head)
        nxt = next((urllib.parse.urljoin(url, u) for u in links if urllib.parse.urljoin(url, u) not in seen), None)
        if not nxt:
            break
        url = nxt
    if not data.startswith(b"%PDF"):
        raise ValueError(f"{url} did not return a PDF ({len(data)} bytes, starts {data[:40]!r}); download the "
                         "datasheet another way and pass it as pdf_path")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return dest


def manufacturer_urls(mpn: str, manufacturer: str) -> list[str]:
    """The manufacturer's own (English) datasheet links that can be derived from a part
    number, tried before a distributor's copy (which may be a translation)."""
    m = (manufacturer or "").lower()
    if "texas instruments" in m or m == "ti":
        family = re.match(r"[A-Z]+\d+", mpn.upper())
        return [f"https://www.ti.com/lit/ds/symlink/{family.group().lower()}.pdf"] if family else []
    return []


def _language(pages: list[str]) -> str:
    """'en', or 'zh' / 'ja' / 'ko' when CJK text dominates the first pages."""
    t = "".join(pages[:3])
    cjk = sum(1 for ch in t if "぀" <= ch <= "ヿ" or "一" <= ch <= "鿿" or "가" <= ch <= "힯")
    if cjk < 0.02 * max(len(t), 1):
        return "en"
    if any("぀" <= ch <= "ヿ" for ch in t):
        return "ja"
    return "ko" if any("가" <= ch <= "힯" for ch in t) else "zh"


def _pages(pdf: Path) -> list[str]:
    import fitz
    with fitz.open(pdf) as doc:
        return [p.get_text() for p in doc]


_DOC_ID = [re.compile(r"\b([A-Z]{4,6}\d{1,4}[A-Z]?)\s*[–-]\s*[A-Z]+\s+\d{4}"),          # TI: SNVSAW1E – FEBRUARY 2018
           re.compile(r"\b(DS\d{4,6}\s+Rev\.?\s*[\d.-]+)", re.I),                          # Diodes: DS41326 Rev. 3-2
           re.compile(r"\bRev(?:ision)?\.?\s*:?\s*([A-Z0-9][A-Z0-9.\-]{0,6})\b")]


def _doc_id(pages: list[str]) -> str:
    head = "\n".join(pages[:3])
    for rx in _DOC_ID:
        m = rx.search(head)
        if m:
            return m.group(1).strip()
    return ""


def _norm(text: str) -> str:
    """Whitespace collapsed, dashes and minus unified, µ written one way: quotes are compared
    in this form, so a line break or an en dash in the PDF does not fail a true quote."""
    t = text.replace("–", "-").replace("—", "-").replace("−", "-").replace("µ", "μ")
    t = t.replace(" ", " ").replace(" ", " ")
    return re.sub(r"\s+", " ", t).strip()


def _snippet(page: str, word: str, width: int = 110) -> str:
    n = _norm(page)
    i = n.lower().find(word.lower())
    return n[max(0, i - width // 3): i + width] if i >= 0 else ""


def candidates(pages: list[str], role: str, per_field: int = 3) -> dict:
    """For each field of ``role``: the pages that mention its words most, with a snippet."""
    out = {}
    low = [_norm(p).lower() for p in pages]
    for field, (unit, what, words) in FIELDS[role].items():
        scored = []
        for i, p in enumerate(low):
            hits = sum(p.count(w.lower()) for w in words)
            if hits:
                scored.append((hits, i))
        scored.sort(key=lambda x: (-x[0], x[1]))
        pick = [i for _, i in scored[:per_field]]
        snip = next((s for i in pick for w in words if (s := _snippet(pages[i], w))), "")
        out[field] = {"unit": unit, "what": what, "pages": [i + 1 for i in pick], "snippet": snip}
    return out


def fetch(mpn: str, role: str, lcsc: str | None = None, url: str | None = None, pdf_path: str | None = None,
          refresh: bool = False) -> dict:
    """Get the datasheet of ``mpn`` into the cache and say where each ``role`` field likely is.
    Returns the cache paths (``text`` is the page-tagged text to read), the document id, the
    candidate pages per field, and what is already recorded."""
    if role not in FIELDS:
        raise ValueError(f"role must be one of {ROLES}")
    d = part_dir(mpn)
    meta = _load(d / "part.json")
    pdf = d / "datasheet.pdf"
    found = lookup(mpn, lcsc)
    if pdf_path:
        src = Path(pdf_path)
        data = src.read_bytes()
        if not data.startswith(b"%PDF"):
            raise ValueError(f"{src} is not a PDF")
        d.mkdir(parents=True, exist_ok=True)
        pdf.write_bytes(data)
        origin = f"file {src.name}"
    elif pdf.is_file() and not refresh:
        origin = meta.get("document", {}).get("origin", "cache")
    else:
        # the given URL; else the manufacturer's own English datasheet; else the distributor's copy
        tries = [url] if url else (manufacturer_urls(mpn, (found or {}).get("manufacturer", ""))
                                   + [(found or {}).get("datasheet")])
        tries = [u for u in tries if u]
        if not tries:
            raise ValueError(f"no datasheet URL for {mpn}: give url, lcsc, or pdf_path")
        errors = []
        for u in tries:
            try:
                download(u, pdf)
                origin = u
                break
            except Exception as e:
                errors.append(f"{u}: {e}")
        else:
            raise ValueError("no PDF from: " + " | ".join(errors))
    sha = hashlib.sha256(pdf.read_bytes()).hexdigest()
    pages = _pages(pdf)
    text = d / "datasheet.txt"
    text.write_text("\n".join(f"=== page {i + 1} ===\n{p}" for i, p in enumerate(pages)), encoding="utf-8")
    old = meta.get("document", {})
    if old.get("sha256") and old["sha256"] != sha:
        meta["fields"] = {}                       # a different document: its values were not read from this one
    meta.update({"mpn": mpn, "role": role,
                 "manufacturer": meta.get("manufacturer") or (found or {}).get("manufacturer", ""),
                 "lcsc": lcsc or meta.get("lcsc") or (found or {}).get("lcsc", ""),
                 "document": {"sha256": sha, "doc_id": _doc_id(pages), "pages": len(pages), "origin": origin,
                              "language": _language(pages), "fetched": str(date.today())}})
    meta.setdefault("fields", {})
    _save(d / "part.json", meta)
    have = set(meta["fields"])
    out = {"mpn": mpn, "role": role, "pdf": str(pdf), "text": str(text), "pages": len(pages),
           "document": meta["document"], "manufacturer": meta["manufacturer"],
           "recorded": sorted(have), "missing": [f for f in FIELDS[role] if f not in have],
           "candidates": {k: v for k, v in candidates(pages, role).items() if k not in have},
           "next": "read the candidate pages in `text`, then call action=record with each value, its page "
                   "and the exact line it comes from (for the right variant and package)"}
    if meta["document"]["language"] != "en":
        out["warning"] = (f"the datasheet is in '{meta['document']['language']}', not English: find the "
                          "manufacturer's English edition (url or pdf_path, refresh=true) so the quoted "
                          "evidence can be read by the reviewer")
    return out


# ── record ─────────────────────────────────────────────────────────────────

_NUM = re.compile(r"[-+]?\d+(?:[.,]\d+)?(?:[eE][-+]?\d+)?")


def _number_in(quote: str, value: float, rel: float = 0.005) -> bool:
    """True when a number in ``quote`` equals ``value`` up to a power of ten (units and SI
    prefixes: 95 mOhm = 0.095 ohm, 20 % = 0.2)."""
    if value == 0:
        return any(float(m.group().replace(",", ".")) == 0 for m in _NUM.finditer(quote))
    for m in _NUM.finditer(quote):
        try:
            q = abs(float(m.group().replace(",", ".")))
        except ValueError:
            continue
        if q == 0:
            continue
        k = round(math.log10(abs(value) / q))
        if abs(q * 10 ** k - abs(value)) <= rel * abs(value):
            return True
    return False


def record(mpn: str, values: list[dict]) -> dict:
    """Keep each value whose ``quote`` is verbatim on its ``page`` of the cached datasheet and
    contains the number. ``values``: [{field, value, page, quote, note?}], value in the field's
    SI unit (or one of the allowed words for a text field)."""
    d = part_dir(mpn)
    meta = _load(d / "part.json")
    if not meta.get("document"):
        raise ValueError(f"{mpn}: fetch the datasheet first")
    pages = (d / "datasheet.txt").read_text(encoding="utf-8").split("=== page ")[1:]
    pages = [p.split("===\n", 1)[1] if "===\n" in p else p for p in pages]
    role = meta["role"]
    doc = meta["document"]
    label = " ".join(x for x in (meta.get("manufacturer"), mpn, "datasheet", doc.get("doc_id")) if x)
    accepted, rejected = [], []
    for v in values:
        field, page, quote = v.get("field"), v.get("page"), str(v.get("quote", ""))
        why = ""
        if field not in FIELDS[role]:
            why = f"not a {role} field"
        elif not isinstance(page, int) or not 1 <= page <= len(pages):
            why = f"page must be 1..{len(pages)}"
        elif len(_norm(quote)) < 4 or _norm(quote) not in _norm(pages[page - 1]):
            why = f"quote not found verbatim on page {page}"
        elif field in TEXT_FIELDS:
            if v.get("value") not in TEXT_FIELDS[field]:
                why = f"value must be one of {TEXT_FIELDS[field]}"
        else:
            try:
                x = float(v.get("value"))
            except (TypeError, ValueError):
                why = "value must be a number"
            else:
                lo, hi = RANGES.get(FIELDS[role][field][0], (-math.inf, math.inf))
                if not _number_in(_norm(quote), x):
                    why = f"the quote does not contain {x:g} (up to a power of ten)"
                elif not lo <= abs(x) <= hi:
                    why = (f"{x:g} {FIELDS[role][field][0]} is outside {lo:g}..{hi:g}: give the value in "
                           f"{FIELDS[role][field][0] or 'a fraction'} (SI units)")
        if why:
            rejected.append({"field": field, "reason": why})
            continue
        unit = FIELDS[role][field][0]
        meta["fields"][field] = {"value": v["value"] if field in TEXT_FIELDS else float(v["value"]),
                                 "unit": "" if unit == "text" else unit, "page": page,
                                 "quote": _norm(quote), "note": v.get("note", ""),
                                 "source": f"{label}, p.{page}: \"{_norm(quote)[:140]}\""
                                           + (f" ({v['note']})" if v.get("note") else "")}
        accepted.append(field)
    _save(d / "part.json", meta)
    return {"mpn": mpn, "accepted": accepted, "rejected": rejected,
            "missing": [f for f in FIELDS[role] if f not in meta["fields"]]}


def part(mpn: str) -> dict:
    """The cached record of ``mpn`` (empty when never fetched)."""
    return _load(part_dir(mpn) / "part.json")


def record_pinout(mpn: str, pins: list[dict], hand: bool = False) -> dict:
    """Declare every pin of ``mpn``: [{number, name, group, page, quote, note?}], the
    groups those of ``pinout.GROUPS``. A pin is kept only with a quote found verbatim on
    its page of the cached datasheet that names the pin -- by its number, by a range
    holding it, or as the exposed pad -- and carries its name; ``hand=True`` declares
    without a datasheet, and the record says so. All or nothing: a symbol drawn from
    half a declaration is wrong in the half it lacks."""
    from . import pinout as po
    d = part_dir(mpn)
    meta = _load(d / "part.json")
    text = d / "datasheet.txt"
    pages: list[str] = []
    if text.is_file():
        pages = text.read_text(encoding="utf-8").split("=== page ")[1:]
        pages = [p.split("===\n", 1)[1] if "===\n" in p else p for p in pages]
    if not hand and not pages:
        raise ValueError(f"{mpn}: fetch the datasheet first, or declare with hand=true")
    doc = meta.get("document") or {}
    label = " ".join(x for x in (meta.get("manufacturer"), mpn, "datasheet", doc.get("doc_id")) if x)
    kept, rejected = [], []
    for v in pins:
        number, name = str(v.get("number", "")).strip(), str(v.get("name", "")).strip()
        group = str(v.get("group", "")).strip()
        page, quote = v.get("page"), _norm(str(v.get("quote", "")))
        why = ""
        if not number or not name:
            why = "number and name are required"
        elif group not in po.GROUPS:
            why = f"group must be one of {list(po.GROUPS)}"
        elif not hand:
            if not isinstance(page, int) or not 1 <= page <= len(pages):
                why = f"page must be 1..{len(pages)}"
            elif len(quote) < 3 or quote not in _norm(pages[page - 1]):
                why = f"quote not found verbatim on page {page}"
            elif not po.pin_in_quote(quote, number):
                why = f"the quote does not name pin {number}"
            elif name.lower() not in quote.lower():
                why = f"the quote does not contain the name {name}"
        if why:
            rejected.append({"number": number, "name": name, "reason": why})
            continue
        kept.append(po.Pin(number, name, group, None if hand else page, "" if hand else quote,
                           str(v.get("note", ""))))
    decl = po.Pinout(mpn, kept, "declared by hand, not quoted from a datasheet" if hand else label,
                     not hand)
    faults = po.check(decl)
    if rejected or faults:
        return {"mpn": mpn, "recorded": False, "rejected": rejected, "faults": faults}
    meta.setdefault("mpn", mpn)
    meta.setdefault("fields", {})
    meta["pinout"] = po.as_record(decl)
    _save(d / "part.json", meta)
    return {"mpn": mpn, "recorded": True, "pins": len(kept), "sourced": not hand,
            "sides": {k: [f"{q.number} {q.name}" for q in v] for k, v in po.sides(decl).items()}}


def pinout(mpn: str):
    """The declared pinout of ``mpn`` (a ``pinout.Pinout``), or None."""
    from . import pinout as po
    return po.load(part(mpn), mpn)


# ── into a project's verification inputs ───────────────────────────────────

# ── vendor model files ─────────────────────────────────────────────────────
# Manufacturers publish what their datasheets leave out (ESR(f), ESL) as SPICE equivalent
# circuits. The user downloads a vendor's library once, accepting its terms, into
# <data>/vendor/<vendor>/; it is read there and never copied into a project or the repo.

def vendor_root() -> Path:
    return Path(os.environ.get("ADSFLOW_VENDOR_DIR") or data_root() / "vendor")


def _murata_static(mpn: str):
    """(zip path, member, netlist text) of the Murata static MLCC netlist for ``mpn``, or None.
    Murata names the model by the part number without its packaging letter."""
    import zipfile
    base = mpn.strip().upper()
    for z in sorted((vendor_root() / "murata").glob("*/*.zip")):
        with zipfile.ZipFile(z) as zf:
            for key in (base, base[:-1]):
                hit = next((n for n in zf.namelist() if n.upper().endswith(f"/{key}.MOD")), None)
                if hit:
                    text = zf.read(hit).decode("utf-8", "replace")
                    if "ENCRYPTED" not in text.upper():
                        return z, hit, text
    return None


_SI = {"t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3, "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15}


def _spice_value(s: str) -> float:
    m = re.fullmatch(r"([-+]?\d*\.?\d+(?:e[-+]?\d+)?)(meg|[tgkmunpf])?[a-z]*", s.lower())
    if not m:
        raise ValueError(f"not a SPICE value: {s}")
    return float(m.group(1)) * _SI.get(m.group(2) or "", 1.0)


def netlist_impedance(text: str, freqs) -> "np.ndarray":
    """Impedance between the two ports of a passive R/L/C subcircuit (its first two pins),
    by nodal analysis at each frequency."""
    import numpy as np
    sub = re.search(r"\.subckt\s+\S+\s+(\S+)\s+(\S+)", text, re.I)
    if not sub:
        raise ValueError("no .SUBCKT line")
    p1, p2 = sub.group(1).lower(), sub.group(2).lower()
    elems = []
    for line in text.splitlines():
        tok = line.split()
        if len(tok) >= 4 and tok[0][0].upper() in "RLC" and not line.lstrip().startswith("*"):
            elems.append((tok[0][0].upper(), tok[1].lower(), tok[2].lower(), _spice_value(tok[3])))
    if not elems:
        raise ValueError("no R, L or C elements")
    nodes = sorted({n for _, a, b, _ in elems for n in (a, b)} - {p2})
    idx = {n: i for i, n in enumerate(nodes)}
    out = []
    for f in np.atleast_1d(freqs):
        w = 2j * np.pi * f
        Y = np.zeros((len(nodes), len(nodes)), complex)
        for kind, a, b, v in elems:
            y = 1 / v if kind == "R" else (1 / (w * v) if kind == "L" else w * v)
            for n1, n2 in ((a, b), (b, a)):
                if n1 in idx:
                    Y[idx[n1], idx[n1]] += y
                    if n2 in idx:
                        Y[idx[n1], idx[n2]] -= y
        I = np.zeros(len(nodes), complex)
        I[idx[p1]] = 1.0
        out.append(np.linalg.solve(Y, I)[idx[p1]])
    return np.array(out)


ESR_FREQS = (1e5, 2e5, 4e5, 1e6, 2e6, 5e6)


def model(mpn: str) -> dict:
    """Find ``mpn`` in the vendor libraries in the user's data folder and record what its
    model says: ESR at ``ESR_FREQS``, ESL (from the self-resonance and the low-frequency
    capacitance) and that capacitance (0 V bias). Kept under ``models`` in the parts cache,
    apart from the datasheet fields, each with the model file as its source."""
    import numpy as np
    found = _murata_static(mpn)
    if found is None:
        raise ValueError(f"no plain-text vendor model for {mpn} under {vendor_root()} "
                         "(download the vendor's static library there first; encrypted models cannot be read)")
    zpath, member, text = found
    gen = re.search(r"Data Generated on\s*(.+)", text)
    cond = "; ".join(c.strip() for c in re.findall(r"\*\s+((?:Temperature|DC Bias Voltage)\s*=\s*[^\n]+)", text))
    label = (f"Murata static SPICE model {Path(member).name} ({zpath.name}"
             + (f", generated {gen.group(1).strip()}" if gen else "") + (f"; {cond}" if cond else "") + ")")
    f = np.logspace(2, 9.5, 1500)
    z = netlist_impedance(text, f)
    c0 = float(-1 / (2 * np.pi * f[0] * z[0].imag))
    i_srf = int(np.argmin(np.abs(z)))
    srf = float(f[i_srf])
    esl = 1 / ((2 * np.pi * srf) ** 2 * c0)
    esr_pts = [[fx, float(netlist_impedance(text, [fx])[0].real)] for fx in ESR_FREQS]
    d = part_dir(mpn)
    meta = _load(d / "part.json")
    meta.setdefault("mpn", mpn)
    meta.setdefault("role", "capacitor")
    meta["models"] = {
        "file": f"{zpath.name}:{member}", "sha256": hashlib.sha256(zpath.read_bytes()).hexdigest(),
        "c0": {"value": c0, "unit": "F", "source": f"{label}: C at {f[0]:g} Hz"},
        "srf": {"value": srf, "unit": "Hz", "source": f"{label}: minimum |Z|"},
        "esl": {"value": float(esl), "unit": "H",
                "source": f"{label}: ESL = 1/((2π·SRF)²·C), SRF {srf / 1e6:.2f} MHz"},
        "esr_vs_f": {"points": esr_pts, "unit": "ohm", "source": f"{label}: Re(Z)"}}
    _save(d / "part.json", meta)
    return {"mpn": mpn, "model": meta["models"]["file"], "c0_uF": c0 * 1e6, "srf_MHz": srf / 1e6,
            "esl_nH": esl * 1e9, "esr_mohm": {f"{fx / 1e3:g} kHz": r * 1e3 for fx, r in esr_pts}}


def _model_entries(rec: dict, fsw: float | None) -> dict:
    """ESR at the project's switching frequency and ESL from a recorded vendor model."""
    m = rec.get("models") or {}
    out = {}
    if m.get("esl"):
        out["esl"] = {"value": m["esl"]["value"], "unit": "H", "source": m["esl"]["source"]}
    pts = (m.get("esr_vs_f") or {}).get("points")
    if pts and fsw:
        import numpy as np
        fs, rs = zip(*pts)
        r = float(np.exp(np.interp(np.log(fsw), np.log(fs), np.log(rs))))
        out["esr"] = {"value": r, "unit": "ohm",
                      "source": f"{m['esr_vs_f']['source']} at fSW {fsw / 1e3:g} kHz (interpolated in log-log)"}
    return out


def _entry(f: dict) -> dict:
    return {"value": f["value"], "unit": f["unit"], "source": f["source"]}


def fill_inputs(doc: dict, components, overwrite: bool = False) -> dict:
    """Fill ``doc`` (a buck_design.json) from the cache for every component with an MPN field:
    the IC (``refs.ic``) into ``ic``, the inductor into ``inductor``, each capacitor into
    ``capacitors[ref]``. An entry already sourced is kept unless ``overwrite``.
    ``components``: {ref: object with .fields}. Returns {ref: [fields filled]}."""
    refs = doc.get("refs") or {}
    filled = {}

    def put(section: dict, key: str, f: dict, ref: str):
        cur = section.get(key)
        sourced = isinstance(cur, dict) and cur.get("value") is not None and cur.get("source")
        if key in TEXT_FIELDS:
            if overwrite or not section.get(key):
                section[key] = f["value"]
                filled.setdefault(ref, []).append(key)
            return
        if overwrite or not sourced:
            section[key] = _entry(f)
            filled.setdefault(ref, []).append(key)

    fsw = ((doc.get("ic") or {}).get("fsw") or {}).get("value")
    for ref, comp in components.items():
        mpn = (getattr(comp, "fields", {}) or {}).get("MPN")
        rec = part(mpn) if mpn else {}
        if not rec.get("fields") and not rec.get("models"):
            continue
        if ref == refs.get("ic") and rec["role"] == "ic":
            section = doc.setdefault("ic", {})
            section.setdefault("mpn", mpn)
        elif ref == refs.get("inductor") and rec["role"] == "inductor":
            section = doc.setdefault("inductor", {})
            section.setdefault("mpn", mpn)
        elif rec["role"] == "capacitor" and ref in (refs.get("cin") or []) + (refs.get("cout") or []):
            section = doc.setdefault("capacitors", {}).setdefault(ref, {})
            section["mpn"] = section.get("mpn") or mpn
        else:
            continue
        # a vendor model gives ESR at the switching frequency, which a single datasheet ESR
        # (often at 100 kHz, max) does not: the model's values take precedence
        values = dict(rec.get("fields") or {}) | _model_entries(rec, fsw)
        for key, f in values.items():
            put(section, key, f, ref)
    return filled


def project_parts(project: str | Path) -> dict:
    """{ref: {mpn, role cached, fields recorded, fields missing}} for the project's schematic."""
    from ..backend.api import open_backend
    backend = open_backend(project)
    if not backend.has_schematic():
        raise ValueError(f"no schematic in {project}")
    out = {}
    for ref, c in backend.components().items():
        mpn = (c.fields or {}).get("MPN")
        if not mpn:
            continue
        rec = part(mpn)
        role = rec.get("role")
        out[ref] = {"mpn": mpn, "cached": bool(rec.get("document")), "role": role,
                    "recorded": sorted(rec.get("fields", {})),
                    "missing": [f for f in FIELDS.get(role, {}) if f not in rec.get("fields", {})],
                    "pinout": bool(rec.get("pinout"))}
    return out
