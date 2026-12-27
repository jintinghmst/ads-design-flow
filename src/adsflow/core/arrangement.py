"""How the parts of a section are arranged, and the checks that read the drawing back.

Every good reference schematic does one thing the generated sheets did not: a part sits
beside the node it serves. The TI PMP21872 sheet -- a 1 V, 40 A two-phase buck, which is
this converter -- draws it mechanically enough to copy. The current path is a RAIL running
left to right; the series parts (the high-side switch, the inductor, the DCR) sit IN that
rail; the shunt parts (the low-side switch, the switch-node capacitor, each bank) HANG
BELOW the node they are on, upright, side by side, ending in a ground symbol; and the
whitespace falls between those clusters, not evenly between every part. Rotation alone
did not reach this, and measured, could not: turning half of a uniform lattice leaves a
lattice (see PLAN.md 1.2).

What is declared and what is derived. The builder declares the SPINE of each power
section -- which parts carry the current, in order -- because it wrote those parts and
knows. Everything else here is derived from the netlist: which nodes the spine passes
through, which parts hang from each node and in what order down to ground, which parts
sit in parallel with a spine part, and which are left over for the clusters.

What can fail. :func:`faults` takes the pin coordinates read back off the drawn sheet and
compares them with the plan: spine parts collinear and in order, every shunt stacked
upright under its node with the ground end down, parallel parts below the rail. It is
checked against the drawing rather than against the positions the planner asked for,
because a check that grades the generator's intent cannot fail, and this project has
written one of those already. :func:`spacing` is the other half: a uniform lattice has
every nearest-neighbour distance equal, and this names any section still drawn that way.
"""
from __future__ import annotations

import statistics

from .orient import is_ground

# Whitespace that falls between groups and not between parts: the nearest part outside a
# part's own group should be this many times further away than the nearest part inside
# it. On the old grid both were 3.6 and the ratio was 1.0.
GROUP_SEPARATION = 1.5


def path_pins(part: dict) -> dict[str, str]:
    """The pins a part carries current between: both of a two-terminal part, pins 1 and
    2 of a switch (3 and 4 are its control port)."""
    pins = part.get("pins") or {}
    if part.get("kind") == "Switch":
        return {k: v for k, v in pins.items() if k in ("1", "2")}
    return dict(pins) if len(pins) == 2 else {}


def _other(pins: dict[str, str], pin: str) -> tuple[str, str]:
    """(pin, net) of the end that is not ``pin``."""
    (k, v), = [(k, v) for k, v in pins.items() if k != pin]
    return k, v


def plan(placed: list[dict], spine: dict[str, list[str]], sections: dict[str, str]) -> dict:
    """Per section with a declared spine: nodes, spine parts with their left and right pins,
    the shunt chains under each node, the parallel parts, and whatever is left.

    A chain is followed from a spine node through two-terminal parts along nets nobody else
    in the section uses, until it reaches ground; a path that forks, or that ends on a
    live node, is not a shunt and is left to the clusters. A part with both ends on spine
    nodes is in parallel with the spine part between them.
    """
    by_name = {e["name"]: e for e in placed}
    out: dict = {}
    for section, names in spine.items():
        members = [n for n, s in sections.items() if s == section and n in by_name]
        if not names or any(n not in by_name for n in names):
            continue
        # the nets the spine passes through, from the end it does not share with its
        # successor to the end its last part does not share with its predecessor
        nets = [set(path_pins(by_name[n]).values()) for n in names]
        if len(names) == 1:
            left = sorted(nets[0])[0]
            nodes = [left] + sorted(nets[0] - {left})
        else:
            nodes = [next(iter(nets[0] - nets[1]))]
            for i in range(len(names) - 1):
                nodes.append(next(iter(nets[i] & nets[i + 1])))
            nodes.append(next(iter(nets[-1] - {nodes[-1]})))
        spine_parts = []
        for i, n in enumerate(names):
            pp = path_pins(by_name[n])
            left_pin = next(k for k, v in pp.items() if v == nodes[i])
            right_pin = next(k for k, v in pp.items() if v == nodes[i + 1])
            spine_parts.append({"name": n, "left_pin": left_pin, "right_pin": right_pin,
                                "kind": by_name[n].get("kind", "")})

        taken = set(names)
        # which section-local nets each part is on: a chain may only run along a net that
        # exactly two parts share
        on_net: dict[str, list[str]] = {}
        for n in members:
            for net in path_pins(by_name[n]).values():
                on_net.setdefault(net, []).append(n)
        node_set = set(nodes)

        parallel = []
        for n in members:
            if n in taken:
                continue
            pp = path_pins(by_name[n])
            if len(pp) == 2 and set(pp.values()) <= node_set and len(set(pp.values())) == 2:
                a, b = sorted(pp.values(), key=nodes.index)
                parallel.append({"name": n, "left_net": a, "right_net": b})
                taken.add(n)

        shunts: dict[str, list] = {node: [] for node in nodes}
        for node in nodes:
            for start in sorted(on_net.get(node, [])):
                if start in taken:
                    continue
                pp = path_pins(by_name[start])
                if len(pp) != 2 or list(pp.values()).count(node) != 1:
                    continue
                chain, cur, top_pin = [], start, next(k for k, v in pp.items() if v == node)
                ok = False
                while True:
                    pp = path_pins(by_name[cur])
                    bottom_pin, below = _other(pp, top_pin)
                    chain.append({"name": cur, "top_pin": top_pin, "bottom_pin": bottom_pin})
                    if is_ground(below):
                        ok = True
                        break
                    nxt = [m for m in on_net.get(below, []) if m != cur and m not in taken
                           and m not in {c["name"] for c in chain}]
                    if len(nxt) != 1 or below in node_set:
                        break                       # forks, or lands on a live node
                    cur = nxt[0]
                    npp = path_pins(by_name[cur])
                    if len(npp) != 2:
                        break
                    top_pin = next(k for k, v in npp.items() if v == below)
                if ok:
                    shunts[node].append(chain)
                    taken.update(c["name"] for c in chain)
        rest = [n for n in members if n not in taken]
        out[section] = {"nodes": nodes, "spine": spine_parts, "shunts": shunts,
                        "parallel": parallel, "rest": rest}
    return out


