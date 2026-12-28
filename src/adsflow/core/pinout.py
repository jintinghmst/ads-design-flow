"""A declared pinout: every pin of an IC with its datasheet name and its function, and
the symbol drawn from it.

ADS has no symbol for a multiphase controller or a DrMOS power stage, so the backend
generates one. The first generator put the pins on alternating sides by pin number, two
units apart: a 15-pin power stage came out sixteen units tall and five wide, with VIN,
SW and PGND scattered along both edges and every part hanging on one side. A symbol a
reader can use groups the pins by what they do -- the power input on the left, the
switch node on the right, the grounds along the bottom -- which the pin numbers do not
say. So the pinout is declared: each pin's number, its name and its group, quoted from
the datasheet page it comes from and kept in the parts cache by MPN, the same way the
electrical values are (``partdata.record_pinout``).

Every pin of the datasheet is declared and drawn, connected or not. A symbol that shows
only the pins the schematic uses hides the pins it does not: five of a power stage's six
VIN pins left open, a controller's unused current-sense inputs the datasheet says to
short to ground. Those are errors a reviewer finds on a drawing that shows every pin and
nobody finds on one that does not.

:func:`symbol_plan` lays the symbol out from the declaration, in numbers only; the ADS
worker draws exactly that plan, and :func:`symbol_faults` reads the pins back off the
sheet and says where the drawing departs from it. The plan is the intent; the check is
the drawing, as everywhere else in this project.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field

# group -> (side of the body, order on that side). On a side the groups come in this
# order and within a group by pin number, so VIN is the first pin on the left, SW the
# first on the right, and the two sit level: the rail passes straight through.
GROUPS: dict[str, tuple[str, int]] = {
    "vin": ("left", 0), "supply": ("left", 1), "in": ("left", 2),
    "sw": ("right", 0), "boot": ("right", 1), "out": ("right", 2),
    "gnd": ("bottom", 0), "nc": ("bottom", 1),
}
SIDES = ("left", "right", "bottom")
PITCH = 1.0            # between pins on a side: the pitch of a hand-drawn symbol
ROOM = 2.0             # under a pin whose row carries parts on the sheet (see _rows)
LEAD = 1.0             # from the body's edge to the pin
TEXT_H = 0.32          # pin names, inside the body
NUM_H = 0.25           # pin numbers, outside, beside the lead
TITLE_H = 0.45
CHAR_W = 0.62          # a character's width as a fraction of the text height (FG_STICK)
GRID = 0.25            # every pin on the ADS grid, so wires meet it squarely
EDGE = 0.75            # from the first pin row to the body's top, and the last to its bottom
PAD_WORDS = re.compile(r"\b(pad|ep|exposed)\b", re.I)


@dataclass
class Pin:
    number: str
    name: str
    group: str
    page: int | None = None
    quote: str = ""
    note: str = ""


@dataclass
class Pinout:
    mpn: str
    pins: list[Pin]
    source: str = ""           # where it came from, for the record
    sourced: bool = False      # quoted from the datasheet, as opposed to declared by hand

    def by_number(self) -> dict[str, Pin]:
        return {p.number: p for p in self.pins}


def load(rec: dict, mpn: str = "") -> Pinout | None:
    """The pinout kept in a cache record (``part.json``), or None where there is none."""
    po = (rec or {}).get("pinout")
    if not po or not po.get("pins"):
        return None
    pins = [Pin(str(p["number"]), str(p["name"]), str(p["group"]), p.get("page"),
                p.get("quote", ""), p.get("note", "")) for p in po["pins"]]
    return Pinout(mpn or rec.get("mpn", ""), pins, po.get("source", ""), bool(po.get("sourced")))


def as_record(p: Pinout) -> dict:
    return {"pins": [{"number": q.number, "name": q.name, "group": q.group, "page": q.page,
                      "quote": q.quote, "note": q.note} for q in p.pins],
            "source": p.source, "sourced": p.sourced, "digest": digest(p)}


def digest(p: Pinout) -> str:
    """What the symbol depends on: numbers, names and groups, in a fixed order."""
    key = sorted((q.number, q.name, q.group) for q in p.pins)
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16]


def check(p: Pinout, connected: list[str] | None = None) -> list[str]:
    """Everything wrong with a declaration: a pin named twice, a group that is not one,
    a pin the schematic connects that the declaration does not have. The last is the one
    that matters: a symbol drawn from a declaration missing a connected pin would drop
    that pin's net without a word."""
    bad = []
    seen: set[str] = set()
    for q in p.pins:
        if not q.number or not q.name:
            bad.append(f"a pin needs a number and a name: {q}")
        if q.number in seen:
            bad.append(f"pin {q.number} is declared twice")
        seen.add(q.number)
        if q.group not in GROUPS:
            bad.append(f"pin {q.number} {q.name}: group {q.group!r} is not one of {list(GROUPS)}")
    for n in sorted(connected or [], key=lambda s: (not s.isdigit(), int(s) if s.isdigit() else s)):
        if str(n) not in seen:
            bad.append(f"the schematic connects pin {n}, which the pinout does not declare")
    return bad


