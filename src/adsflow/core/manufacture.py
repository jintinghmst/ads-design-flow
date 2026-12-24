"""Manufacturing outputs: the bill of materials, and (stage 6) fabrication artwork.

The rule this module is written to, taken from Konnect's manufacturing skill: *a successful
call is not by itself proof of a complete, current, upload-ready package*. Every function
here returns what it actually wrote -- file, size, row counts -- and names what would make
the result unusable rather than reporting a bare success. A caller that wants to claim a
package is ready has to read those fields.

What that means in practice:

- a part with no manufacturer part number is counted and listed, not silently dropped;
- the written file is stat'd after writing, and an empty one is an error, not a success;
- nothing here checks that the parts are orderable, in stock, or correct for the design.
  That is the reviewer's job and the fabricator's, and this module does not pretend to it.
"""
from __future__ import annotations

import csv
import datetime as _dt
from pathlib import Path

# The columns a fabricator's assembly service generally wants, in the order they are
# usually asked for. ``Comment`` is the value because that is what most importers read.
DEFAULT_FIELDS = ("Comment", "Designator", "Quantity", "Footprint", "MPN", "Manufacturer")

# Fields that carry a part's identity. Two components group onto one BOM line only when all
# of these agree: same part number, same value, same footprint.
IDENTITY = ("MPN", "Comment", "Footprint")


def _row(ref: str, comp) -> dict:
    """One schematic component as BOM fields. ``comp`` is whatever ``read_schematic``
    returns for it: an object with ``.fields`` and ``.value``, or the dict form."""
    get = (lambda k, d=None: getattr(comp, k, d)) if not isinstance(comp, dict) else comp.get
    fields = get("fields") or {}
    return {"Designator": ref,
            "Comment": (get("value") or "").strip(),
            "Footprint": (get("model") or "").strip(),
            "MPN": (fields.get("MPN") or "").strip(),
            "Manufacturer": (fields.get("Manufacturer") or "").strip(),
            "Note": (fields.get("Note") or "").strip()}


def _refkey(ref: str):
    """Sort R10 after R9, not between R1 and R2."""
    head = ref.rstrip("0123456789")
    tail = ref[len(head):]
    return head, int(tail) if tail else 0


def bom_rows(components: dict, group: bool = True) -> tuple[list[dict], dict]:
    """BOM lines from ``{ref: component}``, plus what a caller needs to judge them.

    Grouped lines carry every designator that shares a part identity, enumerated rather
    than compressed into ranges -- a fabricator's importer reads designators literally and
    a range it does not understand becomes a missing part.
    """
    rows = [_row(r, c) for r, c in components.items()]
    no_mpn = sorted((r["Designator"] for r in rows if not r["MPN"]), key=_refkey)
    placeholder = sorted((r["Designator"] for r in rows
                          if r["MPN"].upper().startswith(("TBD", "DNP", "XXX"))), key=_refkey)
    if not group:
        out = sorted(rows, key=lambda r: _refkey(r["Designator"]))
        for r in out:
            r["Quantity"] = 1
        return out, {"components": len(rows), "lines": len(out),
                     "without_mpn": no_mpn, "placeholder_mpn": placeholder}
    lines: dict[tuple, dict] = {}
    for r in rows:
        key = tuple(r[k] for k in IDENTITY)
        line = lines.setdefault(key, dict(r, Designator=[], Quantity=0))
        line["Designator"].append(r["Designator"])
        line["Quantity"] += 1
    out = []
    for line in lines.values():
        line["Designator"] = ", ".join(sorted(line["Designator"], key=_refkey))
        out.append(line)
    out.sort(key=lambda r: _refkey(r["Designator"].split(",")[0]))
    return out, {"components": len(rows), "lines": len(out),
                 "without_mpn": no_mpn, "placeholder_mpn": placeholder}


def write_bom(components: dict, path: str | Path, fields=DEFAULT_FIELDS,
              group: bool = True, design_name: str = "") -> dict:
    """Write the BOM and report what is in it.

    ``without_mpn`` and ``placeholder_mpn`` are the fields that decide whether the result is
    usable: a line with no part number cannot be ordered, and one whose part number is a
    placeholder is worse, because it looks orderable.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows, counts = bom_rows(components, group=group)
    cols = list(fields)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    size = path.stat().st_size
    if size == 0 or not rows:                       # an empty file is a failure, not a result
        raise ValueError(f"the BOM at {path} came out empty ({len(rows)} lines, {size} bytes)")
    ready = not counts["without_mpn"] and not counts["placeholder_mpn"]
    return {"bom": str(path), "bytes": size, "fields": cols, "grouped": group,
            "design": design_name, "written": _dt.datetime.now().isoformat(timespec="seconds"),
            **counts,
            # Deliberately not called "success". It says only that every line carries a part
            # number that is not a placeholder -- not that the parts are right, orderable or
            # in stock.
            "every_line_has_a_part_number": ready,
            "note": ("every line carries a non-placeholder part number; that is not a check "
                     "that the parts are correct, available, or accepted by any assembler"
                     if ready else
                     "NOT READY to order: see without_mpn and placeholder_mpn")}
