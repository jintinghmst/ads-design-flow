"""The ADS worker: runs under ADS's bundled Python (``$HPEESOF_DIR/tools/python``), reads one JSON
request on stdin, does it with Keysight's Python API, and writes one JSON reply on stdout.

It imports only the standard library, numpy and Keysight's packages, so it does not depend on
the server's environment. Importing ``keysight.ads.de`` checks out the Schematic and Layout
licences for the life of this process (Keysight: "Licensing").

API sources (ADS 2025 Update 2 Python docs, build 620): workspaces and libraries (ex_workspace),
instances, parameters and wires (ex_create_schematic, ex_lpf), pin snap points, wire labels and
transactions (concepts/connectivity), properties (ex_properties), netlist, simulation and datasets
(ex_create_sim_and_plot). Calls marked UNVERIFIED are not in those examples.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sys
import time
import traceback
from pathlib import Path

GROUND_NETS = {"0", "GND", "gnd", "gnd!"}
SIM_CELLS = {"GROUND", "Tran", "AC", "S_Param", "VAR", "Term"}


def _de():
    import keysight.ads.de as de
    from keysight.ads.de import db_uu
    return de, db_uu


def _workspace(req: dict):
    de, _ = _de()
    path = Path(req["workspace"])
    _dedupe_lib_defs(path)
    if de.workspace_is_open():
        ws = de.active_workspace()
        if Path(ws.path) == path:
            return ws
        de.close_workspace()
    if not path.exists():
        ws = de.create_workspace(path)
        ws.open()
        return ws
    return de.open_workspace(path)


def _dedupe_lib_defs(workspace: Path) -> int:
    """Drop repeated DEFINE lines from a workspace's lib.defs.

    ADS reads every DEFINE and complains once per duplicate ("The libDef object of the name X
    already exists in the list") before it will open the workspace. Earlier versions of
    ``_library`` appended one each time the library folder was missing but its definition was
    not, so a workspace rebuilt a few times greets its owner with a stack of parser errors.
    Repaired here rather than left for them to edit by hand."""
    f = workspace / "lib.defs"
    if not f.is_file():
        return 0
    seen, out, dropped = set(), [], 0
    for line in f.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        key = (parts[0], parts[1]) if len(parts) > 1 and parts[0] in ("DEFINE", "ASSIGN") else None
        if key is not None and key in seen:
            dropped += 1
            continue
        if key is not None:
            seen.add(key)
        out.append(line)
    if dropped:
        f.write_text("\n".join(out) + "\n", encoding="utf-8")
    return dropped


def _library(req: dict, ws):
    """The project's library, created and registered once.

    The folder and the lib.defs entry are separate things: deleting the folder leaves the
    definition behind, so registering on "folder missing" adds a second definition of the same
    library. The definition is what decides."""
    de, _ = _de()
    lib, path = req["library"], Path(req["workspace"]) / req["library"]
    if not path.exists():
        de.create_new_library(lib, path)
    if lib not in ws.library_names:
        ws.add_library(lib, path, de.LibraryMode.SHARED)
    return lib


READ, REPLACE, EDIT = "read", "replace", "edit"


def _design(req: dict, view: str, mode: str = READ, create: bool = False):
    """The cell's design, opened for what is about to be done to it.

    ADS's three design modes do not mean what their names suggest:

    - ``READ_ONLY`` (the default of ``open_design``) shows the contents but ``save_design``
      then fails with "Attempt to save a read-only design";
    - ``WRITE`` opens an **empty** design -- it replaces what is on disk, so anything not
      redrawn before the save is lost;
    - ``APPEND`` is the one that opens the existing contents for editing.

    So ``REPLACE`` is only for a design this call draws in full, and every incremental edit
    uses ``EDIT``. A missing design is created rather than opened; it is never created
    silently in place of one that exists, because that would quietly empty it."""
    de, db_uu = _de()
    ws = _workspace(req)
    lib = _library(req, ws)
    name = f"{lib}:{req['cell']}:{view}"
    if not de.cellview_exists(lib, req["cell"], view):
        if not create:
            raise ValueError(f"{name}: no such design")
        return db_uu.create_layout(name) if view == "layout" else db_uu.create_schematic(name)
    modes = {READ: de.db.DesignMode.READ_ONLY, REPLACE: de.db.DesignMode.WRITE,
             EDIT: de.db.DesignMode.APPEND}
    return db_uu.open_design(name, modes[mode])


def _xy(p):
    return (p.x, p.y) if hasattr(p, "x") else (float(p[0]), float(p[1]))


def _set_param(inst, name: str, value: str):
    names = list(inst.parameters.keys()) if hasattr(inst.parameters, "keys") else None
    try:
        inst.parameters[name].value = value
    except Exception as e:
        # Say WHY. This used to report every failure as "no parameter", so a name that
        # existed but rejected its value read as a name that did not exist, and the real
        # cause -- a repeated parameter wanting an index, a string wanting quotes -- was
        # thrown away with the exception that carried it.
        known = name in (names or ())
        why = ("the value was not accepted" if known else "no such parameter")
        raise ValueError(f"{inst.cell_name}.{name}: {why}: {type(e).__name__}: {e} "
                         f"(value was {value!r}; component parameters: {names})") from e


def _set_prop(inst, key: str, value: str):
    de, _ = _de()
    found = inst.props.find(key)
    if found is not None:
        found.value = value
    else:
        de.db.StringProp.create(inst, key, value)


# ── drawing the sheet ────────────────────────────────────────────────────────
# After Konnect's schematic wiring (crates/konnect-core/src/tools/sch_wiring.rs): wires are
# always axis-aligned, endpoints sit on the grid, and two pins are joined by a straight run
# when they share a row or a column and by an L through the corner otherwise. Two things
# Konnect must do are not needed here: KiCad's format wants an explicit junction dot wherever
# a wire ends in the middle of another, and ADS's connectivity engine infers that from the
# geometry (checked on ADS 2026, a three-pin T joins without a dot); and KiCad names a net by
# a label on the wire, where ADS does too but needs only one label per net rather than one per
# pin.

GRID = 0.25            # every pin of every ADS symbol examined sits on a 0.25 multiple
TOL = 1e-6
WIRE_FANOUT_MAX = 4    # parts; above this a net is a rail: labels read better than a wire across the sheet
WIRE_MAX_SPAN = 22.0   # and so does a long haul: past this, two pins are joined by name, not by wire
RAIL_TRUNK_GAP = 9.0   # along a trunk, a wider gap than this starts a separate trunk
TRUNK_OFFSETS = (1.0, -1.0, 1.5, -1.5, 2.0, -2.0, 2.5, -2.5)


def _runs(vals, gap):
    """Split sorted values into runs with no gap wider than ``gap``."""
    out, cur = [], []
    for v in vals:
        if cur and v - cur[-1] > gap:
            out.append(cur)
            cur = []
        cur.append(v)
    if cur:
        out.append(cur)
    return out


def _rail_groups(points, gap=RAIL_TRUNK_GAP):
    """Group a rail's pins into collinear runs that one trunk wire can serve.

    Returns ``([(horizontal, members), ...], leftovers)``. A capacitor bank laid out in rows
    gives one horizontal trunk per row, which is how a person draws it: a rail across the bank
    and a tick down to each part, named once -- not a separate label on all twenty-four."""
    by_row, by_col = {}, {}
    for _, (x, y) in points:
        by_row.setdefault(round(y, 6), []).append((x, y))
        by_col.setdefault(round(x, 6), []).append((x, y))

    def collect(groups, horizontal):
        out = []
        for pts in groups.values():
            key = (lambda p: p[0]) if horizontal else (lambda p: p[1])
            pts = sorted(pts, key=key)
            for run in _runs([key(q) for q in pts], gap):
                members = [q for q in pts if key(q) in run]
                if len(members) >= 2:
                    out.append((horizontal, members))
        return out

    rows, cols = collect(by_row, True), collect(by_col, False)
    # Each pin goes with the longer of the two runs it is in: a bank's row of eight over
    # its column of two or three, an IC's six VIN pins in a column over whatever happens
    # to share their height. The first version chose rows or columns for the whole net,
    # and a power stage's pin column tipped the input bank from its rows onto its columns.
    key = lambda q: (round(q[0], 6), round(q[1], 6))
    in_row = {key(q): len(m) for _, m in rows for q in m}
    in_col = {key(q): len(m) for _, m in cols for q in m}
    best = []
    for horizontal, members in rows:
        keep = [q for q in members if in_row[key(q)] >= in_col.get(key(q), 0)]
        if len(keep) >= 2:
            best.append((horizontal, keep))
    for horizontal, members in cols:
        keep = [q for q in members if in_col[key(q)] > in_row.get(key(q), 0)]
        if len(keep) >= 2:
            best.append((horizontal, keep))
    covered = {key(q) for _, m in best for q in m}
    rest = [pt for _, pt in points if key(pt) not in covered]
    return best, rest


def _snap(v: float, grid: float = GRID) -> float:
    return round(v / grid) * grid


def _on_segment(px, py, x1, y1, x2, y2) -> bool:
    """Is (px, py) on the axis-aligned segment, endpoints excluded? Konnect's point_on_segment,
    which its junction search uses; here it is used to keep a wire off other pins."""
    if abs(x1 - x2) < TOL:
        return abs(px - x1) < TOL and min(y1, y2) - TOL < py < max(y1, y2) + TOL             and not (abs(py - y1) < TOL or abs(py - y2) < TOL)
    if abs(y1 - y2) < TOL:
        return abs(py - y1) < TOL and min(x1, x2) - TOL < px < max(x1, x2) + TOL             and not (abs(px - x1) < TOL or abs(px - x2) < TOL)
    return False


def _span(s):
    (x1, y1), (x2, y2) = s
    return (min(x1, x2), max(x1, x2), min(y1, y2), max(y1, y2))


def _seg_conflict(s1, s2) -> bool:
    """Do two wire segments join in ADS? Crossing does not (checked on ADS 2026: an X of two
    wires leaves two nets), but a T does, and so does running along the same line. So a
    conflict is an endpoint of one lying on the other, or an overlap of two collinear runs."""
    for a, b in ((s1, s2), (s2, s1)):
        for px, py in a:
            if _on_segment(px, py, b[0][0], b[0][1], b[1][0], b[1][1]):
                return True
            if (abs(px - b[0][0]) < TOL and abs(py - b[0][1]) < TOL) or                     (abs(px - b[1][0]) < TOL and abs(py - b[1][1]) < TOL):
                return True
    ax1, ax2, ay1, ay2 = _span(s1)
    bx1, bx2, by1, by2 = _span(s2)
    if abs(ax1 - ax2) < TOL and abs(bx1 - bx2) < TOL and abs(ax1 - bx1) < TOL:
        return ay1 < by2 - TOL and by1 < ay2 - TOL          # collinear vertical overlap
    if abs(ay1 - ay2) < TOL and abs(by1 - by2) < TOL and abs(ay1 - by1) < TOL:
        return ax1 < bx2 - TOL and bx1 < ax2 - TOL          # collinear horizontal overlap
    return False


def _conflicts(poly: list, drawn: list) -> bool:
    segs = list(zip(poly, poly[1:]))
    return any(_seg_conflict(s1, s2) for s1 in segs for s2 in drawn)


def _touches(poly: list, avoid: list) -> bool:
    """Does this route run over, or turn on, a pin that is not on its own net?

    Both cases join that pin to this net in ADS. The corner matters as much as the run: a
    corner is the endpoint of the two segments that meet there, so a test that only asks
    whether a point lies strictly inside a segment never sees it, and the wire silently
    collects whatever the L turns on. The route's own two ends are its pins, so they are not
    checked."""
    corners = poly[1:-1]
    for px, py in avoid:
        for vx, vy in corners:
            if abs(px - vx) < TOL and abs(py - vy) < TOL:
                return True
        for (x1, y1), (x2, y2) in zip(poly, poly[1:]):
            if _on_segment(px, py, x1, y1, x2, y2):
                return True
    return False


def _route(a: tuple[float, float], b: tuple[float, float], avoid: list = (),
           drawn: list = ()) -> list:
    """Konnect's route_between -- a straight run when the points share a row or a column,
    otherwise an L -- with one addition it does not need and ADS does.

    KiCad connects only what the file says is connected, so Konnect can route its single L and
    let ERC complain about anything it crosses. ADS derives connectivity from the geometry, so
    a wire that merely touches another pin silently joins that pin to this net. The L is
    therefore tried both ways round, and then a Z, and the first route that touches no foreign
    pin wins. Where every candidate touches something, the first is returned rather than
    nothing: a wrong wire is visible and fixable, a missing one is not."""
    # The two ends are pins and are used exactly as given. Snapping them moves the wire off
    # the pin it is meant to reach -- by 0.05 if the symbol's lead length is not a grid
    # multiple -- and ADS then sees a wire that touches nothing. Only the free corners are
    # snapped.
    ax, ay = a
    bx, by = b
    mid_x, mid_y = _snap((ax + bx) / 2), _snap((ay + by) / 2)
    candidates = []
    if abs(ax - bx) < TOL or abs(ay - by) < TOL:
        # The straight run is the nicest route and the easiest to get wrong: two pins in one
        # column of a symbol have that symbol's other pins between them, and a run straight
        # down the column collects every one. It is a candidate like any other, not a shortcut
        # past the check.
        candidates.append([(ax, ay), (bx, by)])
    else:
        candidates += [[(ax, ay), (bx, ay), (bx, by)],         # horizontal first (Konnect's L)
                       [(ax, ay), (ax, by), (bx, by)],         # vertical first
                       [(ax, ay), (mid_x, ay), (mid_x, by), (bx, by)],
                       [(ax, ay), (ax, mid_y), (bx, mid_y), (bx, by)]]
    for d in (1.0, -1.0, 2.0, -2.0, 3.0, -3.0):                # detour around what is in the way
        candidates.append([(ax, ay), (ax + d, ay), (ax + d, by), (bx, by)])
        candidates.append([(ax, ay), (ax, ay + d), (bx, ay + d), (bx, by)])
    avoid, drawn = list(avoid), list(drawn)
    for poly in candidates:
        if not _touches(poly, avoid) and not _conflicts(poly, drawn):
            return poly
    return None          # nothing clean: the caller labels the net instead of drawing a short


def _chain(points: list[tuple[str, tuple[float, float]]]) -> list[tuple[int, int]]:
    """The order to wire a net's pins in: start at the leftmost and take the nearest unvisited
    pin each time. A net drawn as a chain of short hops reads as one node; the same pins wired
    back to a single pin read as a star of long diagonals."""
    if len(points) < 2:
        return []
    remaining = list(range(len(points)))
    start = min(remaining, key=lambda i: (points[i][1][0], points[i][1][1]))
    remaining.remove(start)
    order, here = [], start
    while remaining:
        nxt = min(remaining, key=lambda i: abs(points[i][1][0] - points[here][1][0])
                  + abs(points[i][1][1] - points[here][1][1]))
        remaining.remove(nxt)
        order.append((here, nxt))
        here = nxt
    return order


def _stubs(inst, stub: float) -> tuple[float, float, float]:
    """Where a pin's stub wire may go: the centre of the symbol's pins and how far a stub may
    reach. A stub must leave the symbol outward and stop short of the nearest other pin --
    SDD2P's four pins sit 0.25 apart, so a 0.5 stub from one runs straight through its
    neighbour and shorts the two nets together."""
    pts = [_xy(pin.snap_point) for term in inst.inst_terms for pin in term.inst_pins]
    if not pts:
        return 0.0, 0.0, stub
    cx = sum(x for x, _ in pts) / len(pts)
    cy = sum(y for _, y in pts) / len(pts)
    gaps = [math.dist(a, b) for i, a in enumerate(pts) for b in pts[i + 1:]]
    return cx, cy, min([stub] + [0.4 * g for g in gaps if g > 0])


def _connect(design, inst, pins: dict[str, str], stub: float = 0.5):
    """Wire every pin to its net by a short labelled wire (a wire label sets the net); ground
    nets end on a GROUND symbol, whose own pin sits at its origin."""
    _, db_uu = _de()
    cx, cy, reach = _stubs(inst, stub)
    for term in inst.inst_terms:
        key = str(term.term_number) if term.is_numbered else term.term_name
        net = pins.get(key)
        if net is None:
            continue
        for pin in term.inst_pins:
            x, y = _xy(pin.snap_point)
            dx, dy = x - cx, y - cy
            if dx == 0.0 and dy == 0.0:                    # a lone pin: leave downward
                dx, dy = 0.0, -1.0
            if abs(dx) >= abs(dy):
                ex, ey = x + math.copysign(reach, dx), y
            else:
                ex, ey = x, y + math.copysign(reach, dy)
            if net in GROUND_NETS:
                design.add_instance(db_uu.LCVName("ads_rflib", "GROUND", "symbol"), (ex, ey), angle=-90)
                design.add_wire([(x, y), (ex, ey)])
            else:
                wire = design.add_wire([(x, y), (ex, ey)])
                wire.add_wire_label(net)


def _pin_points(inst) -> dict[str, tuple[float, float]]:
    out = {}
    for term in inst.inst_terms:
        key = str(term.term_number) if term.is_numbered else term.term_name
        for pin in term.inst_pins:
            out[key] = _xy(pin.snap_point)
    return out


# ── orientation ──
# The core decides INTENT ("upright, grounded end at the bottom", core/orient.py) and never
# an angle, because an angle only means something against a symbol's own default
# orientation: "upright, pin 2 down" is 270 degrees for a symbol drawn lying down with pin
# 1 on the left, and 0 for one already drawn that way up.
#
# Measured on ADS 2026, every two-pin symbol this backend places -- ads_rflib R, L, C and
# Diode, ads_sources V_DC -- is drawn lying down, pin 1 left and pin 2 right. So a fixed
# 270 would work today. It is still asked of ADS rather than written down, because a table
# of which way every cell in the library is drawn is exactly the kind of constant this
# project keeps being bitten by: correct when written, wrong after a release, and silent
# either way. One probe cell is cheaper than finding out.

ANGLES = (0.0, 90.0, 180.0, 270.0)


def _rotate(pt: tuple, deg: float) -> tuple:
    """A point about the instance origin, anticlockwise, which is how ADS measures angle."""
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    return (pt[0] * c - pt[1] * s, pt[0] * s + pt[1] * c)


def _axis_of(p: tuple, q: tuple) -> str:
    return "vertical" if abs(q[1] - p[1]) > abs(q[0] - p[0]) else "horizontal"


def _angle_for(want: dict, geom: dict) -> float:
    """The angle that draws a symbol the way the core asked it to be drawn.

    ``want`` is {"axis", "bottom_pin"}; ``geom`` is {pin: (x, y)} relative to the symbol's
    own origin, measured by :func:`_pin_geometry`. Returns 0.0 when there is no opinion,
    when the symbol has other than two pins, or when no quarter turn satisfies the intent
    -- a part left at 0 is merely conventional, where a part turned on a guess is wrong.
    """
    if not want or not geom or len(geom) != 2:
        return 0.0
    axis = want.get("axis")
    bottom, left = want.get("bottom_pin"), want.get("left_pin")
    (ka, pa), (kb, pb) = sorted(geom.items())
    for deg in ANGLES:
        ra, rb = _rotate(pa, deg), _rotate(pb, deg)
        if _axis_of(ra, rb) != axis:
            continue
        if bottom is not None and (ka if ra[1] < rb[1] else kb) != str(bottom):
            continue
        if left is not None and (ka if ra[0] < rb[0] else kb) != str(left):
            continue
        return deg
    return 0.0


def _pin_geometry(req: dict, models: list) -> dict:
    """Where each symbol's pins sit, relative to its origin, when placed at angle 0.

    One scratch cell, one instance of each distinct symbol, read back through the same
    ``inst_terms``/``snap_point`` route everything else uses. It is written to the
    machinery workspace when the caller names one: a probe cell is machinery, and the
    project has already had testbench cells reported three times for sitting next to the
    deliverables.
    """
    de, db_uu = _de()
    probe = req.get("probe") or {}
    scratch = {**req, "cell": "adsflow_symbols"}
    if probe.get("workspace"):
        scratch["workspace"] = probe["workspace"]
    if probe.get("library"):
        scratch["library"] = probe["library"]
    ws = _workspace(scratch)
    _library(scratch, ws)
    # The symbols this project generates -- a cell's instance on the sheet above -- live
    # in the project's own library, which the scratch workspace does not know until it is
    # registered there. Unregistered, add_instance failed for every generated symbol and
    # the "continue" below gave them no geometry at all, silently: the controller's
    # instance was then placed in a slot sized for a unit part and stood out of its frame,
    # and the driver's had been doing the same within the check's slack.
    if req["library"] != scratch["library"]:
        _library(req, ws)
    design = _design(scratch, "schematic", REPLACE, create=True)
    out: dict = {}
    boxes: dict = {}
    with de.db.Transaction(design) as tr:
        design.clear_design()
        for i, model in enumerate(sorted({m for m in models if m})):
            lib, _, cell = model.partition(":")
            at = (i * 12.0, 0.0)
            try:
                inst = design.add_instance(db_uu.LCVName(lib, cell, "symbol"), at, angle=0)
            except Exception:
                continue                      # a symbol that will not place is build's problem
            out[model] = {k: (x - at[0], y - at[1]) for k, (x, y) in _pin_points(inst).items()}
            # and how far the symbol reaches from its origin: a unit for R, L and C, several
            # units each way for a generated symbol, which the clusters have to make room for
            try:
                b = inst.bbox
                boxes[model] = (float(b.x1) - at[0], float(b.y1) - at[1],
                                float(b.x2) - at[0], float(b.y2) - at[1])
            except Exception:
                pass
        tr.commit()
    design.save_design()
    return out, boxes


def _draw_nets(design, components: list[dict], placed: dict) -> dict:
    """Draw every net the way a reader needs to see it, not the way that is quickest to emit.

    A ground net ends on a GROUND symbol at each pin, which is what the symbol is for. A net on
    more than ``WIRE_FANOUT_MAX`` pins is a rail: it gets a labelled stub at each pin, because a
    wire chained across the whole sheet between thirty output capacitors is noise, not
    information. Everything else -- the local nets that are the actual circuit -- is wired pin
    to pin and labelled once, so the net has a name and the eye can follow it."""
    _, db_uu = _de()
    pins_of = {ref: _pin_points(inst) for ref, inst in placed.items()}
    nets: dict[str, list[tuple[str, tuple[float, float]]]] = {}
    for c in components:
        for key, net in (c.get("pins") or {}).items():
            pt = pins_of.get(c["ref"], {}).get(str(key))
            if net and pt is not None:
                nets.setdefault(net, []).append((f"{c['ref']}.{key}", pt))
    all_pins = [(ref, pt) for ref, pts in pins_of.items() for pt in pts.values()]
    # Two parts placed on top of each other share pin points, which joins their nets and
    # defeats every label on them. It is a placement mistake, so say so instead of drawing it.
    seen: dict[tuple, str] = {}
    for ref, (x, y) in all_pins:
        key = (round(x, 6), round(y, 6))
        if key in seen and seen[key] != ref:
            raise ValueError(f"{seen[key]} and {ref} overlap: both have a pin at "
                             f"({x:g}, {y:g}). Move one of them.")
        seen[key] = ref
    counts = {"wired_nets": 0, "labelled_nets": 0, "ground_nets": 0, "wires": 0}

    # Decide what each net is before drawing any of it. A ground or rail stub ends in a wire
    # endpoint that is not a pin, and a routed wire that runs onto one joins those nets just as
    # surely as touching the pin would, so the stubs have to be known before the routing starts.
    kind, stub_ends = {}, []
    for net, points in nets.items():
        if net in GROUND_NETS:
            kind[net] = "ground"
        elif len({ref.rsplit(".", 1)[0] for ref, _ in points}) > WIRE_FANOUT_MAX or len(points) == 1:
            # counted in parts, not pins: a power stage's ten SW pins and its inductor
            # are two parts, and the wire between them is the rail a reader follows
            kind[net] = "label"
        else:
            # A wire is worth drawing when it shows a local connection. Dragged across the
            # sheet it shows nothing and crosses everything, which is why schematics name
            # distant nets instead of drawing them.
            span = max(abs(a[0] - b[0]) + abs(a[1] - b[1])
                       for _, a in points for _, b in points)
            kind[net] = "wire" if span <= WIRE_MAX_SPAN else "label"

    drawn_segs: list = []
    crowded: list = []

    # which way a pin of a symbol drawn from a declared pinout faces: its label stub
    # leaves that way, as a hand-drawn net name sits on a short line out of the pin
    outward: dict = {}
    for c in components:
        plan = c.get("symbol")
        if not plan:
            continue
        pts = pins_of.get(c["ref"], {})
        for q in plan["pins"]:
            pt = pts.get(str(q["number"]))
            if pt is not None:
                outward[(round(pt[0], 6), round(pt[1], 6))] = \
                    {"left": (-1.0, 0.0), "right": (1.0, 0.0), "bottom": (0.0, -1.0)}[q["side"]]

    def stub(x, y, dy, label=None, avoid=(), symbol=None):
        """A labelled stub off a pin, or a ground symbol on one.

        Short as it is, a stub is still a wire: if it ends on another net's pin or wire, ADS
        joins them. It is tried in four directions at several lengths, preferring the one asked
        for. When every one of them would touch something the stub is **not drawn**: the pin is
        left unconnected and reported. An unconnected pin is wrong and visible; a stub that
        silently joins two nets is wrong and invisible."""
        first = (x, y + dy)
        dirs = [(0.0, dy / abs(dy)), (0.0, -dy / abs(dy)), (-1.0, 0.0), (1.0, 0.0)]
        prefer = outward.get((round(x, 6), round(y, 6)))
        if prefer in dirs:
            dirs.remove(prefer)
            dirs.insert(0, prefer)
        for length in (abs(dy), abs(dy) * 2, abs(dy) * 3, abs(dy) * 4):
            for dx_, dy_ in dirs:
                # the pin's own coordinate is kept on the axis the stub leaves along, so the
                # stub stays axis-aligned and starts on the pin
                trial = (x + dx_ * length, y + dy_ * length)
                if abs(trial[0] - x) < TOL and abs(trial[1] - y) < TOL:
                    continue
                poly = [(x, y), trial]
                if not _touches(poly, list(avoid)) and not _conflicts(poly, drawn_segs):
                    wire = design.add_wire(poly)
                    drawn_segs.append(((x, y), trial))
                    stub_ends.append(trial)
                    if label:
                        wire.add_wire_label(label)
                    if symbol:
                        design.add_instance(db_uu.LCVName("ads_rflib", symbol, "symbol"),
                                            trial, angle=-90)
                    return trial
        crowded.append({"net": label or "GND", "at": [x, y]})
        return first

    def trunk(members, horizontal, label=None, avoid=(), symbol=None):
        """One wire serving a row of pins, with a short tick from each, named once.

        This is what a drawn schematic does with a capacitor bank, and the reason a sheet reads
        as a circuit rather than as a field of separate parts. The offsets are tried in order
        and the first one whose trunk and ticks touch nothing else is kept; if none is clean the
        caller falls back to individual stubs, which are never wrong, only ugly."""
        xs = [q[0] for q in members]
        ys = [q[1] for q in members]
        # a trunk beside a symbol's pins goes outward from the body, the way the pins face
        faces = {outward.get((round(x, 6), round(y, 6))) for x, y in members}
        face = faces.pop() if len(faces) == 1 else None
        offsets = list(TRUNK_OFFSETS)
        if face is not None:
            sign = face[1] if horizontal else face[0]
            if sign:
                offsets.sort(key=lambda d: (d * sign < 0, abs(d)))
        for d in offsets:
            if horizontal:
                ty = ys[0] + d
                line = [(min(xs), ty), (max(xs), ty)]
                ticks = [[(x, y), (x, ty)] for x, y in members]
            else:
                tx = xs[0] + d
                line = [(tx, min(ys)), (tx, max(ys))]
                ticks = [[(x, y), (tx, y)] for x, y in members]
            ticks = [t for t in ticks if abs(t[0][0] - t[1][0]) > TOL or abs(t[0][1] - t[1][1]) > TOL]
            polys = [line] + ticks
            # _touches ignores a polyline's endpoints, which is right for a stub -- its start
            # IS its pin -- and wrong for a trunk, whose two ends are free and can come down
            # exactly on another net's pin. A ground trunk one unit above its own pins landed
            # on the 3.3 V and 1.8 V pins of the capacitors it was serving and shorted them.
            ends = [line[0], line[1]] + [t[1] for t in ticks]
            if any(abs(e[0] - a[0]) < TOL and abs(e[1] - a[1]) < TOL for e in ends for a in avoid):
                continue
            if all(not _touches(q, list(avoid)) and not _conflicts(q, drawn_segs) for q in polys):
                wire = design.add_wire(line)
                drawn_segs.append((line[0], line[1]))
                stub_ends.extend(line)
                for t in ticks:
                    design.add_wire(t)
                    drawn_segs.append((t[0], t[1]))
                if label:
                    wire.add_wire_label(label)
                if symbol:
                    design.add_instance(db_uu.LCVName("ads_rflib", symbol, "symbol"),
                                        line[0], angle=-90)
                return True
        return False

    # first pass: the nets drawn as symbols and labels, so their wires are on the sheet (and in
    # drawn_segs) before anything is routed through where they are
    for net, points in nets.items():
        if kind[net] not in ("ground", "label"):
            continue
        is_gnd = kind[net] == "ground"
        mine = {(round(x, 6), round(y, 6)) for _, (x, y) in points}
        others = [pt for _, pt in all_pins if (round(pt[0], 6), round(pt[1], 6)) not in mine]
        groups, rest = _rail_groups(points)
        for horizontal, members in groups:
            if trunk(members, horizontal, None if is_gnd else net, others,
                     symbol="GROUND" if is_gnd else None):
                counts["trunks"] = counts.get("trunks", 0) + 1
            else:
                rest.extend(members)                  # no clean trunk: tick them individually
        for (x, y) in rest:
            stub(x, y, -0.5 if is_gnd else 0.5, None if is_gnd else net, others,
                 symbol="GROUND" if is_gnd else None)
        counts["loose_stubs"] = counts.get("loose_stubs", 0) + len(rest)
        counts["ground_nets" if is_gnd else "labelled_nets"] += 1

    # second pass: the local nets, routed around every pin and every wire already there
    for net, points in nets.items():
        if kind[net] != "wire":
            continue
        mine = {(round(x, 6), round(y, 6)) for _, (x, y) in points}
        avoid = [pt for _, pt in all_pins if (round(pt[0], 6), round(pt[1], 6)) not in mine]
        avoid += [pt for pt in stub_ends if (round(pt[0], 6), round(pt[1], 6)) not in mine]
        routes = []
        for i, j in _chain(points):
            # A hop is checked against the other nets' wires only. The earlier hops of
            # this net share its pins, and a T on its own net is what a chain is; checked
            # against them too, every hop from a pin already wired was a "conflict", so
            # no net of three pins or more was ever wired -- all were labelled.
            r = _route(points[i][1], points[j][1], avoid, drawn_segs)
            routes.append(r)
        if any(r is None for r in routes):
            # Some pair cannot be reached without joining another net. Label the whole net
            # rather than draw part of it: a labelled net is always right, a short never is.
            for _, (x, y) in points:
                stub(x, y, 0.5, net, avoid)
            counts["labelled_nets"] += 1
            counts["unroutable_nets"] = counts.get("unroutable_nets", 0) + 1
            continue
        first = None
        for poly in routes:
            wire = design.add_wire(poly)
            drawn_segs += list(zip(poly, poly[1:]))
            counts["wires"] += 1
            first = first or wire
        if first is not None:
            first.add_wire_label(net)                  # one label names the net, not one per pin
        counts["wired_nets"] += 1
    if crowded:
        counts["crowded_pins"] = crowded
    return counts


ADS_DEVICE_LAYER = 231      # what ads_rflib's own symbols draw their bodies on
SYMBOL_FONT = "FG_STICK"
PIN_TEXT_H = 0.32


def _symbol_pins(lib: str, cell: str) -> set:
    """The pin numbers a generated symbol actually carries, as strings."""
    de, db_uu = _de()
    try:
        sym = db_uu.open_design(f"{lib}:{cell}:symbol", de.db.DesignMode.READ_ONLY)
    except Exception:
        return set()
    out = set()
    for term in getattr(sym, "terms", []):
        n = getattr(term, "term_number", None)
        out.add(str(n) if n is not None else str(getattr(term, "name", getattr(term, "term_name", ""))))
    return out


def _generate_symbol(req: dict, cell: str, pins: dict, names: dict, plan: dict | None = None) -> str:
    """A generic rectangular symbol for a part ADS has no cell for, in the project's own library.

    With ``plan`` -- the symbol the core laid out from a declared pinout
    (core/pinout.symbol_plan) -- that plan is drawn figure for figure instead, every
    datasheet pin on the side its function puts it (_draw_symbol_plan).

    Most real parts -- a multiphase controller, a DrMOS power stage -- have no ADS symbol, and
    without one they cannot go on the schematic at all.

    It is drawn the way ADS draws its own: a body outline on ``ads_device``, a lead from the
    body to each pin, the pin's name beside it, and the cell name across the middle. A symbol
    with only pin dots and no body is electrically complete and visually absent -- on a sheet it
    reads as a scatter of unconnected dots, which is what the first version of this produced."""
    de, db_uu = _de()
    if plan:
        return _draw_symbol_plan(req, cell, plan)
    name = f"{req['library']}:{cell}:symbol"
    try:
        sym = db_uu.create_symbol(name)
    except Exception:                                # already there: WRITE opens it empty
        sym = db_uu.open_design(name, de.db.DesignMode.WRITE)
    order = sorted(pins, key=lambda k: (not str(k).isdigit(), int(k) if str(k).isdigit() else str(k)))
    rows = (len(order) + 1) // 2
    # The body has to hold two columns of pin names without them meeting in the middle, so its
    # width follows the longest name on each side rather than a fixed guess.
    longest = max((len(names.get(k) or f"P{k}") for k in order), default=4)
    body_x = _snap(max(1.25, longest * PIN_TEXT_H * 0.62 + 0.35))
    lead = body_x + 1.0                           # pins sit a lead's length outside the body,
    lead = _snap(lead)                            # on the grid, so wires meet them squarely
    top, bottom = 1.0, -(rows - 1) * 2.0 - 1.0
    layer = db_uu.LayerId(ADS_DEVICE_LAYER)
    with de.db.Transaction(sym) as tr:
        sym.add_wire([(-body_x, top), (body_x, top), (body_x, bottom),
                      (-body_x, bottom), (-body_x, top)], layer_id=layer)
        # above the body, not across it: inside, it lands on top of the pin names
        sym.add_text(layer, cell, (0.0, top + 0.35), SYMBOL_FONT, 0.45,
                     db_uu.TextAlignment.LOWER_CENTER)
        for i, key in enumerate(order):
            left = i % 2 == 0
            side = -lead if left else lead
            y = -(i // 2) * 2.0 - (0.0 if left else 1.0)
            fig = sym.add_pin_fig_for_term_type(de.db.TermType.INPUT_OUTPUT, (side, y))
            sym.add_wire([(side, y), (-body_x if left else body_x, y)], layer_id=layer)
            pin_name = names.get(key) or f"P{key}"
            sym.add_text(layer, pin_name, (-body_x + 0.2 if left else body_x - 0.2, y),
                         SYMBOL_FONT, PIN_TEXT_H,
                         db_uu.TextAlignment.CENTER_LEFT if left else db_uu.TextAlignment.CENTER_RIGHT)
            net = sym.find_or_add_net(pin_name)
            term = db_uu.ScalarTerm(net, pin_name, de.db.TermType.INPUT_OUTPUT,
                                    number=int(key) if str(key).isdigit() else i + 1)
            sym.add_pin(term, fig)
        tr.commit()
    sym.save_design()
    return f"{req['library']}:{cell}"


def _draw_symbol_plan(req: dict, cell: str, plan: dict) -> str:
    """The symbol the core planned from a declared pinout, drawn as planned: the body,
    the title above it, and for every declared pin a pin figure, a lead to the body, the
    datasheet name inside and the number outside. Nothing is decided here; where each
    thing goes is the plan's, so the same plan judged against the pins read back off the
    sheet (core/pinout.symbol_faults) is a check of this drawing and not of itself."""
    de, db_uu = _de()
    name = f"{req['library']}:{cell}:symbol"
    try:
        sym = db_uu.create_symbol(name)
    except Exception:                                # already there: WRITE opens it empty
        sym = db_uu.open_design(name, de.db.DesignMode.WRITE)
    layer = db_uu.LayerId(ADS_DEVICE_LAYER)
    align = lambda a: getattr(db_uu.TextAlignment, a)
    x0, y0, x1, y1 = plan["body"]
    with de.db.Transaction(sym) as tr:
        try:
            sym.clear_design()                       # a regeneration starts from nothing
        except Exception:
            pass
        sym.add_wire([(x0, y1), (x1, y1), (x1, y0), (x0, y0), (x0, y1)], layer_id=layer)
        tx, ty = plan["title_at"]
        sym.add_text(layer, plan["title"], (tx, ty), SYMBOL_FONT, plan["title_h"], align("LOWER_CENTER"))
        for i, q in enumerate(plan["pins"]):
            fig = sym.add_pin_fig_for_term_type(de.db.TermType.INPUT_OUTPUT, (q["x"], q["y"]))
            (ax, ay), (bx, by) = q["lead"]
            sym.add_wire([(ax, ay), (bx, by)], layer_id=layer)
            if q.get("show_name", True):
                sym.add_text(layer, q["name"], tuple(q["name_at"]), SYMBOL_FONT, plan["text_h"],
                             align(q["name_align"]))
            sym.add_text(layer, str(q["number"]), tuple(q["number_at"]), SYMBOL_FONT, plan["num_h"],
                         align(q["number_align"]))
            net = sym.find_or_add_net(q["term"])
            num = int(q["number"]) if str(q["number"]).isdigit() else i + 1
            term = db_uu.ScalarTerm(net, q["term"], de.db.TermType.INPUT_OUTPUT, number=num)
            sym.add_pin(term, fig)
        tr.commit()
    sym.save_design()
    return f"{req['library']}:{cell}"


def build_schematic(req: dict) -> dict:
    """req: workspace, library, cell, components [{ref, value, model "lib:cell", fields, pins
    {number: net}, pin_names {number: name}, value_param}]. Replaces the cell's schematic.
    A component whose cell ADS does not have gets a generated symbol (see _generate_symbol)."""
    de, db_uu = _de()
    ws = _workspace(req)
    _library(req, ws)
    generated = []
    sides: dict = {}                                # model -> {pin: side}, from the plans
    for c in req["components"]:                     # before the schematic transaction opens
        lib, cell = c["model"].split(":", 1)
        if c.get("symbol") and (lib == req["library"] or not de.cellview_exists(lib, cell, "symbol")):
            # a declared pinout: drawn afresh every build, so the sheet never carries a
            # symbol an older declaration produced
            c["model"] = _generate_symbol(req, cell, c.get("pins") or {}, c.get("pin_names") or {},
                                          plan=c["symbol"])
            sides[c["model"]] = {str(q["number"]): q["side"] for q in c["symbol"]["pins"]}
            generated.append({"ref": c["ref"], "asked_for": f"{lib}:{cell}", "generated": c["model"],
                              "from": "declared pinout"})
            continue
        if de.cellview_exists(lib, cell, "symbol"):
            continue                                # ADS has the real symbol; use it
        own, pins = req["library"], c.get("pins") or {}
        if de.cellview_exists(own, cell, "symbol") and _symbol_pins(own, cell) == {str(k) for k in pins}:
            c["model"] = f"{own}:{cell}"            # the one generated earlier still fits
            continue
        # A generated symbol left over from an earlier run is only reusable while it still has
        # the pins the caller is asking for. Reusing a stale one silently maps the connections
        # onto whatever numbers it happens to have and drops the rest: a 26-pin part landing on
        # a 16-pin symbol lost ten nets with nothing reported.
        c["model"] = _generate_symbol(req, cell, pins, c.get("pin_names") or {})
        generated.append({"ref": c["ref"], "asked_for": f"{lib}:{cell}", "generated": c["model"]})
    # after the symbol substitution above, so a generated symbol is measured and not the
    # cell that was asked for and did not exist
    geom, boxes = _pin_geometry(req, [c["model"] for c in req["components"]])
    design = _design(req, "schematic", REPLACE, create=True)
    placed = {}
    # The arranged layout, where the caller sent one: sections, the spines of the power
    # sections, groups and the derived layout, as the simulation sheet is drawn. A part
    # the caller placed by hand keeps its place; the rest are put where the arrangement
    # says, and the frames are drawn.
    arr = req.get("arrange") or {}
    apos, aangles, frames = {}, {}, []
    if arr:
        names = [c["ref"] for c in req["components"]]
        kinds = arr.get("kinds") or {}
        placed_dicts = [{"name": c["ref"], "model": c["model"], "pins": c.get("pins") or {},
                         "kind": kinds.get(c["ref"]) or ("Switch" if c["model"].endswith(":SDD2P") else ""),
                         "orient": c.get("orient")} for c in req["components"]]
        apos, frames, aangles = _arrange(
            names, arr.get("sections") or {}, arr.get("order") or [], arr.get("row2") or [],
            placed_dicts, geom, arr.get("layout") or {}, arr.get("groups") or {},
            measure=lambda t: design.calculate_text_width(t, TB_FONT_H * 1.4, SYMBOL_FONT),
            boxes=boxes, sides=sides)
    # Parts the caller neither placed nor arranged land on a plain grid, which has to be
    # coarse enough for the largest of them: a symbol drawn with all its datasheet pins
    # reaches a dozen units each way, and on the four-unit grid of the first version two
    # such parts shared pin points and the build was refused as an overlap.
    loose = [c for c in req["components"] if (c.get("x") is None or c.get("y") is None)
             and c["ref"] not in apos]
    ext = [_extent(c["model"], geom, boxes) for c in loose]
    pitch_x = _snap(max([4.0] + [l + r + 1.0 for l, r, _, _ in ext]))
    pitch_y = _snap(max([4.0] + [u + d + 1.0 for _, _, u, d in ext]))
    with de.db.Transaction(design) as tr:
        design.clear_design()
        for k, c in enumerate(req["components"]):
            lib, cell = c["model"].split(":", 1)
            if c.get("x") is not None and c.get("y") is not None:
                at = (_snap(c["x"]), _snap(c["y"]))
            elif c["ref"] in apos:
                at = apos[c["ref"]]
            else:
                at = ((k % 8) * pitch_x, -(k // 8) * pitch_y)
            # an angle the caller stated wins: they are looking at the sheet and the rule
            # is not. Only where they said nothing does the orientation rule decide.
            if c.get("angle") is not None:
                angle = float(c["angle"])
            elif c["ref"] in aangles:
                angle = aangles[c["ref"]]
            else:
                angle = _angle_for(c.get("orient"), geom.get(c["model"]) or {})
            inst = design.add_instance(db_uu.LCVName(lib, cell, "symbol"), at, name=c["ref"],
                                       angle=angle)
            if c.get("value_param") and c.get("value"):
                _set_param(inst, c["value_param"], c["value"])
            for key, v in (c.get("fields") or {}).items():
                _set_prop(inst, key, str(v))
            placed[c["ref"]] = inst
        drawn = _draw_nets(design, req["components"], placed)
        layer = db_uu.LayerId(ADS_DEVICE_LAYER)
        for title, x0, y0, x1, y1 in frames:
            design.add_rectangle(layer, (x0, y0), (x1, y1))
            design.add_text(layer, title, (x0, y1 + 0.6), SYMBOL_FONT, TB_FONT_H * 1.4,
                            db_uu.TextAlignment.LOWER_LEFT)
        tr.commit()
    design.save_design()
    return {"components": len(req["components"]), "generated_symbols": generated,
            "frames": len(frames)} | drawn


def read_schematic(req: dict) -> dict:
    design = _design(req, "schematic", READ)
    comps = []
    for inst in design.instances:
        if inst.cell_name in SIM_CELLS:
            continue
        pins = {}
        for term in inst.inst_terms:
            key = str(term.term_number) if term.is_numbered else term.term_name
            net = term.net.name if term.net is not None else ""
            pins[key] = "GND" if net in GROUND_NETS else net
        # an R/L/C cell's value is the parameter named after the cell: ads_rflib:L carries both
        # "L" and an "R" (its series resistance), so scanning R, L, C in order reads the wrong one
        value = ""
        for p in ([inst.cell_name] if inst.cell_name in ("R", "L", "C") else ["R", "L", "C"]):
            try:
                value = inst.parameters[p].value
                if value:
                    break
            except Exception:
                pass
        fields = {}
        try:
            for prop in inst.props:
                fields[prop.name] = str(prop.value)
        except Exception:
            pass
        comps.append({"ref": inst.name, "value": value, "model": f"{inst.library_name}:{inst.cell_name}",
                      "fields": fields, "pins": pins})
    return {"components": comps}


def pin_positions(req: dict) -> dict:
    """Where every pin of every placed component sits on the sheet.

    A part is placed well when it sits beside the pin it serves: a decoupling capacitor next to
    the VCC pin needs a wire a millimetre long, the same capacitor in a grid across the sheet
    needs a label. The caller cannot know where a pin lands, because that depends on the
    symbol's own geometry, so it asks."""
    design = _design(req, "schematic", READ)
    out: dict[str, dict[str, list]] = {}
    for inst in design.instances:
        if inst.cell_name == "GROUND":
            continue
        pins = {}
        for term in inst.inst_terms:
            key = str(term.term_number) if term.is_numbered else term.term_name
            for pin in term.inst_pins:
                x, y = _xy(pin.snap_point)
                pins[key] = [x, y]
        if pins:
            out[inst.name] = pins
    return {"pins": out}


def set_fields(req: dict) -> dict:
    """Annotations go to props; a key naming one of the cell's PARAMETERS is the
    component's simulated value and goes there instead.

    An R/L/C cell's value is the parameter named after the cell, and that is what the
    netlist and every check read. Writing "L" as a prop created a second, inert field
    called L beside a component that still carried its old inductance: the schematic
    said one thing and the simulation did another, with nothing to show for it.
    """
    de, _ = _de()
    design = _design(req, "schematic", EDIT)
    changed = {"parameters": [], "fields": []}
    with de.db.Transaction(design) as tr:
        inst = design.instances[req["ref"]]
        try:
            params = set(inst.parameters.keys())
        except Exception:
            params = set()
        for key, v in req["fields"].items():
            if key in params:
                _set_param(inst, key, str(v))
                changed["parameters"].append(key)
            else:
                _set_prop(inst, key, str(v))
                changed["fields"].append(key)
        tr.commit()
    design.save_design()
    return {"ref": req["ref"], **changed}


# ── the board (stage 4) ───────────────────────────────────────────────────────
# ADS keeps a board in two places: a *substrate* (the stackup Momentum and PIPro read) and the
# *layout* view (the copper). The stackup's conductor layers are bound to drawing layers by
# number, so a trace drawn on "cond2" is the copper of whichever stack layer carries number 2.

SUBSTRATE = "adsflow_stack"
STD_CONDUCTOR_LAYERS = ("cond", "cond2")        # the standard ADS tech's two conductor layers


def _tech(req: dict, ws):
    """The library's layout technology, created on first use. A new library has none, and
    ``lib.tech`` raises until ``create_layout_tech_std_ads`` has run."""
    de, _ = _de()
    lib = ws.open_library(_library(req, ws))
    try:
        return lib, lib.tech
    except Exception:
        lib.create_layout_tech_std_ads("millimeter", 1000)
        return lib, lib.tech


def _layer_ids(tech, conductors: list[str]) -> dict[str, object]:
    """A drawing LayerId per conductor layer of the stackup. The first two use the standard
    tech's own conductor layers; deeper ones get a physical layer of their own."""
    _, db_uu = _de()
    purpose = tech.find_purpose("drawing").number
    ids = {}
    for i, name in enumerate(conductors):
        if i < len(STD_CONDUCTOR_LAYERS):
            layer = tech.find_layer(STD_CONDUCTOR_LAYERS[i])
        else:
            layer = tech.find_layer(name)
            if layer is None:
                layer = tech.create_physical_layer(name, 100 + i)
        ids[name] = db_uu.LayerId(layer.number, purpose)
    return ids


def _layer_numbers(tech, conductors: list[str]) -> dict[str, int]:
    return {n: (tech.find_layer(STD_CONDUCTOR_LAYERS[i]).number if i < len(STD_CONDUCTOR_LAYERS)
                else tech.find_layer(n).number) for i, n in enumerate(conductors)}


def _build_substrate(lib, stackup: list[dict], numbers: dict[str, int]) -> dict:
    """The stackup as an ADS substrate: dielectrics as materials, conductors as layers bound to
    the drawing layer they are routed on, and a plated via through the whole board."""
    import keysight.ads.subst as s
    from keysight.ads.de import tech as detech
    # seed the library with Keysight's material catalogue (FR_4, Copper, Rogers, ...) so a
    # stackup may name any of them
    s.save_materials(str(Path(lib.path) / "materials.matdb"), s.copy_predefined_materials())
    if s.substrate_exists(lib, SUBSTRATE):
        s.delete_substrate(lib, SUBSTRATE)
    sub = s.create_substrate_from_template(lib, SUBSTRATE)
    sub.interfaces[0].remove_cover()            # an open board, not a shielded box

    dielectrics = [l for l in stackup if l["role"] == "dielectric"]
    conductors = [l for l in stackup if l["role"] == "conductor"]
    # the template gives one dielectric and one conductor; add what the stackup needs beyond that
    for _ in range(len(dielectrics) - len(sub.materials) + 1):
        sub.insert_material_and_interface_below(len(sub.materials) - 1)
    for i, d in enumerate(dielectrics):
        m = sub.materials[i]
        m.material_name, m.thickness, m.thickness_unit = d["material"], d["thickness_mm"], s.Unit.MILLIMETER
    for i, c in enumerate(conductors):
        layer = sub.layers[i] if i < len(sub.layers) else sub.insert_layer(i + 1, detech.ProcessRole.CONDUCTOR)
        layer.layer_number = numbers[c["name"]]
        layer.material_name, layer.thickness = c["material"], c["thickness_mm"]
        layer.thickness_unit = s.Unit.MILLIMETER
    if len(conductors) > 1:
        via = sub.insert_conductor_via(1, len(sub.interfaces) - 1)
        via.material_name = conductors[0]["material"]
    s.save_substrate(lib, SUBSTRATE)
    return {"substrate": SUBSTRATE,
            "layers": [(l.layer_number, l.material_name, l.thickness) for l in sub.layers]}


def start_board(req: dict) -> dict:
    """req: workspace, library, cell, stackup [{name, role, thickness_mm, material}], outline
    [[x, y]]. Creates the substrate and an empty layout view with the board outline."""
    de, db_uu = _de()
    ws = _workspace(req)
    lib, tech = _tech(req, ws)
    conductors = [l["name"] for l in req["stackup"] if l["role"] == "conductor"]
    numbers = _layer_numbers(tech, conductors) if len(conductors) <= len(STD_CONDUCTOR_LAYERS) else {}
    if not numbers:                              # deeper boards need their own physical layers
        _layer_ids(tech, conductors)
        numbers = _layer_numbers(tech, conductors)
    subst = _build_substrate(lib, req["stackup"], numbers)

    design = _design(req, "layout", REPLACE, create=True)
    with de.db.Transaction(design) as tr:
        design.clear_design()
        outline = [tuple(p) for p in req["outline"]]
        if outline:
            ids = _layer_ids(tech, conductors)
            design.add_polygon(ids[conductors[0]], outline)   # the board edge, as drawn copper
        tr.commit()
    design.save_design()
    return {"substrate": subst, "outline_points": len(req["outline"]), "conductors": conductors}


def place(req: dict) -> dict:
    """req: ..., placements [{ref, x_mm, y_mm, angle, side, model}]. Places each component's
    layout view. A component whose cell has no layout view is reported, not guessed at."""
    de, db_uu = _de()
    design = _design(req, "layout", EDIT, create=True)
    placed, missing = [], []
    with de.db.Transaction(design) as tr:
        for p in req["placements"]:
            lib, cell = p["model"].split(":", 1)
            if not de.cellview_exists(lib, cell, "layout"):
                missing.append({"ref": p["ref"], "model": p["model"]})
                continue
            existing = None
            try:
                existing = design.instances[p["ref"]]
            except Exception:
                pass
            if existing is not None:
                existing.delete_object()                      # a move is a replace
            angle = float(p.get("angle") or 0.0)
            inst = design.add_instance(db_uu.LCVName(lib, cell, "layout"),
                                       (float(p["x_mm"]), float(p["y_mm"])), name=p["ref"], angle=angle)
            if (p.get("side") or "top") == "bottom":
                try:
                    inst.orient = db_uu.Orientation.MX
                except Exception:
                    pass                                      # mirrored placement is cosmetic here
            placed.append(p["ref"])
        tr.commit()
    design.save_design()
    return {"placed": placed, "without_footprint": missing}


def add_copper(req: dict) -> dict:
    """req: ..., conductors [name], traces [{net, layer, points, width_mm}], vias [{net, x_mm,
    y_mm, drill_mm, pad_mm}], pours [{net, layer, outline}]."""
    de, db_uu = _de()
    ws = _workspace(req)
    _, tech = _tech(req, ws)
    ids = _layer_ids(tech, req["conductors"])
    design = _design(req, "layout", EDIT, create=True)
    counts = {"traces": 0, "vias": 0, "pours": 0}
    with de.db.Transaction(design) as tr:
        for t in req.get("traces") or []:
            if t["layer"] not in ids:
                raise ValueError(f"trace on unknown layer {t['layer']!r}; the stackup has {list(ids)}")
            design.add_path(ids[t["layer"]], [tuple(p) for p in t["points"]], width=float(t["width_mm"]))
            counts["traces"] += 1
        for p in req.get("pours") or []:
            if p["layer"] not in ids:
                raise ValueError(f"pour on unknown layer {p['layer']!r}; the stackup has {list(ids)}")
            design.add_polygon(ids[p["layer"]], [tuple(q) for q in p["outline"]])
            counts["pours"] += 1
        for i, v in enumerate(req.get("vias") or []):
            ps = tech.create_padstack(f"adsflow_via_{v['drill_mm']:g}_{v['pad_mm']:g}".replace(".", "p"))
            design.add_through_via(ps, (float(v["x_mm"]), float(v["y_mm"])), name=f"V{i + 1}")
            counts["vias"] += 1
        tr.commit()
    design.save_design()
    return counts


def read_board(req: dict) -> dict:
    """The layout as ADS holds it: placed footprints and how much copper is on each layer."""
    de, db_uu = _de()
    design = _design(req, "layout", READ)
    placements, vias = [], []
    for inst in design.instances:
        x, y = _xy(inst.origin) if hasattr(inst, "origin") else (0.0, 0.0)
        if isinstance(inst, db_uu.PCBVia):        # a via is an instance too (ads_builtin:via)
            vias.append({"name": inst.name, "x_mm": x, "y_mm": y})
            continue
        placements.append({"ref": inst.name, "model": f"{inst.library_name}:{inst.cell_name}",
                           "x_mm": x, "y_mm": y})
    shapes: dict[str, int] = {}
    for sh in design.shapes:
        key = str(getattr(sh, "shape_type", "")) or type(sh).__name__
        shapes[key] = shapes.get(key, 0) + 1
    return {"placements": placements, "vias": vias, "shapes": shapes}


_TB_NOTE = [
    "adsflow switched power-stage testbench - OPEN LOOP.",
    "Gates VGH*/VGL* are fixed-duty pulse sources, interleaved by T/phases; the duty is solved outside ADS.",
    "Switches SHS*/SLS* are SDD2P gate-controlled conductances (I = Vds * gate/Rds_on);",
    "Coss is CSW*; body diodes are DLS* (low side) and DHS* (high side).",
    "There is NO controller on this sheet: regulation, load transient, loop gain, start-up and",
    "faults are run by adsflow's own converter model, not by ADS.",
]

# ── testbench sheet layout ────────────────────────────────────────────────────
# The testbench used to be placed on a blind 10-wide grid in list order: column
# k % 10, row k // 10. Connectivity is by net label, so the sheet was readable only
# by reading every label -- the input, the switches and the load could be anywhere,
# and a reviewer could not see the converter in it at all. Place by FUNCTION instead,
# left to right along the signal path, so the sheet reads the way the power flows.

# (column, title). A component lands in the first column whose pattern its name matches.
TB_COLUMNS = [
    (r"^(VIN|RSRC|LSRC)$",            "1. source"),
    (r"^(CIN|RIN|LIN)\d*[ab]?$",      "2. input bank"),
    (r"^(LHOT|RHOT|CVIC)$",           "3. to the IC pin"),
    (r"^(VDRV|DBOOT|CBOOT|RBLEED)",   "4. gate supply / bootstrap"),
    (r"^(VGH|VGL)",                   "5. gate drive"),
    (r"^(SHS|SLS|DHS|DLS|CSW)",       "6. switches"),
    (r"^(RSWP|LSWP|VSWP)",            "7. switch-node path"),
    (r"^(L\d+|RDCR)",                 "8. inductor"),
    (r"^(COUT|ROUT|LOUT)\d*[ab]?$",   "9. output bank"),
    (r"^(ROUTP|LOUTP|VOUTP)$",        "10. output path"),
    (r"^(RLOAD|ILOAD)",               "11. load"),
    (r"^(RGNDP|LGNDP|VGNDP)$",        "12. ground return"),
]
TB_SUB_W = 3.6          # mm between sub-columns inside one functional block
TB_GAP   = 3.0          # extra mm between functional blocks
TB_ROW_H = 4.0
TB_MAX_ROWS = 14        # a bank taller than this wraps into another sub-column
TB_FONT_H   = 1.1       # mm: heading and note text height


SEC_PAD = 2.2           # mm of clear space between a frame and the parts inside it
SEC_GAP = 6.0           # mm between one frame and the next


def _section_plan(names: list, sections: dict, order: list, measure=None,
                  row2: list | None = None) -> tuple:
    """Lay the sheet out one FRAME per section, left to right in ``order``.

    Section membership is decided by whoever built the circuit and arrives with the
    request; nothing here guesses it from a name. A section the order does not mention
    still gets a frame, at the end, so a part cannot vanish because the caller forgot it.

    Returns ({name: (x, y)}, [(title, x0, y0, x1, y1)]).
    """
    groups: dict = {}
    for n in names:
        groups.setdefault(sections.get(n, "Unassigned"), []).append(n)
    row2 = list(row2 or [])
    first = [t for t in order if t in groups and t not in row2]
    second = [t for t in row2 if t in groups]
    second += [t for t in sorted(groups) if t not in first and t not in second]
    pos, frames = {}, []
    # the power path across the top, feedback and housekeeping on a second row beneath it
    for row_titles, y_base in ((first, 0.0), (second, None)):
        if y_base is None:
            lowest = min((f[2] for f in frames), default=0.0)
            y_base = lowest - TB_ROW_H * 2
        x = 0.0
        for title in row_titles:
            members = groups[title]
            n = len(members)
        # Shape each block roughly square instead of stacking it fourteen deep. Rendering
        # the sheet and looking at it showed every section as a 1:8 ribbon of parts -- it
        # passed every geometric check and still read as a parts bin, because nothing
        # about a column of twenty-seven boxes says "converter". A cell is TB_SUB_W wide
        # and TB_ROW_H tall, so rows*TB_ROW_H == cols*TB_SUB_W gives the square.
            rows = max(1, min(TB_MAX_ROWS, round(math.sqrt(n * TB_SUB_W / TB_ROW_H)) or 1))
            cols = (n + rows - 1) // rows
        # Filled across then down, so a part's neighbour is the next one along the signal
        # path rather than the next one that happened to be added.
            for i, nm in enumerate(members):
                pos[nm] = (x + (i % cols) * TB_SUB_W,
                           y_base - (i // cols) * TB_ROW_H)
            width = (cols - 1) * TB_SUB_W
        # A frame narrower than its own title puts that title across its neighbour's, which
        # is the "text stacked on top of each other" this layout exists to stop. A section
        # of four parts is one column wide and "Auxiliary Power" is far wider than that, so
        # the frame is widened to hold its label rather than the label left to overflow.
            if measure is not None:
                need = measure(title) + 2 * SEC_PAD
                width = max(width, need - 2 * SEC_PAD)
            used_rows = (n + cols - 1) // cols
            frames.append((title, x - SEC_PAD,
                           y_base - (used_rows - 1) * TB_ROW_H - SEC_PAD,
                           x + width + SEC_PAD, y_base + SEC_PAD))
            x += width + TB_SUB_W + SEC_GAP
    return pos, frames


# A net joining more than this many parts is a rail, not a signal. Rails touch almost
# everything, so letting them pull would drag the whole sheet into one ball and say
# nothing about which parts belong together.
RELAX_MAX_NET = 6


def _neighbours(placed: list, max_net: int = RELAX_MAX_NET) -> dict:
    """Which parts share a net with which, ignoring ground and the rails."""
    nets: dict = {}
    for e in placed:
        for net in (e.get("pins") or {}).values():
            if not net or net in GROUND_NETS:
                continue
            nets.setdefault(net, []).append(e["name"])
    out: dict = {}
    for members in nets.values():
        if not (2 <= len(members) <= max_net):
            continue
        for a in members:
            out.setdefault(a, set()).update(x for x in members if x != a)
    return out


def _relax(pos: dict, placed: list, sections: dict, roles: dict | None = None,
           repeats: dict | None = None, rounds: int = 12) -> tuple:
    """Put each part near the parts it is wired to, without moving any part outside its
    section or letting two parts collide.

    Every good reference schematic does one thing the generated sheets did not: a part
    sits beside the node it serves. The compensation network is drawn AT the compensation
    pin; the input capacitors hang directly under the input node; the feedback divider
    runs between the output and ground. Proximity carries meaning, so a reader can use it.

    A grid in insertion order carries none, which is why the sheet read as a parts bin
    however neatly it was framed. This keeps the grid SLOTS exactly as they were -- so
    nothing can overlap and no frame changes size -- and only decides which part goes in
    which slot, swapping any two in the same section whenever that shortens the wiring
    between them. It is a greedy pass at an assignment problem, not an optimum, and it
    stops when a full round finds no improving swap.
    """
    roles = roles or {}
    nbrs = _neighbours(placed)
    if not nbrs:
        return pos, {"repeat_groups": 0, "repeat_parts_aligned": 0, "repeat_parts_unaligned": []}
    pos = dict(pos)
    by_section: dict = {}
    for name in pos:
        by_section.setdefault(sections.get(name, ""), []).append(name)

    def cost(name, at=None):
        x, y = at or pos[name]
        total = 0.0
        for other in nbrs.get(name, ()):
            if other not in pos:
                continue
            ox, oy = pos[other]
            total += abs(x - ox) + abs(y - oy)       # manhattan: wires run orthogonally
        return total

    # Sections that are the same circuit must be drawn the same way. Every reference
    # draws repeated phases identically, and the first pass at this broke that: the two
    # phase legs came out in different slot orders because each was optimised alone, so
    # the one thing a reader could previously tell at a glance -- that these are two
    # copies of one circuit -- was lost in exchange for shorter wire.
    mirrored = _twins(by_section, repeats)
    role_of = _role_fn(roles)

    for _ in range(rounds):
        improved = False
        for members in by_section.values():
            for i in range(len(members)):
                for j in range(i + 1, len(members)):
                    a, b = members[i], members[j]
                    if a not in nbrs and b not in nbrs:
                        continue
                    pa, pb = pos[a], pos[b]
                    before = cost(a) + cost(b)
                    after = cost(a, pb) + cost(b, pa)
                    if after < before - 1e-9:
                        pos[a], pos[b] = pb, pa
                        improved = True
        if not improved:
            break

    # and then force the repeats to match the first of their kind, part for part
    for group in mirrored.values():
        lead, rest = group[0], group[1:]
        rank = _ranks(pos, by_section[lead], role_of)
        for sec in rest:
            slots = sorted((pos[n] for n in by_section[sec]),
                           key=lambda q: (-q[1], q[0]))
            keyed = sorted(by_section[sec], key=lambda n: rank.get(role_of(n), 1e9))
            for name, slot in zip(keyed, slots):
                pos[name] = slot
    return pos, _alignment(pos, by_section, mirrored, role_of)


def _twins(by_section: dict, repeats: dict | None) -> dict:
    """Which sections are copies of one circuit: {group: [sections]}, groups of two or more.

    From the builder when it says so. The trailing-digit rule is the fallback for a caller
    that records nothing, and it is only half right: a section called "Phase 2" does end
    in its index, but a part called RGH2A carries it in the middle, which is why the
    parts' roles come from the builder too (see _role_fn)."""
    twins: dict = {}
    if repeats:
        for sec in by_section:
            if repeats.get(sec):
                twins.setdefault(repeats[sec], []).append(sec)
    else:
        for sec in by_section:
            base = re.sub(r"\d+$", "", sec).strip()
            if base != sec.strip():
                twins.setdefault(base, []).append(sec)
    return {b: sorted(v) for b, v in twins.items() if len(v) > 1}


def _role_fn(roles: dict | None):
    """What a part is within its repeated section, or None if nobody knows.

    None rather than a guess when the builder supplied roles and this part is not among
    them: the part is then reported as unaligned instead of being filed somewhere
    plausible and wrong, which is how the trailing-digit rule failed."""
    def role_of(name: str):
        if roles:
            return roles.get(name)
        return re.sub(r"\d+$", "", name)
    return role_of


def _ranks(pos: dict, members: list, role_of) -> dict:
    """role -> its slot index in ``members``, slots read top row first, left to right."""
    order = sorted(members, key=lambda n: (-pos[n][1], pos[n][0]))
    return {role_of(n): i for i, n in enumerate(order) if role_of(n) is not None}


def _alignment(pos: dict, by_section: dict, mirrored: dict, role_of) -> dict:
    """How well each repeated section matches the first of its kind, measured from where
    each part ENDED UP against the slot its counterpart holds in the lead.

    Counting the parts whose key was merely recognised overstates it badly: on the sheet
    this replaced it reported 21 of 27 where only 4 of 27 had actually landed in their
    counterpart's place, because six unkeyed parts sort to the end and shift every slot
    after them."""
    report = {"repeat_groups": len(mirrored), "repeat_parts_aligned": 0,
              "repeat_parts_unaligned": []}
    for group in mirrored.values():
        lead, rest = group[0], group[1:]
        rank = _ranks(pos, by_section[lead], role_of)
        for sec in rest:
            placed_order = sorted(by_section[sec], key=lambda n: (-pos[n][1], pos[n][0]))
            for j, n in enumerate(placed_order):
                if rank.get(role_of(n)) == j:
                    report["repeat_parts_aligned"] += 1
                else:
                    report["repeat_parts_unaligned"].append(n)
    report["repeat_parts_unaligned"].sort()
    return report


# ── arranging a section: the rail and its shunts, then the clusters ──
# Every good reference draws the current path as a rail running left to right, with the
# series parts in it and the shunt parts hanging below the node they sit on, upright, side
# by side, down to a ground symbol; the parts that work together sit together; and the
# whitespace falls between those clusters. The core derives the rail, the chains and the
# clusters (core/arrangement.py) and sends them as plain data; this turns them into
# coordinates. Lengths are schematic units, in which a two-pin symbol is 1.0 pin to pin.
RAIL_PITCH = 3.0        # between the shunt columns under one node
CHAIN_GAP = 1.0         # from one chain member's bottom pin to the next one's top pin
SPINE_LEAD = 1.5        # from a node's last column to the first pin of the spine part after it
NODE_GAP = 1.5          # from a spine part's far pin to the next node's first column
PARALLEL_DROP = 2.0     # a part in parallel with a spine part sits this far under it
CLUSTER_PITCH = 3.0     # between the parts of one cluster
CLUSTER_GAP = 4.5       # between clusters
BAND_GAP = 4.5          # between the rail band and the clusters, and between cluster rows
MAX_ROW_W = 36.0        # a row of clusters wraps past this width
MAX_COLUMNS = 8         # a bank wider than this under one node wraps into another row
PIN_LEAD = 1.5          # from an IC pin to the first part hanging from it
PIN_PITCH = 2.5         # between the parts hanging from one pin, along its row
# A part's label is not in its bbox (measured on ADS 2026: inst.bbox is the bare symbol,
# 1.00 x 0.25 for a C), so how far labels reach is not known from here and the pitches
# above are conservative rather than measured. Tighten them once read_sheet sees labels.


def _anchor(geom: dict, model: str, pin: str, at: tuple, angle: float) -> tuple:
    """The origin that puts ``pin`` of a symbol at ``at`` when it is drawn at ``angle``."""
    off = (geom.get(model) or {}).get(pin)
    if off is None:
        return at
    dx, dy = _rotate(off, angle)
    return (at[0] - dx, at[1] - dy)


def _pin_at(geom: dict, model: str, pin: str, origin: tuple, angle: float) -> tuple:
    off = (geom.get(model) or {}).get(pin)
    if off is None:
        return origin
    dx, dy = _rotate(off, angle)
    return (origin[0] + dx, origin[1] + dy)


def _rail_block(lay: dict, parts: dict, geom: dict, boxes: dict | None = None,
                sides: dict | None = None) -> tuple:
    """One section's rail along y = 0: (pos, angles, width, depth, rise), origin at the
    left; ``rise`` is how far the block reaches above the rail line.

    Node by node: the shunt chains hang in columns, each member's top pin a CHAIN_GAP under
    the one above and the first on the rail line; then the spine part to the next node lies
    on the rail with its left pin SPINE_LEAD past the last column. A switch is a two-port
    box ADS draws its own way: it is placed by its path pins and never turned.
    """
    pos, angles = {}, {}
    boxes = boxes or {}
    x, lowest, rise = 0.0, 0.0, 0.0
    spine, nodes = lay["spine"], lay["nodes"]
    periphery = lay.get("periphery") or {}
    for i, node in enumerate(nodes):
        chains = lay["shunts"].get(node, [])
        # a bank wider than MAX_COLUMNS wraps into further rows under the same node, as
        # a reference draws a bank of thirty: six to a row, a trunk per row
        tallest = 0.0
        for j, chain in enumerate(chains):
            col, row = j % MAX_COLUMNS, j // MAX_COLUMNS
            cx, y_top = x + col * RAIL_PITCH, -row * (tallest + 2.5) if row else 0.0
            if row == 0:
                tallest = max(tallest, sum(1.0 + CHAIN_GAP for _ in chain))
            for m in chain:
                e = parts[m["name"]]
                g = geom.get(e["model"]) or {}
                angle = 0.0 if (e.get("kind") == "Switch" or len(g) != 2) else \
                    _angle_for({"axis": "vertical", "bottom_pin": m["bottom_pin"]}, g)
                origin = _anchor(geom, e["model"], m["top_pin"], (cx, y_top), angle)
                pos[m["name"]], angles[m["name"]] = origin, angle
                _, yb = _pin_at(geom, e["model"], m["bottom_pin"], origin, angle)
                lowest = min(lowest, yb)
                y_top = yb - CHAIN_GAP
        if chains:
            x += (min(len(chains), MAX_COLUMNS) - 1) * RAIL_PITCH
        if i < len(spine):
            s = spine[i]
            e = parts[s["name"]]
            g = geom.get(e["model"]) or {}
            x += SPINE_LEAD
            if s.get("kind") == "IC":
                # The rail passes through the IC: in at its left pin, out at its right.
                # The left pin sits on the rail line, so the rail runs straight into it
                # and -- from a symbol drawn with SW level with VIN -- straight out to
                # the inductor. What the symbol has above that pin rises above the
                # line, and the frame is told how far. The pins' parts hang beside it;
                # the rail continues after them.
                bpos, bang, bl, br, bu, bd = _ic_block(s["name"], periphery.get(s["name"], {}),
                                                       parts, geom, boxes, sides)
                _, py = g.get(str(s["left_pin"]), (0.0, 0.0))
                origin = (_snap(x + bl), _snap(-py))        # an IC sits on the grid, so its pins do
                pos[s["name"]], angles[s["name"]] = origin, 0.0
                for n, (dx, dy) in bpos.items():
                    pos[n] = (origin[0] + dx, origin[1] + dy)
                angles.update(bang)
                rise = max(rise, bu - py)
                lowest = min(lowest, -py - bd)
                x = x + bl + br + NODE_GAP
                continue
            angle = 0.0 if (e.get("kind") == "Switch" or len(g) != 2) else \
                _angle_for({"axis": "horizontal", "left_pin": s["left_pin"]}, g)
            origin = _anchor(geom, e["model"], s["left_pin"], (x, 0.0), angle)
            pos[s["name"]], angles[s["name"]] = origin, angle
            xr, _ = _pin_at(geom, e["model"], s["right_pin"], origin, angle)
            # a part in parallel with this spine part shadows it, lying underneath
            for p in lay["parallel"]:
                if (p["left_net"], p["right_net"]) != (nodes[i], nodes[i + 1]):
                    continue
                pe = parts[p["name"]]
                pg = geom.get(pe["model"]) or {}
                left_pin = next((k for k, v in (pe.get("pins") or {}).items()
                                 if v == p["left_net"]), "1")
                pangle = 0.0 if len(pg) != 2 else \
                    _angle_for({"axis": "horizontal", "left_pin": left_pin}, pg)
                porigin = _anchor(geom, pe["model"], left_pin, (x, -PARALLEL_DROP), pangle)
                pos[p["name"]], angles[p["name"]] = porigin, pangle
                lowest = min(lowest, -PARALLEL_DROP - 0.5)
            x = max(xr, x + 1.0) + NODE_GAP
    return pos, angles, x, -lowest, rise


def _extent(model: str, geom: dict, boxes: dict) -> tuple:
    """(left, right, up, down): how far a symbol reaches from its origin.

    The union of the measured box and the pins, plus a margin. The box alone is the
    body: for a generated symbol the leads and pin figures reach a unit past it on each
    side, and the first instance placed by the box alone stood that unit outside its
    frame. The margin is for the title drawn above the body.
    """
    pts = list((geom.get(model) or {}).values())
    if model in boxes:
        bx0, by0, bx1, by1 = boxes[model]
        pts += [(bx0, by0), (bx1, by1)]
    if not pts:
        pts = [(0.0, 0.0), (1.0, 0.0)]
    x0, x1 = min(q[0] for q in pts), max(q[0] for q in pts)
    y0, y1 = min(q[1] for q in pts), max(q[1] for q in pts)
    m = 0.5
    return max(0.0, -x0) + m, max(0.0, x1) + m, max(0.0, y1) + m, max(0.0, -y0) + m


def _ic_block(ic: str, hang: dict, parts: dict, geom: dict, boxes: dict,
              sides: dict | None = None) -> tuple:
    """An IC with its pins' parts: (pos, angles, left, right, up, down), the IC at the
    origin, extents from it. ``sides`` ({model: {pin: side}}) comes from the symbol's
    plan: a bottom pin's parts hang in a column beneath it, and every bottom pin keeps
    the room under it for a ground symbol.

    Each pin's parts run in a row away from the IC at the pin's height, PIN_LEAD from the
    pin and PIN_PITCH apart, each standing upright with its near pin on the row so the
    row is a clear wire from the pin to every part on it, and its far end a unit below --
    where a ground symbol or a label goes. That is how a reference draws the compensation
    at COMP and the divider at FB: at the pin, read in one glance. The IC itself is never
    turned.
    """
    e = parts[ic]
    g = geom.get(e["model"]) or {}
    left, right, up, down = _extent(e["model"], geom, boxes)
    pin_side = (sides or {}).get(e["model"]) or {}
    for pin, (px, py) in g.items():
        if pin_side.get(str(pin)) == "bottom":
            down = max(down, -py + 1.5)
    pos, angles = {}, {}
    for pin, row in hang.items():
        px, py = g.get(str(pin), (0.0, 0.0))
        bottom = pin_side.get(str(pin)) == "bottom"
        side = -1.0 if px <= 0.0 else 1.0
        for j, m in enumerate(row):
            pe = parts[m["name"]]
            pg = geom.get(pe["model"]) or {}
            at = (px, py - PIN_LEAD - j * PIN_PITCH) if bottom else \
                (px + side * (PIN_LEAD + j * PIN_PITCH), py)
            angle = 0.0 if len(pg) != 2 else \
                _angle_for({"axis": "vertical", "bottom_pin": m["far_pin"]}, pg)
            origin = _anchor(geom, pe["model"], m["near_pin"], at, angle)
            pos[m["name"]], angles[m["name"]] = origin, angle
            _, yb = _pin_at(geom, pe["model"], m["far_pin"], origin, angle)
            if not bottom:
                reach = abs(at[0]) + 1.0
                if side < 0:
                    left = max(left, reach)
                else:
                    right = max(right, reach)
            down = max(down, -yb + 1.0)
    return pos, angles, left, right, up, down


def _cluster_block(members: list, groups: dict, index: dict, parts: dict | None = None,
                   geom: dict | None = None, boxes: dict | None = None) -> tuple:
    """The clusters of a section's remaining parts: (pos, width, depth), origin top-left.

    One cluster per declared group, in the order the builder added them; a row for three
    parts or fewer, a near-square block otherwise; CLUSTER_GAP between clusters and a new
    row of them past MAX_ROW_W. The whitespace is between the groups, which is the thing
    a uniform grid cannot express.

    Each slot is sized for the part in it. A two-pin part is a unit long; a generated
    symbol -- a cell's instance on the sheet above -- reaches several units each way from
    its origin, and a slot sized for the first put the second through its frame.
    """
    parts, geom, boxes = parts or {}, geom or {}, boxes or {}

    def extent(name):
        return _extent((parts.get(name) or {}).get("model", ""), geom, boxes)

    by_group: dict = {}
    for n in members:
        by_group.setdefault(groups.get(n, "ungrouped"), []).append(n)
    blocks = sorted(by_group.items(), key=lambda kv: min(index[n] for n in kv[1]))
    pos, x, y, row_h, width = {}, 0.0, 0.0, 0.0, 0.0
    for _, names in blocks:
        ext = {n: extent(n) for n in names}
        # a part turned upright at placement is a unit tall, so a unit is the floor
        wide = max(1.0, max(l + r for l, r, _, _ in ext.values()))
        tall = max(1.0, max(u + d for _, _, u, d in ext.values()))
        cw, ch = max(CLUSTER_PITCH, wide + 1.0), max(CLUSTER_PITCH, tall + 1.0)
        n = len(names)
        cols = n if n <= 3 else math.ceil(math.sqrt(n))
        rows = math.ceil(n / cols)
        w, h = (cols - 1) * cw + wide, (rows - 1) * ch + tall
        if x > 0 and x + w > MAX_ROW_W:
            x, y, row_h = 0.0, y - row_h - BAND_GAP, 0.0
        for i, name in enumerate(names):
            left, _, up, _ = ext[name]
            pos[name] = (x + (i % cols) * cw + left, y - (i // cols) * ch - up)
        x += w + CLUSTER_GAP
        width = max(width, x - CLUSTER_GAP)
        row_h = max(row_h, h)
    return pos, width, -(y - row_h)


def _arrange(names: list, sections: dict, order: list, row2: list, placed: list,
             geom: dict, layout: dict, groups: dict, measure=None,
             boxes: dict | None = None, sides: dict | None = None) -> tuple:
    """Lay the sheet out one frame per section, the rail of each power section across the
    top of its frame and its clusters beneath, the sections in two rows as _section_plan
    puts them. Returns ({name: (x, y)}, [(title, x0, y0, x1, y1)], {name: angle}); the
    angle is given for every part placed by its pins, and the caller leaves those alone.
    A row's frames share one top, high enough for whatever rises above the rail lines
    (an IC placed by its VIN pin has its body above the line).
    """
    parts = {e["name"]: e for e in placed}
    index = {n: i for i, n in enumerate(names)}
    by_sec: dict = {}
    for n in names:
        by_sec.setdefault(sections.get(n, "Unassigned"), []).append(n)
    row2 = list(row2 or [])
    first = [t for t in order if t in by_sec and t not in row2]
    second = [t for t in row2 if t in by_sec]
    second += [t for t in sorted(by_sec) if t not in first and t not in second]

    def section_block(title):
        """One section on its own, its rail line at y = 0: (block, angles, width, depth, rise)."""
        members = by_sec[title]
        lay = layout.get(title)
        block, block_angles, w, depth, rise = {}, {}, 0.0, 0.0, 0.0
        if lay:
            block, block_angles, w, depth, rise = _rail_block(lay, parts, geom, boxes, sides)
            # ICs with parts on their pins that are not in the rail -- the controller,
            # a regulator -- are blocks of their own beneath it, one after another
            bx = 0.0
            for ic, hang in (lay.get("periphery") or {}).items():
                if ic in block:
                    continue
                bpos, bang, bl, br, bu, bd = _ic_block(ic, hang, parts, geom, boxes, sides)
                top = -depth - (BAND_GAP if block else 0.0)
                origin = (_snap(bx + bl), _snap(top - bu))
                block[ic] = origin
                for n, (dx, dy) in bpos.items():
                    block[n] = (origin[0] + dx, origin[1] + dy)
                block_angles[ic] = 0.0
                block_angles.update(bang)
                bx += bl + br + CLUSTER_GAP
                w = max(w, bx - CLUSTER_GAP)
                depth = max(depth, -(top - bu - bd))
        rest = [n for n in members if n not in block]
        if rest:
            cpos, cw, cd = _cluster_block(rest, groups, index, parts, geom, boxes)
            drop = depth + BAND_GAP if block else 0.0
            for n, (cx, cy) in cpos.items():
                block[n] = (cx, cy - drop)
            w, depth = max(w, cw), drop + cd
        width = max(w, measure(title)) if measure is not None else w
        return block, block_angles, width, depth, rise

    pos, angles, frames = {}, {}, []
    y_top = 0.0                                       # where the current row's frames begin
    for titles in (first, second):
        blocks = [(title, *section_block(title)) for title in titles]
        if not blocks:
            continue
        rise = max(b[5] for b in blocks)
        y_base = _snap(y_top - rise)                  # the row's rail lines, on the grid
        x = 0.0
        for title, block, block_angles, width, depth, _ in blocks:
            for n, (bx, by) in block.items():
                pos[n] = (x + bx, y_base + by)
            angles.update(block_angles)
            frames.append((title, x - SEC_PAD, y_base - depth - SEC_PAD,
                           x + width + SEC_PAD, y_top + SEC_PAD))
            x = _snap(x + width + 2 * SEC_PAD + SEC_GAP)  # the next frame starts on the grid
        y_top = _snap(min(f[2] for f in frames) - TB_ROW_H * 2)
    return pos, frames, angles


def _tb_section(name: str) -> str:
    """Which functional column a testbench part belongs to."""
    for pattern, title in TB_COLUMNS:
        if re.match(pattern, name):
            return title
    return "13. other"


def _tb_plan(names: list) -> tuple:
    """Lay the testbench out in two passes.

    Pass one files every component under a functional column; pass two gives each column
    only the width it needs. A capacitor bank is dozens of parts (each modelled C + ESR +
    ESL), and in one tall strip it is 300 mm of sheet nobody reads, so a column taller than
    ``TB_MAX_ROWS`` wraps into further sub-columns and the bank becomes a block.

    Returns ({name: (x, y)}, [(title, x)]).
    """
    groups = {}
    for n in names:
        for col, (pattern, title) in enumerate(TB_COLUMNS):
            if re.match(pattern, n):
                break
        else:
            col, title = len(TB_COLUMNS), "13. other"     # never silently dropped
        groups.setdefault((col, title), []).append(n)
    pos, headings, x = {}, [], 0.0
    for (col, title) in sorted(groups):
        members = groups[(col, title)]
        headings.append((title, x))
        for i, n in enumerate(members):
            pos[n] = (x + (i // TB_MAX_ROWS) * TB_SUB_W, -(i % TB_MAX_ROWS) * TB_ROW_H)
        subs = (len(members) + TB_MAX_ROWS - 1) // TB_MAX_ROWS
        x += subs * TB_SUB_W + TB_GAP
    return pos, headings


def _build_subcell(req: dict, sc: dict) -> dict:
    """One sub-sheet as its own cell: a generated symbol whose pins are the ports, and a
    schematic of the reference copy's parts with a hierarchy pin on every port net.

    The schematic is laid out and wired exactly as the sheet above is -- clusters by the
    builder's groups, nets by _draw_nets -- and then each port gets a pin figure on a
    short wire labelled with the port's name, at the frame's left edge where it touches
    nothing. The label is what joins it to the net: ADS joins same-named labels as it
    joins touching wires, which is how the rails on every sheet already connect. Confirmed
    on ADS 2026: the netlist defines the cell with those ports and a signal driven through
    an instance comes out the other side.
    """
    de, db_uu = _de()
    _library(req, _workspace(req))        # nothing can be created in a library not yet open
    pins = {str(i + 1): p for i, p in enumerate(sc["ports"])}
    _generate_symbol(req, sc["cell"], pins, pins)          # the sheet above places this
    geom, boxes = _pin_geometry(req, [e["model"] for e in sc["placed"]])
    design = _design({**req, "cell": sc["cell"]}, "schematic", REPLACE, create=True)
    with de.db.Transaction(design) as tr:
        design.clear_design()
        names = [e["name"] for e in sc["placed"]]
        measure = lambda t: design.calculate_text_width(t, TB_FONT_H * 1.4, SYMBOL_FONT)
        pos, frames, angles = _arrange(names, sc["sections"], sc["order"], [], sc["placed"],
                                       geom, {}, sc["groups"], measure=measure, boxes=boxes)
        placed_insts = {}
        for e in sc["placed"]:
            lib, cell = e["model"].split(":", 1)
            x, y = pos[e["name"]]
            angle = angles.get(e["name"])
            if angle is None:
                angle = _angle_for(e.get("orient"), geom.get(e["model"]) or {})
            inst = design.add_instance(db_uu.LCVName(lib, cell, "symbol"), (x, y),
                                       name=e["name"], angle=angle)
            for p, v in e["params"].items():
                _set_param(inst, p, v)
            placed_insts[e["name"]] = inst
        drawn = _draw_nets(design, [{"ref": e["name"], "pins": e["pins"]} for e in sc["placed"]],
                           placed_insts)
        x0 = min(f[1] for f in frames) - 4.0
        y_top = max(f[4] for f in frames)
        for i, port in enumerate(sc["ports"]):
            y = y_top - 1.0 - i * 2.0
            wire = design.add_wire([(x0, y), (x0 + 1.5, y)])
            wire.add_wire_label(port)
            fig = design.add_pin_fig_for_term_type(de.db.TermType.INPUT_OUTPUT, (x0, y))
            net = design.find_or_add_net(port)
            term = db_uu.ScalarTerm(net, port, de.db.TermType.INPUT_OUTPUT, number=i + 1)
            design.add_pin(term, fig)
        layer = db_uu.LayerId(ADS_DEVICE_LAYER)
        for title, fx0, fy0, fx1, fy1 in frames:
            design.add_rectangle(layer, (fx0, fy0), (fx1, fy1))
            design.add_text(layer, title, (fx0, fy1 + 0.6), SYMBOL_FONT, TB_FONT_H * 1.4,
                            db_uu.TextAlignment.LOWER_LEFT)
        import datetime as _dt
        stamp = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        banner = [f"{sc['cell']}   --   generated {stamp} by adsflow.", sc.get("purpose") or "",
                  "Pins: " + ", ".join(f"{n} {p}" for n, p in pins.items())]
        note_y = y_top + SEC_PAD + TB_FONT_H * 1.4 + 3.0
        for i, line in enumerate(banner):
            design.add_text(layer, line or " ", (x0, note_y + (len(banner) - 1 - i) * (TB_FONT_H + 0.6)),
                            SYMBOL_FONT, TB_FONT_H, db_uu.TextAlignment.LOWER_LEFT)
        tr.commit()
    design.save_design()
    return {"cell": sc["cell"], "parts": len(sc["placed"]), "ports": list(sc["ports"])} | drawn


def transient(req: dict) -> dict:
    """req: workspace, library, cell (the testbench cell), placed [{kind, name, model, pins, params}],
    tran {name, params}, out_dir. Builds the testbench schematic, generates its netlist, runs the
    circuit simulator and saves every node voltage to out_dir/<cell>.npz."""
    import numpy as np
    de, db_uu = _de()
    from keysight.edatoolbox import ads
    import keysight.ads.dataset as dataset
    # The sheet's own workspace and library first, as build_schematic opens them. The
    # geometry probe registers the project library in its scratch workspace, and on a
    # fresh project that registration created the library folder before the workspace
    # existed; the workspace open then found a folder with no lib.defs and failed.
    _library(req, _workspace(req))
    # The cells drawn apart come next: the sheet above places their symbols, so they
    # have to exist before its geometry is measured.
    subreports = [_build_subcell(req, sc) for sc in (req.get("subcells") or [])]
    # Measured before the sheet's own design is opened: the probe writes a scratch cell,
    # and opening a second design inside this one's transaction is not something the API
    # is documented to allow.
    geom, boxes = _pin_geometry(req, [e["model"] for e in req["placed"]])
    design = _design(req, "schematic", REPLACE, create=True)
    with de.db.Transaction(design) as tr:
        design.clear_design()
        names = [e["name"] for e in req["placed"]]
        sections = req.get("sections") or {}
        order = list(req.get("section_order") or [])
        if not sections:
            # A caller that does not group its own parts still gets frames: the functional
            # columns the open-loop testbench already used ARE sections, so there is no
            # reason for one sheet in the library to be laid out one way and the rest
            # another. Every adsflow sheet is drawn the same, which is what makes a stale
            # one recognisable rather than merely different.
            sections = {n: _tb_section(n) for n in names}
            order = [t for _, t in TB_COLUMNS] + ["13. other"]
        measure = lambda t: design.calculate_text_width(t, TB_FONT_H * 1.4, SYMBOL_FONT)
        layout, groups = req.get("layout") or {}, req.get("groups") or {}
        if layout or groups:
            # the builder said how the sheet is organised: rails, chains and clusters.
            # Nothing is relaxed afterwards -- a slot swap would pull a part off its
            # rail -- so the repeats match by construction and are only measured.
            pos, frames, angles = _arrange(names, sections, order,
                                           req.get("section_row2") or [], req["placed"],
                                           geom, layout, groups, measure=measure, boxes=boxes)
            by_section: dict = {}
            for n in pos:
                by_section.setdefault(sections.get(n, ""), []).append(n)
            aligned = _alignment(pos, by_section, _twins(by_section, req.get("repeats")),
                                 _role_fn(req.get("roles")))
        else:
            pos, frames = _section_plan(names, sections, order, measure=measure,
                                        row2=req.get("section_row2") or [])
            pos, aligned = _relax(pos, req["placed"], sections,
                                  req.get("roles"), req.get("repeats"))
            angles = {}
        headings = []
        placed_insts = {}
        for e in req["placed"]:
            lib, cell = e["model"].split(":", 1)
            x, y = pos[e["name"]]
            angle = angles.get(e["name"])
            if angle is None:
                angle = _angle_for(e.get("orient"), geom.get(e["model"]) or {})
            inst = design.add_instance(db_uu.LCVName(lib, cell, "symbol"), (x, y),
                                       name=e["name"], angle=angle)
            for p, v in e["params"].items():
                _set_param(inst, p, v)
            placed_insts[e["name"]] = inst
        # The testbench used to label every pin and draw nothing between the parts, so the
        # sheet showed 167 isolated components and the reader had to join them by reading
        # labels. Draw it the way the design schematic is drawn instead: grounds on symbols,
        # rails as labelled stubs, and real wires for the local nets that are the circuit.
        comps_for_nets = [{"ref": e["name"], "pins": e["pins"]} for e in req["placed"]]
        drawn = _draw_nets(design, comps_for_nets, placed_insts)
        t = req["tran"]
        lib, cell = t["model"].split(":", 1)
        tr_inst = design.add_instance(db_uu.LCVName(lib, cell, "symbol"), (-14.0, 0.0), name=t["name"], angle=0)
        for p, v in t["params"].items():
            _set_param(tr_inst, p, v)
        # A heading per functional column, and one note saying what this sheet IS. Without
        # it a reader cannot tell that the gates are open-loop pulse sources and that no
        # controller is present -- the whole closed loop lives outside ADS.
        layer = db_uu.LayerId(ADS_DEVICE_LAYER)
        # A heading is far wider than the column it names, so fixed positions overlapped each
        # other and the note above them. Measure each one and drop it to the first row where
        # it does not touch the previous heading.
        for title, x0, y0, x1, y1 in frames:
            design.add_rectangle(layer, (x0, y0), (x1, y1))
            design.add_text(layer, title, (x0, y1 + 0.6), SYMBOL_FONT, TB_FONT_H * 1.4,
                            db_uu.TextAlignment.LOWER_LEFT)
        rows: list = []
        for title, x in headings:
            w = design.calculate_text_width(title, TB_FONT_H, SYMBOL_FONT)
            r = next((i for i, end in enumerate(rows) if x > end), len(rows))
            while len(rows) <= r:
                rows.append(-1e9)
            rows[r] = x + w + 1.5
            design.add_text(layer, title, (x, 3.0 + r * (TB_FONT_H + 0.8)), SYMBOL_FONT,
                            TB_FONT_H, db_uu.TextAlignment.LOWER_LEFT)
        # Every sheet says what it is and when it was made. A workspace accumulates cells
        # -- an open-loop testbench, a switch bench, half-step copies -- and they look
        # equally plausible from the browser, so the obvious thing to open is whichever
        # was opened last. Somebody duly opened the superseded open-loop testbench and
        # reported its old switch equation as a fault in the current model.
        import datetime as _dt
        stamp = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        # Say what the sheet IS, not how new it is. Ranking them by date was wrong the
        # moment the open-loop testbench was regenerated after the closed-loop sheet: the
        # banner then told a reader that the real simulation model was superseded by the
        # testbench it replaced. These are different KINDS of sheet, not versions of each
        # other, and only the sheet itself knows which kind it is.
        banner = [f"{req['cell']}   --   generated {stamp} by adsflow.",
                  req.get("purpose") or "Purpose not stated by whoever generated this sheet."]
        note_y = 3.0 + len(rows) * (TB_FONT_H + 0.8) + 3.0      # clear of the headings
        if frames:
            note_y = max(note_y, SEC_PAD + TB_FONT_H * 1.4 + 3.0)
        for i, line in enumerate(banner + list(req.get("note") or (() if frames else _TB_NOTE))):
            lines = banner + list(req.get("note") or (() if frames else _TB_NOTE))
            # ADS refuses to create empty text, and a blank line is a normal thing to want
            # in a note: keep the line's height without asking it to draw nothing.
            design.add_text(layer, line or " ",
                            (0.0, note_y + (len(lines) - 1 - i) * (TB_FONT_H + 0.6)),
                            SYMBOL_FONT, TB_FONT_H, db_uu.TextAlignment.LOWER_LEFT)
        tr.commit()
    design.save_design()
    if req.get("draw_only"):
        # The sheet is drawn and saved and nothing is simulated. This is the review
        # loop's path (core/sheetreview.py): drawing takes seconds and the simulation
        # minutes, and looking at the sheet does not need the second.
        return {"drawn": drawn, "aligned": aligned, "cell": req["cell"],
                "library": req["library"], "workspace": req["workspace"],
                "subcells": subreports}
    out = Path(req["out_dir"])
    out.mkdir(parents=True, exist_ok=True)
    netlist = design.generate_netlist()
    (out / f"{req['cell']}.net").write_text(netlist, encoding="utf-8")
    ads.CircuitSimulator().run_netlist(netlist, output_dir=str(out))
    data = dataset.open(out / f"{req['cell']}.ds")
    frame = data[f"{t['name']}.TRAN"].to_dataframe().reset_index()     # UNVERIFIED: block name for Tran
    arrays = {str(c): np.real(frame[c].to_numpy()).astype(float) for c in frame.columns}
    path = out / f"{req['cell']}.npz"
    np.savez(path, **arrays)
    return {"npz": str(path), "netlist": str(out / f"{req['cell']}.net"),
            "columns": list(arrays), "aligned": aligned, "subcells": subreports}


def doctor(req: dict) -> dict:
    """Versions and the parameters of every component the backend places (to correct
    components.py on a new ADS release)."""
    de, db_uu = _de()
    out = {"python": sys.version, "is_pde_app": bool(de.is_pde_app()), "components": {}}
    for k in ("version", "__version__"):
        if hasattr(de, k):
            out["de_version"] = str(getattr(de, k))
    design = _design(req | {"cell": "adsflow_doctor"}, "schematic", REPLACE, create=True)
    with de.db.Transaction(design) as tr:
        design.clear_design()
        for i, (lib, cell) in enumerate(req["probe"]):
            try:
                inst = design.add_instance(db_uu.LCVName(lib, cell, "symbol"), (i * 4.0, 0.0), angle=0)
                names = list(inst.parameters.keys()) if hasattr(inst.parameters, "keys") \
                    else [p.name for p in inst.parameters]
                out["components"][f"{lib}:{cell}"] = names
            except Exception as e:
                out["components"][f"{lib}:{cell}"] = f"ERROR {type(e).__name__}: {e}"
        tr.commit()
    return out


SYMBOL_DBU = 25600.0    # database units per schematic unit: an arc of radius 1920 spans 0.075


def _symbol_graphics(lib: str, cell: str) -> dict:
    """A symbol's drawing as ADS keeps it, in symbol units at R0: lines as their vertices,
    arcs by centre, radius and angles, ellipses and rectangles by box, texts with their box
    and height. Read so the picture can show ADS's own symbols rather than boxes. A cell
    whose symbol cannot be opened gives nothing, and the picture falls back to its box."""
    de, db_uu = _de()
    try:
        sym = db_uu.open_design(f"{lib}:{cell}:symbol", de.db.DesignMode.READ_ONLY)
    except Exception:
        return {}
    box = lambda b: [float(b.x1), float(b.y1), float(b.x2), float(b.y2)]
    shapes = []
    for s in sym.shapes:
        kind = type(s).__name__
        try:
            if kind == "Line":
                pts = [[float(q.x), float(q.y)] for q in s.get_outline().points]
                if len(pts) >= 2:
                    shapes.append({"kind": "line", "points": pts})
            elif kind == "Arc":
                shapes.append({"kind": "arc", "center": [float(s.center.x), float(s.center.y)],
                               "radius": float(s.radius) / SYMBOL_DBU, "start": float(s.start_angle),
                               "sweep": float(s.angle), "bbox": box(s.bbox)})
            elif kind == "Ellipse":
                shapes.append({"kind": "ellipse", "bbox": box(s.bbox)})
            elif kind == "Rect":
                shapes.append({"kind": "rect", "bbox": box(s.bbox)})
            elif kind == "Text":
                shapes.append({"kind": "text", "text": s.text_string, "bbox": box(s.bbox),
                               "height": float(s.text_height),
                               "orient": str(s.orientation).split(".")[-1],
                               "align": str(s.alignment).split(".")[-1]})
        except Exception:
            continue
    try:
        sbox = box(sym.bbox)
    except Exception:
        sbox = None
    return {"shapes": shapes, "bbox": sbox}


def read_sheet(req: dict) -> dict:
    """Geometry of a drawn sheet: where each part sits, and every frame and label on it.

    Drawing a schematic and believing it is readable are different things. This reads the
    sheet back so the claim can be checked instead of asserted: whether each part really
    lies inside the frame of the section it belongs to, whether the frames overlap each
    other, and whether any two pieces of text are on top of one another -- which is the
    exact complaint this layout exists to answer.
    """
    de, db_uu = _de()
    design = _design(req, "schematic", READ)
    # BoxF is x1/y1/x2/y2, not left/bottom/right/top
    box = lambda b: [float(b.x1), float(b.y1), float(b.x2), float(b.y2)]
    parts = {inst.name: box(inst.bbox) for inst in design.instances
             if inst.cell_name not in SIM_CELLS}
    # Pin coordinates as well as bounding boxes. A bounding box includes the part's label,
    # so an upright capacitor with a long name has a box wider than it is tall: checking
    # orientation against the box would report the wrong answer with great confidence.
    pins = {inst.name: {k: list(v) for k, v in _pin_points(inst).items()}
            for inst in design.instances if inst.cell_name not in SIM_CELLS}
    # Every instance for the picture, ground symbols included: its cell, where it sits
    # and which way it faces, its value and the box ADS annotates it in; and each
    # cell's own drawing, read once, so the picture shows ADS's symbols.
    instances, cells = {}, set()
    for inst in design.instances:
        lib, cell = inst.library_name, inst.cell_name
        value, mpn, ann = "", "", None
        if cell in ("R", "L", "C"):
            try:
                value = inst.parameters[cell].value
            except Exception:
                pass
        try:
            for prop in inst.props:
                if prop.name == "MPN":
                    mpn = str(prop.value)
        except Exception:
            pass
        try:
            ann = box(inst.bbox_annotation_only)
        except Exception:
            pass
        instances[inst.name] = {"cell": f"{lib}:{cell}", "origin": [float(inst.origin.x), float(inst.origin.y)],
                                "orient": str(inst.orient).split(".")[-1], "value": value, "mpn": mpn,
                                "annotation": ann, "sim": cell in SIM_CELLS}
        cells.add((lib, cell))
    symbols = {f"{lib}:{cell}": _symbol_graphics(lib, cell) for lib, cell in sorted(cells)}
    rects, texts, wires, labels, kinds = [], [], [], [], {}
    for shape in design.shapes:
        kind = type(shape).__name__
        kinds[kind] = kinds.get(kind, 0) + 1
        if kind in ("Line", "Polyline", "Path"):
            # the vertices (an ADS Line has no .points; its outline has), else the box,
            # which for an axis-aligned two-point wire is the wire
            try:
                pts = [[float(q.x), float(q.y)] for q in shape.get_outline().points]
                wires.append(pts if len(pts) >= 2 else box(shape.bbox))
            except Exception:
                wires.append(box(shape.bbox))
            try:
                lab = shape.find_first_wire_label()
                if lab is not None and (lab.text_string or "").strip():
                    labels.append({"text": lab.text_string, "bbox": box(lab.bbox)})
            except Exception:
                pass
        if kind == "Text":
            texts.append({"text": shape.text_string, "bbox": box(shape.bbox)})
        elif kind == "Rect":
            rects.append(box(shape.bbox))
    return {"parts": parts, "pins": pins, "rects": rects, "texts": texts,
            "kinds": kinds, "wires": wires, "instances": instances, "symbols": symbols,
            "labels": labels}


def template_run(req: dict) -> dict:
    """Fill the VAR blocks of a template sheet and simulate it as it is.

    req: workspace (the template's), library, cell, vars {VAR instance name: {variable:
    value text}}, out_dir, tag, read_only, write_only. Only the values of variables the blocks already
    have are changed -- a variable the block does not have is refused, because the
    template's rule is that nothing but values changes -- then the cell is netlisted and
    run with its own simulation controller, and every column of its transient block is
    written to out_dir/<tag>.npz. ``read_only`` returns the blocks' values and runs
    nothing. The blocks' values after the change come back with the result, so a report
    can say what the sheet was run with."""
    de, db_uu = _de()
    ws = _workspace(req)
    name = f"{req['library']}:{req['cell']}:schematic"
    wanted = req.get("vars") or {}
    design = db_uu.open_design(name, de.db.DesignMode.READ_ONLY if req.get("read_only")
                               else de.db.DesignMode.APPEND)
    blocks: dict = {}
    changed: list = []

    def read(inst):
        return [[str(k), str(v)] for k, v in inst.parameters["Variable Value"].value]

    def structure(netlist_text: str) -> str:
        # what the sheet IS, apart from the values it is run with: the netlist with the
        # VAR blocks' assignments taken out, so a filled template keeps its fingerprint
        # and a changed circuit does not
        names = {k for b in blocks.values() for k in b}
        core = "\n".join(l for l in netlist_text.splitlines()
                         if not any(l.startswith(n + "=") for n in names) and not l.startswith(";"))
        return hashlib.sha256(core.encode("utf-8")).hexdigest()[:12]

    if req.get("read_only"):
        for inst in design.instances:
            if inst.cell_name == "VAR":
                blocks[inst.name] = {k: v for k, v in read(inst)}
        try:
            fp = structure(design.generate_netlist())
        except Exception:
            fp = None
        return {"vars": blocks, "structure": fp}
    with de.db.Transaction(design) as tr:
        for inst in design.instances:
            if inst.cell_name != "VAR":
                continue
            current = read(inst)
            want = wanted.get(inst.name) or {}
            unknown = sorted(set(want) - {k for k, _ in current})
            if unknown:
                raise ValueError(f"{inst.name} has no variable {unknown}: the template's blocks are "
                                 f"changed by value only, and these are not in it")
            new = [[k, str(want.get(k, v))] for k, v in current]
            if new != current:
                inst.parameters["Variable Value"].value = new
                changed.append(inst.name)
            blocks[inst.name] = {k: v for k, v in new}
        tr.commit()
    design.save_design()
    if req.get("write_only"):
        # the values are on the sheet and nothing is simulated: how a set of runs ends,
        # leaving the sheet in the state a person expects to open it in
        try:
            fp = structure(design.generate_netlist())
        except Exception:
            fp = None
        return {"vars": blocks, "changed": changed, "structure": fp, "written": True}
    import numpy as np
    from keysight.edatoolbox import ads
    import keysight.ads.dataset as dataset
    out = Path(req["out_dir"])
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    netlist = design.generate_netlist()
    (out / f"{req['cell']}.net").write_text(netlist, encoding="utf-8")
    ads.CircuitSimulator().run_netlist(netlist, output_dir=str(out))
    data = dataset.open(out / f"{req['cell']}.ds")
    key = next(k for k in data.keys() if str(k).endswith(".TRAN"))
    frame = data[key].to_dataframe().reset_index()
    arrays = {str(c): np.real(frame[c].to_numpy()).astype(float) for c in frame.columns}
    tag = req.get("tag") or req["cell"]
    path = out / f"{tag}.npz"
    np.savez(path, **arrays)
    return {"npz": str(path), "columns": list(arrays), "vars": blocks, "changed": changed,
            "elapsed_s": round(time.time() - t0, 1), "netlist": str(out / f"{req['cell']}.net"),
            "block": str(key), "structure": structure(netlist)}


OPS = {"build_schematic": build_schematic, "template_run": template_run, "read_sheet": read_sheet, "read_schematic": read_schematic, "set_fields": set_fields,
       "pin_positions": pin_positions,
       "start_board": start_board, "place": place, "add_copper": add_copper, "read_board": read_board,
       "transient": transient, "doctor": doctor}


def main() -> None:
    req = json.loads(sys.stdin.read())
    try:
        reply = {"ok": True, "result": OPS[req["op"]](req)}
    except Exception as e:
        reply = {"ok": False, "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()}
    sys.stdout.write("\n@@ADSFLOW@@" + json.dumps(reply) + "\n")


if __name__ == "__main__":
    main()


def tree_hash(path: Path) -> str | None:                        # used by the server side, stdlib only
    path = Path(path)
    if not path.is_dir():
        return None
    h = hashlib.sha256()
    for f in sorted(p for p in path.rglob("*") if p.is_file()):
        h.update(f.relative_to(path).as_posix().encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:12]
