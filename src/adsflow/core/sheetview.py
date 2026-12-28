"""Draw a picture of a sheet that ADS has drawn, so it can be looked at.

Everything about schematic quality so far has been checked numerically -- no part outside
a frame, no frames overlapping, no labels on top of each other -- and all three pass on a
sheet nobody has seen. Those checks cannot tell whether the result reads as a converter or
as a parts bin, and that distinction is the whole complaint.

ADS has no headless export, so this renders the geometry read back out of it. The first
version drew every part as a box and every wire as the diagonal of its bounding box,
which is what ``read_sheet`` could get at the time; a picture of boxes shows an
arrangement and nothing else, and an L-shaped wire became a slash that was not on the
sheet. Now the read-back carries each symbol's own drawing as ADS keeps it -- lines, arcs,
ellipses, the pin names and numbers of a generated symbol -- with every instance's origin
and orientation, the vertices of every wire, the net names where ADS placed them, and
each part's name and value where ADS annotates it. The picture is that, placed where ADS
put it. It is still not ADS's rendering: the fonts and line weights are matplotlib's.
"""
from __future__ import annotations

import math
from pathlib import Path

ROTATION = {0: (1.0, 0.0), 90: (0.0, 1.0), 180: (-1.0, 0.0), 270: (0.0, -1.0)}


def place(x: float, y: float, orient: str = "R0", origin=(0.0, 0.0)) -> tuple[float, float]:
    """A symbol point on the sheet: mirrored (MX about the x axis, MY about the y axis),
    then turned anticlockwise by the orientation's angle, then moved to the instance's
    origin -- OpenAccess's R0/R90/R180/R270/MX/MY/MXR90/MYR90. Measured on ADS 2026: a
    capacitor placed at angle -90 reads back as R270 with its body at (y, -x)."""
    m = (orient or "R0").upper()
    if m.startswith("MX"):
        y, m = -y, m[2:]
    elif m.startswith("MY"):
        x, m = -x, m[2:]
    deg = int(m[1:]) if m.startswith("R") and m[1:].isdigit() else 0
    c, s = ROTATION[deg % 360]
    return origin[0] + x * c - y * s, origin[1] + x * s + y * c


def rotation_of(orient: str) -> int:
    m = (orient or "R0").upper()
    m = m[2:] if m.startswith(("MX", "MY")) else m
    return int(m[1:]) % 360 if m.startswith("R") and m[1:].isdigit() else 0


def _arc_points(center, radius: float, start: float, sweep: float, n: int = 24) -> list:
    cx, cy = center
    return [(cx + radius * math.cos(math.radians(start + sweep * k / n)),
             cy + radius * math.sin(math.radians(start + sweep * k / n))) for k in range(n + 1)]


def _ellipse_points(bbox, n: int = 32) -> list:
    x0, y0, x1, y1 = bbox
    cx, cy, rx, ry = (x0 + x1) / 2, (y0 + y1) / 2, (x1 - x0) / 2, (y1 - y0) / 2
    return [(cx + rx * math.cos(2 * math.pi * k / n), cy + ry * math.sin(2 * math.pi * k / n))
            for k in range(n + 1)]


def symbol_polylines(shapes: list, orient: str = "R0", origin=(0.0, 0.0)) -> list:
    """The strokes of a symbol's shapes on the sheet: [[(x, y), ...], ...]. Texts are
    not strokes and are drawn separately."""
    out = []
    for s in shapes:
        kind = s.get("kind")
        if kind == "line":
            pts = [tuple(map(float, q)) for q in s.get("points") or []]
        elif kind == "arc":
            pts = _arc_points(tuple(map(float, s["center"])), float(s["radius"]),
                              float(s.get("start", 0.0)), float(s.get("sweep", 360.0)))
        elif kind == "ellipse":
            pts = _ellipse_points([float(v) for v in s["bbox"]])
        elif kind == "rect":
            x0, y0, x1, y1 = (float(v) for v in s["bbox"])
            pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
        else:
            continue
        if len(pts) >= 2:
            out.append([place(x, y, orient, origin) for x, y in pts])
    return out


def wire_points(seg) -> list:
    """A wire from the read-back: its vertices where ADS gave them, else the segment's
    bounding box, which for an axis-aligned two-point wire IS the wire."""
    if seg and isinstance(seg[0], (list, tuple)):
        return [(float(a), float(b)) for a, b in seg]
    if len(seg) == 4:
        x0, y0, x1, y1 = (float(v) for v in seg)
        return [(x0, y0), (x1, y1)]
    return []


