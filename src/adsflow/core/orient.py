"""Which way round each part is drawn.

Every part on every generated sheet is placed at angle 0, and no reference schematic is
drawn that way. In the references a capacitor with one end on ground stands upright with
the ground at the bottom, and the parts that carry the current lie along the path they
carry. That is not decoration: an upright part with a ground symbol beneath it reads as a
decoupling or bank capacitor at a glance, and a row of identical lying-down rectangles
reads as a parts bin, which is the complaint this work exists to answer.

What this module decides is INTENT -- "stand this part up, grounded end downward" -- and
never an angle. An angle only means something against a symbol's own default orientation,
and that belongs to the symbol library rather than here: "upright, grounded end down" is
270 degrees for a symbol drawn lying down with pin 1 on the left, and 0 for one already
drawn that way up. The backend measures the symbol it is about to place and works out the
angle that achieves the intent (``backend/ads/worker.py``: ``_pin_geometry``,
``_angle_for``).

Measured on ADS 2026, every symbol the backend places happens to be drawn lying down, so
a fixed angle would work today. Keeping the measurement is the point: a table of symbol
orientations is correct when written, wrong after a release, and silent either way.

The rule only has an opinion about two-terminal parts. A part with more pins is laid out
by its own symbol -- its pins are where the vendor put them, grouped by function -- and
turning a 26-pin controller on its side helps nobody.

:func:`violations` is the half that can fail: given the pin coordinates read back off a
drawn sheet, it names every part that is not drawn the way :func:`orient` asked. A rule
with no such check is a preference, not a rule.
"""
from __future__ import annotations

from dataclasses import dataclass

# The same four names the ADS worker treats as ground, compared without case. Keeping one
# list in two places would drift, and a ground net this module failed to recognise would
# quietly leave the part lying down with nothing to say so.
GROUND_NETS = frozenset({"0", "gnd", "gnd!"})

VERTICAL, HORIZONTAL = "vertical", "horizontal"


def is_ground(net: str) -> bool:
    return (net or "").strip().lower() in GROUND_NETS


@dataclass(frozen=True)
class Orientation:
    """How one part should sit, in terms any symbol library can satisfy.

    ``axis`` is the line its two pins lie on. ``bottom_pin`` is the pin that must end up
    the lower of the two, which is how "ground at the bottom" is said without reference to
    any particular symbol's geometry.
    """
    axis: str
    bottom_pin: str | None = None
    why: str = ""

    def as_json(self) -> dict:
        """The form the backend worker receives: plain data, no imports from here."""
        return {"axis": self.axis, "bottom_pin": self.bottom_pin}


def orient(pins: dict[str, str]) -> Orientation | None:
    """How a part with these ``{pin number: net}`` connections should be drawn.

    ``None`` means no opinion, and no opinion is the honest answer more often than not:
    anything with more or fewer than two terminals is drawn by its own symbol.
    """
    if len(pins) != 2:
        return None
    (pa, na), (pb, nb) = sorted(pins.items())
    ga, gb = is_ground(na), is_ground(nb)
    if ga and gb:
        # both ends on ground is a short, not a part with a direction; drawing it upright
        # would assert a meaning it does not have
        return None
    if ga or gb:
        return Orientation(VERTICAL, pa if ga else pb,
                           "one end on ground: upright, grounded end at the bottom")
    return Orientation(HORIZONTAL, None,
                       "carries current between two nodes: along the path it serves")


def plan(placed: list[dict], layout: dict | None = None) -> dict[str, Orientation]:
    """The orientation of every part in a rendered circuit that has one.

    ``placed`` is what ``backend.ads.session.render`` produces: dicts carrying ``name``
    and ``pins``. Parts with no opinion are absent rather than present with a default, so
    a caller cannot mistake "nothing to say" for "leave it at zero".

    Given ``layout`` (``core.arrangement.plan``), the parts the rail places are oriented
    the way the rail idiom draws them, which the per-part rule cannot know: a bank's
    capacitor-ESL-ESR chain stands upright as one stack although only its last part
    touches ground, and a spine part lies along the rail whatever it is wired to. The
    first arranged sheet drew six chain members upright and the per-part rule reported
    them as wrong; the drawing was right and the rule was too narrow.
    """
    out = {}
    for e in placed:
        o = orient(e.get("pins") or {})
        if o is not None:
            out[e["name"]] = o
    two_pin = {e["name"] for e in placed if len(e.get("pins") or {}) == 2}
    for lay in (layout or {}).values():
        for s in lay.get("spine", []):
            if s["name"] in two_pin:
                out[s["name"]] = Orientation(HORIZONTAL, None, "carries the rail's current: along it")
        for p in lay.get("parallel", []):
            if p["name"] in two_pin:
                out[p["name"]] = Orientation(HORIZONTAL, None, "in parallel with a rail part: along it")
        for chains in lay.get("shunts", {}).values():
            for chain in chains:
                for m in chain:
                    if m["name"] in two_pin:
                        out[m["name"]] = Orientation(VERTICAL, m["bottom_pin"],
                                                     "on a path to ground: upright, ground end down")
        # a part hanging from an IC pin stands on the pin's row with its far end down,
        # whatever that far end is wired to: the first arranged deliverable sheet drew
        # six of them that way and the per-part rule called them wrong
        for hang in (lay.get("periphery") or {}).values():
            for row in hang.values():
                for m in row:
                    if m["name"] in two_pin:
                        out[m["name"]] = Orientation(VERTICAL, m["far_pin"],
                                                     "hanging from an IC pin: upright, far end down")
    return out


def _axis_of(p, q) -> str:
    return VERTICAL if abs(q[1] - p[1]) > abs(q[0] - p[0]) else HORIZONTAL


def violations(intent: dict[str, Orientation], pins: dict[str, dict[str, list]]) -> list[dict]:
    """Every part whose drawn pins disagree with the orientation asked for.

    ``pins`` is ``{ref: {pin: [x, y]}}`` as the backend reads it back off the sheet, so
    this compares the intent against the drawing rather than against the request that
    produced it. A check that reads back what the generator just wrote cannot fail, and
    this project has already shipped one of those.

    Parts the sheet does not carry are skipped, not reported: a part may legitimately be
    absent from a given bench, and inventing a failure for it would make the check noisy
    enough to be ignored, which is the same as not having it.
    """
    bad = []
    for ref, want in sorted(intent.items()):
        got = pins.get(ref)
        if not got or len(got) != 2:
            continue
        (ka, pa), (kb, pb) = sorted(got.items())
        axis = _axis_of(pa, pb)
        if axis != want.axis:
            bad.append({"ref": ref, "fault": "axis", "wanted": want.axis, "drawn": axis})
            continue
        if want.bottom_pin is None:
            continue
        low = ka if pa[1] < pb[1] else kb
        if low != str(want.bottom_pin):
            bad.append({"ref": ref, "fault": "bottom_pin",
                        "wanted": str(want.bottom_pin), "drawn": low})
    return bad