def _order(pins: list[Pin]) -> list[Pin]:
    return sorted(pins, key=lambda q: (GROUPS[q.group][1],
                                       not q.number.isdigit(),
                                       int(q.number) if q.number.isdigit() else q.number))


def sides(p: Pinout) -> dict[str, list[Pin]]:
    """The pins of each side, in drawing order."""
    out: dict[str, list[Pin]] = {s: [] for s in SIDES}
    for q in p.pins:
        out[GROUPS[q.group][0]].append(q)
    return {s: _order(v) for s, v in out.items()}


def rail_pins(p: Pinout, connected: list[str] | None = None) -> tuple[str | None, str | None]:
    """(vin, sw): the pin of each group the rail is drawn through -- the first connected
    one, which is also the first on its side, so the rail meets the symbol at its top."""
    s = sides(p)
    conn = set(connected) if connected is not None else None

    def first(group):
        for q in _order([q for q in p.pins if q.group == group]):
            if conn is None or q.number in conn:
                return q.number
        return None
    return first("vin"), first("sw")


def unconnected(p: Pinout, connected: list[str]) -> list[Pin]:
    """The declared pins the schematic leaves open, NC excepted: open power pins and
    open inputs the datasheet says to tie are what a reviewer looks for."""
    conn = set(connected)
    return [q for q in _order(p.pins) if q.number not in conn and q.group != "nc"]


def _snap_up(v: float, grid: float = GRID) -> float:
    return math.ceil(v / grid - 1e-9) * grid


def _rows(pins: list[Pin], roomy: set[str]) -> list[float]:
    """The height of each pin of a side, from y = 0 down: PITCH apart, and ROOM below a
    pin that carries parts on the sheet. A part hanging upright from a pin's row is a
    unit tall and its far end wants a stub or a ground symbol under that, so the next
    row down must be two units away; a pin that carries nothing needs no such room, and
    a symbol that gave every pin that room would be twice the height of a hand-drawn
    one. Which pins carry parts is the sheet's business, so the caller says."""
    ys, y = [], 0.0
    for q in pins:
        ys.append(y)
        y -= ROOM if q.number in roomy else PITCH
    return ys


def symbol_plan(p: Pinout, title: str | None = None, roomy=()) -> dict:
    """Where everything on the symbol goes, in schematic units, the origin at the first
    pin row's height on the body's centre line.

    Left and right pins run down their sides from y = 0, PITCH apart (ROOM under a pin
    named in ``roomy``, see _rows); the body is wide enough for the longest left and
    right names not to meet; bottom pins run along the bottom edge at PITCH, centred. A
    run of pins with one name (six VINs, ten PGNDs) is named once per run on the bottom,
    where a name per pin would not fit, and per pin on the sides, where it does. Pin
    numbers sit outside the body beside each lead. The term names ADS keeps are made
    unique per pin (``VIN_25``) because a symbol's pins with one name are one net; the
    text drawn is the datasheet's name.
    """
    roomy = {str(r) for r in roomy}
    s = sides(p)
    left, right, bottom = s["left"], s["right"], s["bottom"]
    ly, ry = _rows(left, roomy), _rows(right, roomy)
    ll = max((len(q.name) for q in left), default=0)
    lr = max((len(q.name) for q in right), default=0)
    half_w = ((ll + lr) * TEXT_H * CHAR_W + 1.2) / 2
    if bottom:
        half_w = max(half_w, (len(bottom) - 1) * PITCH / 2 + EDGE)
    half_w = _snap_up(max(1.5, half_w))
    top = EDGE
    bot = min(ly + ry + [0.0]) - EDGE
    pins = []
    names_seen: dict[str, int] = {}

    def term(q: Pin) -> str:
        # the name ADS keeps for the pin: letters, digits and underscores only (ADS
        # refuses a net called TOUT/FLT), unique per pin where the datasheet repeats a
        # name. The text drawn beside the pin is the datasheet's name as written.
        safe = re.sub(r"[^A-Za-z0-9_]", "_", q.name) or f"P{q.number}"
        if sum(1 for r in p.pins if r.name == q.name) > 1 or safe in names_seen:
            safe = f"{safe}_{q.number}"
        names_seen[safe] = 1
        return safe

    for q, y in zip(left, ly):
        pins.append({"number": q.number, "name": q.name, "group": q.group, "side": "left",
                     "term": term(q), "x": -(half_w + LEAD), "y": y,
                     "lead": [[-(half_w + LEAD), y], [-half_w, y]],
                     "name_at": [-half_w + 0.2, y], "name_align": "CENTER_LEFT", "show_name": True,
                     "number_at": [-(half_w + LEAD / 2), y + 0.08], "number_align": "LOWER_CENTER"})
    for q, y in zip(right, ry):
        pins.append({"number": q.number, "name": q.name, "group": q.group, "side": "right",
                     "term": term(q), "x": half_w + LEAD, "y": y,
                     "lead": [[half_w + LEAD, y], [half_w, y]],
                     "name_at": [half_w - 0.2, y], "name_align": "CENTER_RIGHT", "show_name": True,
                     "number_at": [half_w + LEAD / 2, y + 0.08], "number_align": "LOWER_CENTER"})
    x0 = -(len(bottom) - 1) * PITCH / 2
    i = 0
    while i < len(bottom):
        j = i
        while j + 1 < len(bottom) and bottom[j + 1].name == bottom[i].name:
            j += 1                                    # the run of this name
        for k in range(i, j + 1):
            q = bottom[k]
            x = x0 + k * PITCH
            pins.append({"number": q.number, "name": q.name, "group": q.group, "side": "bottom",
                         "term": term(q), "x": x, "y": bot - LEAD,
                         "lead": [[x, bot - LEAD], [x, bot]],
                         "name_at": [x0 + (i + j) / 2 * PITCH, bot + 0.2], "name_align": "LOWER_CENTER",
                         "show_name": k == i,
                         "number_at": [x + 0.08, bot - LEAD / 2], "number_align": "CENTER_LEFT"})
        i = j + 1
    return {"title": title or p.mpn, "body": [-half_w, bot, half_w, top],
            "title_at": [0.0, top + 0.35], "text_h": TEXT_H, "num_h": NUM_H, "title_h": TITLE_H,
            "pins": pins, "digest": digest(p)}


