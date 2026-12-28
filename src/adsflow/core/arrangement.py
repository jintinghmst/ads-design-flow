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

On the deliverable schematic the rail passes THROUGH an IC -- in at its VIN pin, out at
its SW pin -- and the IC's other pins each carry a little circuit of their own: the
compensation at COMP, the divider at FB, the bootstrap at BST. Those hang from the pin
they serve, in a row running away from the IC at the pin's height. That is the second
thing every reference does, and the first thing a reader looks for.

What is declared and what is derived. The builder (or ``declare.derive``) declares the
SPINE of each power section: the parts that carry the current, in order, an IC among
them with the two pins the rail enters and leaves by, or a bare net for a section that is
only a bank under a rail. Everything else here is derived from the netlist: which nodes
the spine passes through, which parts hang from each node and in what order down to
ground, which parts sit in parallel with a spine part, and which hang from which IC pin.

What can fail. :func:`faults` takes the pin coordinates read back off the drawn sheet and
compares them with the plan: spine parts collinear and in order, every shunt stacked
upright under its node with the ground end down, parallel parts below the rail, every
pin's parts on that pin's row and within reach of it. It is checked against the drawing
rather than against the positions the planner asked for, because a check that grades the
generator's intent cannot fail, and this project has written one of those already.
:func:`spacing` is the other half: it names any section whose whitespace falls evenly
between parts instead of between groups.
"""
from __future__ import annotations

import statistics

from .orient import is_ground

# Whitespace that falls between groups and not between parts: the nearest part outside a
# part's own group should be this many times further away than the nearest part inside
# it. On the old grid both were 3.6 and the ratio was 1.0.
GROUP_SEPARATION = 1.5

# A net on at most this many pins is one a part can hang from an IC pin by; wider nets are
# rails, labelled at every pin, and nothing is drawn beside them.
LOCAL_FANOUT = 5

# A part hanging from an IC pin sits this far along the pin's row at most.
PERIPHERY_REACH = 14.0


def path_pins(part: dict) -> dict[str, str]:
    """The pins a part carries current between: both of a two-terminal part, pins 1 and
    2 of a switch (3 and 4 are its control port)."""
    pins = part.get("pins") or {}
    if part.get("kind") == "Switch":
        return {k: v for k, v in pins.items() if k in ("1", "2")}
    if part.get("kind") == "Connector":
        return {}                     # a header carries no current between its pins
    return dict(pins) if len(pins) == 2 else {}


def _other(pins: dict[str, str], pin: str) -> tuple[str, str]:
    """(pin, net) of the end that is not ``pin``."""
    (k, v), = [(k, v) for k, v in pins.items() if k != pin]
    return k, v


def fanout(placed: list[dict]) -> dict[str, int]:
    """{net: how many PARTS are on it}. Parts, not pins: a power stage drawn with all
    its datasheet pins puts six VIN pins and ten SW pins on nets that have two parts on
    them, and counting pins made its switch node a rail and lost the stage."""
    out: dict[str, set] = {}
    for e in placed:
        for net in (e.get("pins") or {}).values():
            out.setdefault(net, set()).add(e["name"])
    return {net: len(refs) for net, refs in out.items()}


def _entry(e, by_name: dict) -> tuple:
    """A spine entry as (name, {pin: net}) for a part, or (None, net) for a bare node.

    A string names a two-terminal part. A dict with ``name``, ``left_pin`` and
    ``right_pin`` names an IC and the two pins the rail passes through. A dict with
    ``net`` is a node with no part: a section that is only a bank under a rail.
    """
    if isinstance(e, str):
        return e, path_pins(by_name[e])
    if "net" in e:
        return None, e["net"]
    pins = by_name[e["name"]].get("pins") or {}
    return e["name"], {str(e["left_pin"]): pins[str(e["left_pin"])],
                       str(e["right_pin"]): pins[str(e["right_pin"])]}


def plan(placed: list[dict], spine: dict[str, list], sections: dict[str, str]) -> dict:
    """Per section with a declared spine: nodes, spine parts with their left and right
    pins, the shunt chains under each node, the parallel parts, what hangs from each IC
    pin, and whatever is left.

    A chain is followed from a spine node through two-terminal parts along nets nobody else
    in the section uses, until it reaches ground; a path that forks, or that ends on a
    live node, is not a shunt and is left to the clusters. A part with both ends on spine
    nodes is in parallel with the spine part between them. A part on a local net that an
    IC's pin is on hangs from that pin, and one more part may follow it along a private
    net.
    """
    by_name = {e["name"]: e for e in placed}
    fan = fanout(placed)
    out: dict = {}
    # every section is planned, with a spine where one is declared: a section with no
    # rail -- the controller, a regulator -- still has ICs whose pins carry parts, and
    # the first version planned only the declared sections, which left the controller's
    # periphery to the clusters, exactly the field of parts this exists to end
    for section in sorted(set(sections.values())):
        entries = spine.get(section) or []
        members = [n for n, s in sections.items() if s == section and n in by_name]
        named = [e if isinstance(e, str) else e.get("name") for e in entries]
        if any(n is not None and n not in by_name for n in named):
            continue
        parsed = [_entry(e, by_name) for e in entries]
        spine_parts: list = []
        if not parsed:
            nodes = []
        elif all(name is None for name, _ in parsed):
            nodes = [net for _, net in parsed]
        else:
            parts = [(name, pp) for name, pp in parsed if name is not None]
            nets = [set(pp.values()) for _, pp in parts]
            if len(parts) == 1:
                left = sorted(nets[0])[0]
                nodes = [left] + sorted(nets[0] - {left})
            else:
                nodes = [next(iter(nets[0] - nets[1]))]
                for i in range(len(parts) - 1):
                    nodes.append(next(iter(nets[i] & nets[i + 1])))
                nodes.append(next(iter(nets[-1] - {nodes[-1]})))
            for i, (name, pp) in enumerate(parts):
                e = by_name[name]
                kind = e.get("kind", "")
                if len(e.get("pins") or {}) > 2 and kind != "Switch":
                    kind = "IC"
                spine_parts.append({"name": name,
                                    "left_pin": next(k for k, v in pp.items() if v == nodes[i]),
                                    "right_pin": next(k for k, v in pp.items() if v == nodes[i + 1]),
                                    "kind": kind})
        taken = {s["name"] for s in spine_parts}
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

        # what hangs from each IC pin: the parts on the pin's local net, then one more
        # along a private net, so an RC at COMP is drawn as the RC at COMP
        periphery: dict = {}
        for ic in members:
            e = by_name[ic]
            pins = e.get("pins") or {}
            if len(pins) <= 2 or e.get("kind") == "Switch":
                continue
            hang: dict = {}
            for pin, net in pins.items():
                if is_ground(net) or net in node_set or fan.get(net, 0) > LOCAL_FANOUT:
                    continue
                row = []
                for m in sorted(on_net.get(net, [])):
                    if m in taken or m == ic:
                        continue
                    pp = path_pins(by_name[m])
                    if len(pp) != 2:
                        continue
                    near = next(k for k, v in pp.items() if v == net)
                    far_pin, far = _other(pp, near)
                    row.append({"name": m, "near_pin": near, "far_pin": far_pin})
                    taken.add(m)
                    if not is_ground(far) and fan.get(far, 0) == 2:
                        nxt = [q for q in on_net.get(far, []) if q != m and q not in taken
                               and len(path_pins(by_name[q])) == 2]
                        if len(nxt) == 1:
                            q = nxt[0]
                            qp = path_pins(by_name[q])
                            qn = next(k for k, v in qp.items() if v == far)
                            row.append({"name": q, "near_pin": qn, "far_pin": _other(qp, qn)[0]})
                            taken.add(q)
                if row:
                    hang[pin] = row
            if hang:
                periphery[ic] = hang
        rest = [n for n in members if n not in taken]
        out[section] = {"nodes": nodes, "spine": spine_parts, "shunts": shunts,
                        "parallel": parallel, "periphery": periphery, "rest": rest}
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
            boxy = s.get("kind") in ("Switch", "IC")
            # A switch is a two-port box whose path pins share one edge (measured on ADS
            # 2026: SDD2P's pins 1 and 2 sit 0.25 apart at x = 0), and an IC's VIN and SW
            # pins are wherever its symbol puts them; neither lies left to right, and
            # neither sits on the rail line. They are in the rail if they are in order.
            if not boxy and (abs(left[1] - right[1]) > tol or right[0] <= left[0]):
                bad.append({"ref": s["name"], "fault": "spine part not lying left to right",
                            "section": section})
            if s.get("kind") == "IC":
                # The rail passes through an IC in at VIN and out at SW. A symbol drawn
                # from a declared pinout puts the two level, on the rail line; one with
                # its pins alternated by number has them wherever they fell, and the
                # rail bends through the body. Declaring the pinout is the fix.
                if abs(left[1] - right[1]) > tol:
                    bad.append({"ref": s["name"], "fault": "rail bends through the IC: its VIN "
                                "and SW pins are at different heights", "section": section})
                if rail_y is None:
                    rail_y = left[1]
                elif abs(left[1] - rail_y) > tol:
                    bad.append({"ref": s["name"], "fault": "IC's rail pins off the rail line",
                                "section": section})
            if not boxy:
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
                    if j == 0 and rail_y is not None and abs(top[1] - rail_y) > tol:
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
        if rail_y is not None:
            for p in lay["parallel"]:
                pts = [tuple(v) for v in (pins.get(p["name"]) or {}).values()]
                if pts and max(y for _, y in pts) >= rail_y:
                    bad.append({"ref": p["name"], "fault": "parallel part not below the rail",
                                "section": section})
        # a part hanging from a pin sits on that pin's row, within reach of it
        for ic, hang in (lay.get("periphery") or {}).items():
            for pin, row in hang.items():
                p = at(ic, pin)
                if p is None:
                    continue
                for m in row:
                    near = at(m["name"], m["near_pin"])
                    if near is None:
                        continue
                    if abs(near[1] - p[1]) > tol:
                        bad.append({"ref": m["name"], "fault": "not on its pin's row",
                                    "section": section, "ic": ic, "pin": pin})
                    if abs(near[0] - p[0]) > PERIPHERY_REACH:
                        bad.append({"ref": m["name"], "fault": "too far from the pin it serves",
                                    "section": section, "ic": ic, "pin": pin})
    return bad
