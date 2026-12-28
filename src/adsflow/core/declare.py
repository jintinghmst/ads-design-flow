"""Declarations for a schematic nobody built through a Sheet.

The simulation sheet is arranged from what its builder declares: which section each part
is in, which parts carry the current, which parts form a group. The deliverable schematic
-- the one built from the part selection, with the real controller, power stages and
capacitors -- has no builder of that kind: an agent placed it part by part. This derives
the same declarations for it, from two sources, in this order:

1. what the project already records. The suite's inputs name the power stage and the pin
   numbers of its VIN, SW and GND, the inductor, and every input and output capacitor by
   reference. Those are sourced, and they are taken as given.
2. the netlist. A net on RAIL_FANOUT parts or more is a rail, labelled rather than wired,
   and never the place a part is drawn by. An IC with an inductor on one of its pins is a
   switching stage, and the rail passes through it from its input pin to that one. A
   two-terminal part on a local net that touches an IC's pin belongs to that IC's section;
   the planner later hangs it from the pin. Capacitors between a rail and ground are the
   bank of the rail's source.

Everything derived here is a guess the agent can overrule by passing its own
declarations; everything taken from the records is not. The reasons are kept in
``notes`` so the sheet can say which is which.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import pinout as po_mod
from .orient import is_ground

RAIL_FANOUT = 8        # a net on this many parts or more is a rail
LOCAL_FANOUT = 5       # at most this many parts: a net a part can hang from a pin by


@dataclass
class Declarations:
    sections: dict[str, str]                      # ref -> section title
    order: list[str]                              # the power path, left to right
    row2: list[str]                               # beneath it
    spine: dict[str, list]                        # section -> spine entries (see arrangement.plan)
    groups: dict[str, str]                        # ref -> cluster
    notes: list[str] = field(default_factory=list)
    # ref -> what the planner must know a part is that its pins do not say: a two-pin
    # header looks exactly like a capacitor and would be hung under a rail as one
    kinds: dict[str, str] = field(default_factory=dict)

    def as_request(self) -> dict:
        return {"sections": self.sections, "order": self.order, "row2": self.row2,
                "spine": self.spine, "groups": self.groups, "kinds": self.kinds}


def _fanout(design) -> dict[str, int]:
    """{net: how many PARTS are on it} -- parts, not pins, for the reason arrangement.fanout gives."""
    return {net: len({ref for ref, _ in pins}) for net, pins in design.nets.items()}


def derive(design, inputs: dict | None = None, pinouts: dict | None = None) -> Declarations:
    """Sections, spines and groups for ``design`` (a ``designnet.Design``). ``pinouts`` is
    {ref: pinout.Pinout} for the ICs with a declared pinout: their VIN is the one the
    datasheet names, ahead of what the suite's inputs say, and a disagreement is noted."""
    comps = design.components
    pinouts = pinouts or {}
    fan = _fanout(design)
    rails = {n for n, k in fan.items() if k >= RAIL_FANOUT and not is_ground(n)}
    refs = (inputs or {}).get("refs") or {}
    notes: list[str] = []

    def is_ic(ref):
        return len(comps[ref].pins) > 2 and not ref.upper().startswith("J")

    def is_connector(ref):
        return ref.upper().startswith("J")

    ics = sorted(r for r in comps if is_ic(r))
    connectors = sorted(r for r in comps if is_connector(r))
    inductors = sorted(r for r in comps if r.upper().startswith("L") and len(comps[r].pins) == 2)
    two = sorted(r for r in comps if len(comps[r].pins) == 2 and r not in inductors
                 and not is_connector(r))

    # ── the switching stages: an IC with an inductor on a pin ──
    stages = []                                   # (ic, vin_pin, sw_pin, inductor, far_net)
    mpn_of = lambda r: comps[r].fields.get("MPN", "")
    named_ic = refs.get("ic")
    def pin_order(p):
        return (not p.isdigit(), int(p) if p.isdigit() else p)

    for ic in ics:
        # one stage per inductor on the IC, through ONE of the IC's pins on the
        # inductor's net: a power stage drawn with all its datasheet pins has ten SW
        # pins there, and a stage per pin made ten phases of one. The pin is the
        # pinout's first SW pin where there is a pinout, else the lowest-numbered.
        po = pinouts.get(ic)
        _, sw_declared = po_mod.rail_pins(po, list(comps[ic].pins)) if po is not None else (None, None)
        for ind in inductors:
            on_net = sorted((p for p, v in comps[ic].pins.items()
                             if v in comps[ind].pins.values() and not is_ground(v) and v not in rails),
                            key=pin_order)
            if not on_net:
                continue
            pin = sw_declared if sw_declared in on_net else on_net[0]
            net = comps[ic].pins[pin]
            far = next(v for v in comps[ind].pins.values() if v != net)
            vin_pin = None
            if po is not None:
                pv, _ = po_mod.rail_pins(po, list(comps[ic].pins))
                if pv is not None and pv == str(pin):
                    # the datasheet's VIN pin is the one the inductor is on: the
                    # schematic's pin numbers are not the datasheet's. Said, and
                    # the rail is found the old way so the sheet still draws.
                    notes.append(f"{ic}: the inductor is on pin {pin}, which the pinout "
                                 f"calls {po.by_number()[str(pin)].name}: the schematic's "
                                 f"pin numbers do not match the {po.mpn} datasheet")
                    pv = None
                if pv is not None:
                    vin_pin = pv
                    notes.append(f"{ic}: VIN is pin {pv} and SW pin {pin}, from its "
                                 f"declared pinout ({po.source})")
                    said = str(refs.get("ic_vin") or "")
                    if said and said != pv and named_ic and \
                            (ic == named_ic or mpn_of(ic) == mpn_of(named_ic)):
                        notes.append(f"{ic}: the suite's inputs say VIN is pin {said}; "
                                     f"the pinout says {pv}, which is used")
                q = po.by_number().get(str(pin))
                if q is not None and q.group not in ("sw", "vin"):
                    notes.append(f"{ic}: the inductor is on pin {pin}, which the pinout "
                                 f"calls {q.name} ({q.group}), not a switch-node pin")
            if vin_pin is None and named_ic and (ic == named_ic or mpn_of(ic) == mpn_of(named_ic)) \
                    and refs.get("ic_vin") in comps[ic].pins:
                vin_pin = str(refs["ic_vin"])
                notes.append(f"{ic}: VIN is pin {vin_pin} and SW pin {pin}, "
                             f"from the suite's inputs")
            if vin_pin is None:
                cands = [(fan.get(v, 0), p) for p, v in comps[ic].pins.items()
                         if v in rails and v != far]
                if cands:
                    vin_pin = max(cands)[1]
                    notes.append(f"{ic}: VIN taken as pin {vin_pin}, its pin on the "
                                 f"widest rail that is not the inductor's output")
            if vin_pin is not None:
                stages.append((ic, vin_pin, pin, ind, far))
    stage_ic = {s[0] for s in stages}
    vout_nets = {s[4] for s in stages}
    # the converter's output is the inductor net with the most on it; the others are bias
    main_out = max(vout_nets, key=lambda n: fan.get(n, 0)) if vout_nets else None
    vin_net = None
    for ic, vin_pin, _, _, far in stages:
        if far == main_out:
            vin_net = comps[ic].pins[vin_pin]
            break

    sections: dict[str, str] = {}
    groups: dict[str, str] = {}
    spine: dict[str, list] = {}
    titles: dict[str, str] = {}                   # ic -> its section title

    # ── the phases and the other stages ──
    k = 0
    for ic, vin_pin, sw_pin, ind, far in stages:
        if far == main_out:
            k += 1
            title = f"Phase {k}"
        else:
            title = f"{ic} {mpn_of(ic)}".strip()
        titles[ic] = title
        sections[ic] = sections[ind] = title
        groups[ic] = groups[ind] = f"{title} stage"
        spine[title] = [{"name": ic, "left_pin": vin_pin, "right_pin": sw_pin}, ind]
    phases = [t for t in spine if t.startswith("Phase ")]

    # ── the controller: the IC sharing the most local nets with the stages ──
    controller = None
    best = 0
    for ic in ics:
        if ic in stage_ic:
            continue
        shared = sum(1 for net in comps[ic].pins.values() if not is_ground(net) and net not in rails
                     and any(net in comps[s].pins.values() for s in stage_ic))
        if shared > best:
            controller, best = ic, shared
    for ic in ics:
        if ic in titles:
            continue
        titles[ic] = "Controller" if ic == controller else f"{ic} {mpn_of(ic)}".strip()
        sections[ic] = titles[ic]
        groups[ic] = titles[ic]
    if controller:
        notes.append(f"{controller} is the controller: it shares {best} local nets with the stages")

    # ── the banks, from the records where they name them ──
    cin = [r for r in (refs.get("cin") or []) if r in comps]
    cout = [r for r in (refs.get("cout") or []) if r in comps]
    if not cin and vin_net:
        cin = [r for r in two if set(comps[r].pins.values()) == {vin_net} | {g for g in fan if is_ground(g)} - set()
               and any(is_ground(v) for v in comps[r].pins.values()) and vin_net in comps[r].pins.values()]
    if not cout and main_out:
        cout = [r for r in two if main_out in comps[r].pins.values()
                and any(is_ground(v) for v in comps[r].pins.values())]
    if cin:
        notes.append(f"input bank: {len(cin)} capacitors, {'from the suite inputs' if refs.get('cin') else 'between the input rail and ground'}")
    if cout:
        notes.append(f"output bank: {len(cout)} capacitors, {'from the suite inputs' if refs.get('cout') else 'between the output and ground'}")
    for r in cin:
        sections[r], groups[r] = "Input", "input bank"
    for r in cout:
        sections[r], groups[r] = "Output", "output bank"
    if vin_net:
        spine["Input"] = [{"net": vin_net}]
    if main_out:
        spine["Output"] = [{"net": main_out}]

    # ── everything else two-terminal: to the IC it serves ──
    def touches(ref):
        """ICs with a pin on one of the part's local nets, counted by pin."""
        count: dict[str, int] = {}
        for net in comps[ref].pins.values():
            if is_ground(net) or net in rails:
                continue
            for ic in ics:
                count[ic] = count.get(ic, 0) + sum(1 for v in comps[ic].pins.values() if v == net)
        return count

    def rail_owner(net):
        """The IC that sources a rail: the stage whose inductor feeds it, else the IC with
        the fewest pins among those on it, which is the regulator rather than a load."""
        for ic, _, _, _, far in stages:
            if far == net:
                return ic
        on = [ic for ic in ics if net in comps[ic].pins.values()]
        return min(on, key=lambda ic: len(comps[ic].pins)) if on else None

    for r in two:
        if r in sections:
            continue
        t = touches(r)
        if t:
            ic = max(sorted(t), key=lambda i: (t[i], i == controller))
            sections[r] = titles[ic]
            groups[r] = f"{ic} periphery"
            continue
        nets = set(comps[r].pins.values())
        rail = [n for n in nets if n in rails]
        if rail and any(is_ground(n) for n in nets):
            owner = rail_owner(rail[0])
            if owner:
                sections[r] = titles[owner]
                groups[r] = f"{rail[0]} bank"
                continue
        sections[r] = "Other"
        groups[r] = "other"

    # ── connectors: at the rail they carry, else with the IC they mostly connect to ──
    # The output connector carries the output and the remote-sense pair; the sense pair
    # touches the controller, and counting touches put it in the controller's frame. A
    # reader looks for the output connector at the output, and the sense lines go back.
    for j in connectors:
        t = touches(j)
        nets = set(comps[j].pins.values())
        if vin_net in nets:
            sections[j] = "Input"
        elif main_out in nets:
            sections[j] = "Output"
        elif t:
            sections[j] = titles[max(sorted(t), key=lambda i: t[i])]
        else:
            sections[j] = "Other"
        groups[j] = "connectors"
    for ind in inductors:
        sections.setdefault(ind, "Other")
        groups.setdefault(ind, "other")

    order = (["Input"] if "Input" in set(sections.values()) else []) + phases \
        + (["Output"] if "Output" in set(sections.values()) else [])
    rest_titles = [t for t in dict.fromkeys(sections.values()) if t not in order]
    row2 = ([t for t in rest_titles if t == "Controller"]
            + sorted(t for t in rest_titles if t not in ("Controller", "Other"))
            + [t for t in rest_titles if t == "Other"])
    return Declarations(sections, order, row2, spine, groups, notes,
                        {j: "Connector" for j in connectors})