def spacing(pos: dict[str, tuple], sections: dict[str, str], groups: dict[str, str],
            layout: dict | None = None, min_parts: int = 6) -> dict:
    """Whether each section's whitespace falls between its groups rather than evenly
    between its parts, and which sections are still a lattice.

    For every part in a section's clusters -- the parts its rail did not place, or all of
    them where there is no rail -- the nearest part in its own group and the nearest in
    any other are found; a section whose median ratio of the two is under
    GROUP_SEPARATION has no whitespace between its groups. Measured from positions, so it
    reads the drawing; the groups are the builder's, because "between groups" needs to
    know what a group is. The nearest-neighbour spread this replaces could not tell a
    lattice from clusters drawn at one pitch: both have every nearest neighbour at the
    same distance, and it passed the lattice's verdict on to the clusters.
    """
    layout = layout or {}
    by_sec: dict[str, list[str]] = {}
    for n in pos:
        by_sec.setdefault(sections.get(n, ""), []).append(n)
    ratio, lattice = {}, []
    for sec, members in by_sec.items():
        consider = [n for n in (layout[sec]["rest"] if sec in layout else members) if n in pos]
        if len(consider) < min_parts or len({groups.get(n) for n in consider}) < 2:
            continue
        rs = []
        for a in consider:
            def d(b):
                return abs(pos[a][0] - pos[b][0]) + abs(pos[a][1] - pos[b][1])
            own = [d(b) for b in consider if b != a and groups.get(b) == groups.get(a)]
            other = [d(b) for b in consider if groups.get(b) != groups.get(a)]
            if own and other:
                rs.append(min(other) / max(min(own), 1e-9))
        if rs:
            ratio[sec] = round(statistics.median(rs), 2)
            if ratio[sec] < GROUP_SEPARATION:
                lattice.append(sec)
    return {"group_separation": ratio, "sections_still_a_lattice": sorted(lattice)}


def faults(pins: dict[str, dict[str, list]], layout: dict, tol: float = 0.01) -> list[dict]:
    """Every way the drawn sheet departs from the arrangement it was asked for.

    ``pins`` is {ref: {pin: [x, y]}} as read back off the sheet. Parts the sheet does not
    carry are skipped: a bench need not contain every part, and a noisy check is ignored,
    which is the same as none.
    """
    bad = []

    def at(name, pin):
        p = pins.get(name)
        return None if not p or pin not in p else tuple(p[pin])

    for section, lay in layout.items():
        sp = lay["spine"]
        rail_y = None
        for i, s in enumerate(sp):
            left, right = at(s["name"], s["left_pin"]), at(s["name"], s["right_pin"])
            if left is None or right is None:
                continue
            # A switch is a two-port box whose path pins share one edge (measured on ADS
            # 2026: SDD2P's pins 1 and 2 sit 0.25 apart at x = 0), so it cannot lie left to
            # right; it is on the rail if its left pin is, which the test below covers.
            if s.get("kind") != "Switch" and (abs(left[1] - right[1]) > tol or right[0] <= left[0]):
                bad.append({"ref": s["name"], "fault": "spine part not lying left to right",
                            "section": section})
            if rail_y is None:
                rail_y = left[1]
            elif abs(left[1] - rail_y) > tol:
                bad.append({"ref": s["name"], "fault": "spine part off the rail line",
                            "section": section})
            if i + 1 < len(sp):
                nxt = at(sp[i + 1]["name"], sp[i + 1]["left_pin"])
                if nxt is not None and nxt[0] <= right[0]:
                    bad.append({"ref": sp[i + 1]["name"], "fault": "spine out of order",
                                "section": section})
        if rail_y is None:
            continue
        for node, chains in lay["shunts"].items():
            for chain in chains:
                prev_bottom, column_x = None, None
                for j, c in enumerate(chain):
                    top, bottom = at(c["name"], c["top_pin"]), at(c["name"], c["bottom_pin"])
                    if top is None or bottom is None:
                        continue
                    if bottom[1] >= top[1] or abs(top[0] - bottom[0]) > tol:
                        bad.append({"ref": c["name"], "fault": "shunt not upright, ground down",
                                    "section": section, "node": node})
                    if j == 0 and abs(top[1] - rail_y) > tol:
                        bad.append({"ref": c["name"], "fault": "shunt top not on the rail line",
                                    "section": section, "node": node})
                    if column_x is None:
                        column_x = top[0]
                    elif abs(top[0] - column_x) > tol:
                        bad.append({"ref": c["name"], "fault": "chain member out of its column",
                                    "section": section, "node": node})
                    if prev_bottom is not None and top[1] >= prev_bottom:
                        bad.append({"ref": c["name"], "fault": "chain member not below the one above",
                                    "section": section, "node": node})
                    prev_bottom = bottom[1]
        for p in lay["parallel"]:
            pts = [tuple(v) for v in (pins.get(p["name"]) or {}).values()]
            if pts and max(y for _, y in pts) >= rail_y:
                bad.append({"ref": p["name"], "fault": "parallel part not below the rail",
                            "section": section})
    return bad
