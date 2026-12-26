"""Draw a picture of a sheet that ADS has drawn, so it can be looked at.

Everything about schematic quality so far has been checked numerically -- no part outside
a frame, no frames overlapping, no labels on top of each other -- and all three pass on a
sheet nobody has seen. Those checks cannot tell whether the result reads as a converter or
as a parts bin, and that distinction is the whole complaint.

ADS has no headless export, so this renders the geometry read back out of it: part
outlines where ADS put them, the section frames, the labels, and the wires. It is not
ADS's own rendering and does not try to be -- no symbols, no pin stubs -- but it is drawn
from the real coordinates, so what it shows about arrangement is what is actually there.
"""
from __future__ import annotations

from pathlib import Path


def render(geometry: dict, path: str | Path, title: str = "", max_label: int = 46) -> Path:
    """Draw ``geometry`` from :meth:`AdsBackend.read_sheet` to a PNG."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    parts = geometry.get("parts") or {}
    rects = [list(map(float, r)) for r in (geometry.get("rects") or [])]
    texts = geometry.get("texts") or []
    wires = geometry.get("wires") or []

    xs = [v for b in list(parts.values()) + rects for v in (float(b[0]), float(b[2]))]
    ys = [v for b in list(parts.values()) + rects for v in (float(b[1]), float(b[3]))]
    if not xs:
        raise ValueError("nothing to draw")
    w, h = max(xs) - min(xs), max(ys) - min(ys)
    scale = 24.0 / max(w, 1.0)
    fig, ax = plt.subplots(figsize=(max(w * scale, 8), max(h * scale, 6) + 1.5))

    for x0, y0, x1, y1 in rects:                       # section frames, behind everything
        ax.add_patch(Rectangle((x0, y0), x1 - x0, y1 - y0, fill=False,
                               edgecolor="#1f77b4", lw=1.6, zorder=1))
    for seg in wires:                                   # the nets, as ADS routed them
        # two shapes: a list of points where ADS gave them, otherwise the segment's
        # bounding box, which for an axis-aligned wire IS the wire
        if seg and isinstance(seg[0], (list, tuple)):
            pts = [(float(a), float(b)) for a, b in seg]
        elif len(seg) == 4:
            x0, y0, x1, y1 = (float(v) for v in seg)
            pts = [(x0, y0), (x1, y1)]
        else:
            pts = []
        if len(pts) >= 2:
            ax.plot([q[0] for q in pts], [q[1] for q in pts], "-",
                    color="#888888", lw=0.5, zorder=2)
    for name, b in parts.items():                       # the components themselves
        x0, y0, x1, y1 = (float(v) for v in b)
        ax.add_patch(Rectangle((x0, y0), x1 - x0, y1 - y0, fill=True,
                               facecolor="#ffe9b0", edgecolor="#333333", lw=0.6, zorder=3))
        ax.text((x0 + x1) / 2, (y0 + y1) / 2, name, ha="center", va="center",
                fontsize=3.2, zorder=4)
    for t in texts:
        s = (t.get("text") or "").strip()
        if not s:
            continue
        x0, y0, x1, y1 = (float(v) for v in t["bbox"])
        ax.text(x0, y0, s[:max_label], fontsize=5.0, color="#1f77b4",
                ha="left", va="bottom", zorder=5)

    ax.set_aspect("equal")
    ax.margins(0.03)
    ax.axis("off")
    if title:
        ax.set_title(title, fontsize=9)
    path = Path(path)
    fig.savefig(path, dpi=190, bbox_inches="tight")
    plt.close(fig)
    return path