ANCHOR = {"CENTER_LEFT": ("left", "center"), "CENTER_RIGHT": ("right", "center"),
          "LOWER_CENTER": ("center", "bottom"), "UPPER_CENTER": ("center", "top"),
          "LOWER_LEFT": ("left", "bottom"), "LOWER_RIGHT": ("right", "bottom"),
          "UPPER_LEFT": ("left", "top"), "UPPER_RIGHT": ("right", "top"),
          "CENTER_CENTER": ("center", "center")}


def anchor(bbox, align: str) -> tuple:
    """Where a text is pinned and how, from its box and ADS's alignment: a name inside a
    body is drawn from the edge it is aligned to, so a wider font spills inward rather
    than through the body's wall."""
    x0, y0, x1, y1 = bbox
    ha, va = ANCHOR.get((align or "").upper(), ("center", "center"))
    x = {"left": x0, "right": x1}.get(ha, (x0 + x1) / 2)
    y = {"bottom": y0, "top": y1}.get(va, (y0 + y1) / 2)
    return x, y, ha, va


def frames_of(geometry: dict, reach: float = 1.5) -> list:
    """[(title, [x0, y0, x1, y1]), ...]: each frame on the sheet with the title drawn
    above its top-left corner, where the arranger puts it; a frame without one is
    named by its number."""
    rects = [list(map(float, r)) for r in (geometry.get("rects") or [])]
    texts = geometry.get("texts") or []
    out = []
    for i, (x0, y0, x1, y1) in enumerate(rects):
        title = ""
        for t in texts:
            bx0, by0, _, _ = (float(v) for v in t["bbox"])
            if abs(bx0 - x0) <= reach and 0.0 <= by0 - y1 <= reach and (t.get("text") or "").strip():
                title = t["text"].strip()
                break
        out.append((title or f"frame {i + 1}", [x0, y0, x1, y1]))
    return out