def plan_pins(plan: dict) -> dict[str, tuple[float, float]]:
    """{number: (x, y)} of a plan: the geometry the worker's probe should read back."""
    return {q["number"]: (q["x"], q["y"]) for q in plan["pins"]}


def symbol_faults(pin_xy: dict, p: Pinout, tol: float = 0.01) -> list[dict]:
    """Where a drawn symbol departs from its declaration, from the pins read back off the
    sheet: ``pin_xy`` is {number: (x, y)} of one instance, absolute or relative -- only
    distances and sides are judged. A declared pin that is not on the symbol, a pin on
    the wrong side, VIN and SW at different heights, two pins closer than the pitch, a
    pin off the grid."""
    bad: list[dict] = []
    xy = {str(k): (float(v[0]), float(v[1])) for k, v in (pin_xy or {}).items()}
    s = sides(p)
    for q in p.pins:
        if q.number not in xy:
            bad.append({"pin": q.number, "name": q.name, "fault": "declared pin not on the symbol"})
    have = {q.number for q in p.pins if q.number in xy}
    if not have:
        return bad
    xs = [xy[n][0] for n in have]
    ys = [xy[n][1] for n in have]
    x_min, x_max, y_min = min(xs), max(xs), min(ys)
    for q in s["left"]:
        if q.number in xy and abs(xy[q.number][0] - x_min) > tol:
            bad.append({"pin": q.number, "name": q.name, "fault": "not on the left side"})
    for q in s["right"]:
        if q.number in xy and abs(xy[q.number][0] - x_max) > tol:
            bad.append({"pin": q.number, "name": q.name, "fault": "not on the right side"})
    for q in s["bottom"]:
        if q.number in xy and abs(xy[q.number][1] - y_min) > tol:
            bad.append({"pin": q.number, "name": q.name, "fault": "not along the bottom"})
    vin, sw = rail_pins(p)
    if vin in xy and sw in xy and abs(xy[vin][1] - xy[sw][1]) > tol:
        bad.append({"pin": sw, "name": p.by_number()[sw].name,
                    "fault": "SW not level with VIN: the rail would bend through the IC"})
    nums = sorted(have)
    for i, a in enumerate(nums):
        for b in nums[i + 1:]:
            if math.dist(xy[a], xy[b]) < PITCH - tol:
                bad.append({"pin": b, "name": p.by_number()[b].name,
                            "fault": f"closer than the pitch to pin {a}"})
    # the grid is the symbol's own: pins a grid step apart from its first pin, wherever
    # the instance was put down
    ox, oy = xy[nums[0]]
    for n in nums:
        x, y = xy[n][0] - ox, xy[n][1] - oy
        if abs(x / GRID - round(x / GRID)) > tol or abs(y / GRID - round(y / GRID)) > tol:
            bad.append({"pin": n, "name": p.by_number()[n].name, "fault": "off the grid"})
    return bad


def pin_in_quote(quote: str, number: str) -> bool:
    """Whether a datasheet line names pin ``number``: as itself, inside a range such as
    ``10-19``, or as the exposed pad (``PAD``, ``EP``), whose footprint number the
    datasheet never gives."""
    if PAD_WORDS.search(quote):
        return True
    if not number.isdigit():
        return number.lower() in quote.lower()
    n = int(number)
    # a number is a pin number only on its own: the 1 of PWM1 is part of a name
    alone = r"(?<![A-Za-z0-9])(\d+)(?![A-Za-z0-9])"
    for a, b in re.findall(alone + r"\s*(?:-|–|to)\s*" + alone, quote):
        if int(a) <= n <= int(b):
            return True
    return any(int(t) == n for t in re.findall(alone, quote))