def render(geometry: dict, path: str | Path, title: str = "", max_label: int = 46,
           crop: list | tuple | None = None) -> Path:
    """Draw ``geometry`` from :meth:`AdsBackend.read_sheet` to a PNG; ``crop`` draws
    the part of the sheet inside [x0, y0, x1, y1] at that window's scale, so one section
    comes out at a size its pin names and values can be read at."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    parts = geometry.get("parts") or {}
    rects = [list(map(float, r)) for r in (geometry.get("rects") or [])]
    texts = geometry.get("texts") or []
    wires = geometry.get("wires") or []
    instances = geometry.get("instances") or {}
    symbols = geometry.get("symbols") or {}
    labels = geometry.get("labels") or []

    if crop:
        # only what lies in the window is drawn: a text artist outside the axes still
        # widens a tight figure, and the first crop came out as the whole sheet
        cx0, cy0, cx1, cy1 = (float(v) for v in crop)
        inside = lambda b: b[0] <= cx1 and b[2] >= cx0 and b[1] <= cy1 and b[3] >= cy0
        within = lambda p: cx0 <= p[0] <= cx1 and cy0 <= p[1] <= cy1
        parts = {k: v for k, v in parts.items() if inside(list(map(float, v)))}
        rects = [r for r in rects if inside(r)]
        texts = [t for t in texts if inside(list(map(float, t["bbox"])))]
        labels = [t for t in labels if inside(list(map(float, t["bbox"])))]
        wires = [w for w in wires if any(within(p) for p in wire_points(w))]
        instances = {k: v for k, v in instances.items() if within(tuple(map(float, v.get("origin") or (0, 0))))}
        xs = [cx0, cx1]
        ys = [cy0, cy1]
    else:
        xs = [v for b in list(parts.values()) + rects for v in (float(b[0]), float(b[2]))]
        ys = [v for b in list(parts.values()) + rects for v in (float(b[1]), float(b[3]))]
        for pts in (wire_points(w) for w in wires):
            xs += [p[0] for p in pts]
            ys += [p[1] for p in pts]
    if not xs:
        raise ValueError("nothing to draw")
    w, h = max(xs) - min(xs), max(ys) - min(ys)
    scale = 24.0 / max(w, 1.0)
    fig_w, fig_h = max(w * scale, 8), max(h * scale, 6) + 1.5
    fig, ax = plt.subplots(figsize=(fig_w, fig_h))
    pt_per_unit = fig_w * 72.0 / max(w, 1.0) / 1.06          # points of text per schematic unit

    def size(height_units: float) -> float:
        return max(1.5, height_units * pt_per_unit * 0.68)

    for x0, y0, x1, y1 in rects:                       # section frames, behind everything
        ax.add_patch(Rectangle((x0, y0), x1 - x0, y1 - y0, fill=False,
                               edgecolor="#1f77b4", lw=1.6, zorder=1))
    for seg in wires:                                   # the nets, as ADS routed them
        pts = wire_points(seg)
        if len(pts) >= 2:
            ax.plot([q[0] for q in pts], [q[1] for q in pts], "-",
                    color="#555555", lw=0.6, zorder=2, solid_capstyle="round")
    drawn = set()
    for name, inst in instances.items():                # the symbols, as ADS draws them
        sym = symbols.get(inst.get("cell")) or {}
        shapes = sym.get("shapes") or []
        if not shapes:
            continue
        orient = inst.get("orient") or "R0"
        origin = tuple(map(float, inst.get("origin") or (0.0, 0.0)))
        for pts in symbol_polylines(shapes, orient, origin):
            ax.plot([q[0] for q in pts], [q[1] for q in pts], "-", color="#222222", lw=0.7, zorder=3)
        rot = rotation_of(orient)
        for s in shapes:
            if s.get("kind") != "text" or not (s.get("text") or "").strip():
                continue
            bx, by, ha, va = anchor([float(v) for v in s["bbox"]], s.get("align", ""))
            if rot:                                     # a turned symbol: anchor at the centre
                bx, by, ha, va = anchor([float(v) for v in s["bbox"]], "CENTER_CENTER")
            cx, cy = place(bx, by, orient, origin)
            ax.text(cx, cy, s["text"], ha=ha, va=va, rotation=rot,
                    fontsize=size(float(s.get("height") or 0.3)), color="#222222", zorder=4)
        drawn.add(name)
        ann = inst.get("annotation")
        if ann and not inst.get("sim"):
            x0, y0, x1, y1 = (float(v) for v in ann)
            value = (inst.get("value") or "").strip()
            lines = [name] + ([value] if value else [])
            ax.text((x0 + x1) / 2, (y0 + y1) / 2, "\n".join(lines), ha="center", va="center",
                    fontsize=size(max(0.2, (y1 - y0) / len(lines))), color="#444444", zorder=4,
                    linespacing=1.0)
    for name, b in parts.items():                       # parts whose symbol could not be read
        if name in drawn:
            continue
        x0, y0, x1, y1 = (float(v) for v in b)
        ax.add_patch(Rectangle((x0, y0), x1 - x0, y1 - y0, fill=True,
                               facecolor="#ffe9b0", edgecolor="#333333", lw=0.6, zorder=3))
        ax.text((x0 + x1) / 2, (y0 + y1) / 2, name, ha="center", va="center",
                fontsize=3.2, zorder=4)
    for t in labels:                                    # net names, where ADS put them
        s = (t.get("text") or "").strip()
        if not s:
            continue
        x0, y0, x1, y1 = (float(v) for v in t["bbox"])
        ax.text((x0 + x1) / 2, (y0 + y1) / 2, s[:max_label], ha="center", va="center",
                fontsize=size(max(0.2, y1 - y0)), color="#1a6e1a", zorder=5)
    for t in texts:                                     # the sheet's own text: section titles
        s = (t.get("text") or "").strip()
        if not s:
            continue
        x0, y0, x1, y1 = (float(v) for v in t["bbox"])
        ax.text(x0, y0, s[:max_label], fontsize=5.0, color="#1f77b4",
                ha="left", va="bottom", zorder=5)

    ax.set_aspect("equal")
    if crop:
        m = 0.02 * max(w, h)
        ax.set_xlim(min(xs) - m, max(xs) + m)
        ax.set_ylim(min(ys) - m, max(ys) + m)
        for artist in ax.texts:
            artist.set_clip_on(True)
    else:
        ax.margins(0.03)
    ax.axis("off")
    if title:
        ax.set_title(title, fontsize=9)
    path = Path(path)
    fig.savefig(path, dpi=190, bbox_inches="tight")
    plt.close(fig)
    return path
