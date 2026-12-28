"""The simulation schematic: one sheet, in sections, that runs when you press Simulate.

GENERIC MODEL, NOT MP2888A. The controller reproduces the MP2888A's control law --
constant on-time with input feed-forward, a trimming integrator, two interleaved phases --
out of stock ADS parts. It is not the vendor's model and has none of its digital
behaviour. That label belongs on the sheet, not only in this docstring.

The sheet is laid out by SECTION rather than by component type, because the complaint it
answers was that the parts were isolated and it was impossible to see where the input was,
where the load was, or how the switches and the controller were modelled.

Section membership is recorded as each part is added, never inferred from its name
afterwards. Name matching looked tidy and was not: the gate driver's RGH1 and the
dead-time AND gate's RGH1 are different parts that a prefix rule reads as one, and it
would have filed one of them in the wrong frame and reported success.

Both phases are built by the same function, so "Phase 1 and Phase 2 use the same model" is
true by construction rather than by inspection.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import adscot as ac
from . import circuit as ck
from .loadprofile import LoadProfile
from .orient import is_ground

# Left to right along the power path, which is the convention every schematic reader
# expects: input on the left, output on the right. Control is NOT on this row -- it is
# feedback, it runs right-to-left, and putting it between the phases and the output cut
# the power path in half and dragged the feedback across the whole sheet.
SECTION_ORDER = ["Input", "Phase 1", "Phase 2", "Output and Load"]

# Drawn underneath, in the same left-to-right order. Feedback and housekeeping belong
# below the power they serve, the way higher voltages sit above lower ones.
SECTION_ROW2 = ["Control", "Auxiliary Power", "Device models"]

ALL_SECTIONS = SECTION_ORDER + SECTION_ROW2

LABEL = "generic model, not MP2888A"


# A phase index no real phase uses, for building a reference copy whose part names ARE the
# roles -- "RGHA" for RGH1A and RGH2A -- and whose nets are the names a cell's ports carry:
# the reference's "pwm", "gh" and "gl" are the gate driver's pins. Nothing is simulated
# from the reference directly; it is drawn, once, as the cell the copies instantiate.
ROLE_INDEX = ""


@dataclass
class Copy:
    """One placing of a sub-sheet's cell on the sheet above."""
    instance: str                     # the instance's name on the sheet, "DRV1"
    section: str                      # the section it is drawn in, "Phase 1"
    members: list[str]                # this copy's parts in the flat circuit, drawn inside it
    map: dict[str, str]               # port -> this copy's net
    group: str = ""                   # the cluster the instance joins on the sheet above
    role: str = ""                    # its role there, so repeated sections still align


@dataclass
class SubSheet:
    """A circuit drawn as its own cell: one schematic, one generated symbol, and an
    instance of it wherever a copy of the circuit sits on the sheet above.

    What is simulated does not change. The flat circuit keeps every copy's parts, and the
    hierarchy is how they are DRAWN: ADS netlists the cell once and instantiates it, which
    is the same circuit. "Both phases use the same driver" then holds by instantiation,
    not by construction plus a check -- and the 125-part sheet that no placement could
    rescue (PLAN 1.5) loses the parts every reference draws as one controller IC.
    """
    cell: str                         # "driver"
    purpose: str                      # what the cell is, on its banner
    parts: list                       # the reference copy's elements: canonical names and nets
    ports: list[str]                  # the nets that cross out, in symbol-pin order
    group: dict = field(default_factory=dict)    # part -> cluster inside the cell
    copies: list = field(default_factory=list)


class Sheet:
    """A circuit whose every part knows which frame it belongs in, and which part of a
    repeated section it is."""

    def __init__(self, title: str):
        self.circuit = ck.Circuit(title)
        self.section: dict[str, str] = {}
        # part name -> the name it would carry in a phase with no number. Recorded as the
        # part is built, never recovered from the name afterwards: the gate parts are
        # RGH1A and RGH2A, with the phase index in the MIDDLE, and the trailing-digit rule
        # that used to do this filed 6 of each phase's 27 parts in different places. The
        # two legs then came out in different slot orders, which is the one thing a reader
        # could previously tell at a glance.
        self.role: dict[str, str] = {}
        # section -> which repeated group it belongs to ("Phase 1" and "Phase 2" are both
        # "phase"), so the layout does not have to guess that from a trailing digit either
        self.repeat: dict[str, str] = {}
        # part name -> the cluster it is drawn in. Declared by whoever built the part
        # (adscot.declare, or the group= argument here), because the parts that work
        # together have to sit together and nothing but the builder knows which those are.
        self.group: dict[str, str] = {}
        # section -> the parts that carry its current, in order. The rail of the drawing:
        # these lie along one line, left to right, and everything else hangs from it or
        # sits in a cluster below. Only the power sections have one.
        self.spine: dict[str, list[str]] = {}
        # the cells drawn apart, and part name -> the instance it is drawn inside. A hidden
        # part is still in the circuit and its section; it is just not on the sheet above.
        self.sub: dict[str, SubSheet] = {}
        self.hidden: dict[str, str] = {}

    def declare_sub(self, sub: SubSheet) -> None:
        if sub.cell in self.sub:
            raise ValueError(f"sub-sheet {sub.cell} declared twice")
        self.sub[sub.cell] = sub

    def place_sub(self, cell: str, instance: str, section: str, members: list[str],
                  group: str = "", role: str = "") -> Copy:
        """Draw ``members`` (already added) as one instance of ``cell``.

        The port map is read off the parts rather than declared: member i IS reference
        part i, pin for pin, so every net the reference calls a port has exactly one name
        in this copy, and a copy whose parts disagree about it is refused here.
        """
        sub = self.sub[cell]
        by_name = {e.name: e for e in self.circuit.elements}
        if len(members) != len(sub.parts):
            raise ValueError(f"{cell} {instance}: {len(members)} parts for a cell of {len(sub.parts)}")
        mapping: dict[str, str] = {}
        for name, ref in zip(members, sub.parts):
            e = by_name[name]
            if type(e) is not type(ref):
                raise ValueError(f"{cell} {instance}: {name} is a {type(e).__name__}, "
                                 f"the cell's {ref.name} a {type(ref).__name__}")
            mine = ck.nodes_of(e)
            for field_, node in ck.nodes_of(ref).items():
                if node in sub.ports and mapping.setdefault(node, mine[field_]) != mine[field_]:
                    raise ValueError(f"{cell} {instance}: port {node} is {mapping[node]} "
                                     f"on one part and {mine[field_]} on {name}")
            self.hidden[name] = instance
        missing = [p for p in sub.ports if p not in mapping]
        if missing:
            raise ValueError(f"{cell} {instance}: ports {missing} touch none of its parts")
        copy = Copy(instance, section, list(members), mapping, group, role)
        sub.copies.append(copy)
        return copy

    def check_subs(self) -> None:
        """Every net that crosses a copy's boundary is one of its ports, and nothing else.

        An undeclared crossing would be a net the symbol has no pin for -- the cell would
        simulate with it floating -- and a declared port nothing crosses is the same fault
        from the other side. Ground is global and crosses freely.
        """
        by_name = {e.name: e for e in self.circuit.elements}
        for sub in self.sub.values():
            for copy in sub.copies:
                inside = set(copy.members)
                nets_in = {n for m in copy.members for n in ck.nodes_of(by_name[m]).values()}
                nets_out = {n for e in self.circuit.elements if e.name not in inside
                            for n in ck.nodes_of(e).values()}
                crossing = {n for n in nets_in & nets_out if not is_ground(n)}
                if crossing != set(copy.map.values()):
                    raise ValueError(f"{sub.cell} {copy.instance}: the nets crossing its boundary "
                                     f"are {sorted(crossing)}, its ports {sorted(copy.map.values())}")

    def add(self, section: str, *elements, group: str | None = None) -> None:
        for e in elements:
            if e.name in self.section:
                raise ValueError(f"{e.name} added twice "
                                 f"({self.section[e.name]} and {section})")
            self.section[e.name] = section
            if group:
                self.group[e.name] = group
        self.circuit.add(*elements)

    def members(self, section: str) -> list[str]:
        return [n for n, s in self.section.items() if s == section]

    def unassigned(self) -> list[str]:
        return sorted(e.name for e in self.circuit.elements if e.name not in self.section)


@dataclass
class SheetDesign:
    """The converter the sheet draws. Values come from the design, not from here."""
    vin: float = 12.0
    vout: float = 1.0
    fsw: float = 400e3
    phases: int = 2
    l_h: float = 150e-9
    l_dcr_ohm: float = 5e-4
    rds_hs_ohm: float = 2.57e-3
    rds_ls_ohm: float = 0.88e-3
    c_sw_f: float = 1.2e-9
    dead_s: float = 15e-9
    edge_s: float = 10e-9
    # input bank, output bank: (total farads, ESR ohms, ESL henries)
    cin: tuple[float, float, float] = (268e-6, 2.2e-3, 7.1e-10)
    cout: tuple[float, float, float] = (2.1e-3, 1.0e-3, 5.0e-10)
    # estimated PCB copper
    l_hot_h: float = 1e-9
    r_hot_ohm: float = 5e-3
    c_vin_pin_f: float = 200e-9
    r_out_path_ohm: float = 2e-4
    l_out_path_h: float = 3e-10
    r_gnd_path_ohm: float = 1e-4
    l_gnd_path_h: float = 2e-10
    load: LoadProfile = field(default_factory=LoadProfile)
    gain_ac: float = 8e3
    # Both measured from a run, not assumed. A lossless on-time runs the loop fast, and a
    # phase lag sized from the nominal frequency interleaves to the wrong angle when the
    # loop does not keep that frequency.
    ton_scale: float = 1.0
    interleave_s: float | None = None
    # Rotation by measured phase current, as a real multiphase controller does, rather
    # than a fixed T/n delay. DEFAULT OFF, because the rotation built here is worse than
    # the delay it was meant to improve on: routing every pulse to whichever phase a
    # 25 us filter says is behind is bang-bang control, and it duly bangs -- one phase
    # takes every pulse until it overtakes, then the other does. Sharing went from 1.5%
    # to 80% and the phase currents swung 80 A about a 10 A mean. A real controller
    # re-decides per pulse against a current reference, it does not hand the whole
    # on-time to one leg until a slow average tips over. Kept, off, because the fixed
    # delay cannot express a sharing failure at all and this is the direction that can.
    rotate: bool = False
    share_tau_s: float = 25e-6


def _phase(k, d: SheetDesign, groups: dict | None = None) -> tuple[list, list, list[str]]:
    """One phase: its power stage, its gate driver, and the names of the parts that carry
    the current, in order. Both phases are this function, so they cannot drift apart."""
    q = str(k)
    sw, lx, gh, gl = f"sw{q}", f"lx{q}", f"gh{q}", f"gl{q}"
    bridge = [
        ck.Switch(f"SHS{q}", "vic", sw, gh, d.rds_hs_ohm, v_full=1.0, v_th=0.5),
        ck.Switch(f"SLS{q}", sw, "0", gl, d.rds_ls_ohm, v_full=1.0, v_th=0.5),
        ck.Diode(f"DLS{q}", "0", sw, "DBODY"), ck.Diode(f"DHS{q}", sw, "vic", "DBODY"),
        ck.C(f"CSW{q}", sw, "0", d.c_sw_f),
    ]
    coil = [
        ck.L(f"L{q}", sw, lx, d.l_h, ic_a=0.0),
        ck.R(f"RDCR{q}", lx, "vout", d.l_dcr_ohm),
    ]
    ac.declare(groups, f"half-bridge {q}".strip(), bridge)
    ac.declare(groups, f"inductor {q}".strip(), coil)
    driver = (ac.dead_time(q, f"pwm{q}", f"ghl{q}", f"gll{q}", d.dead_s, groups)
              + ac.gate_drive(f"DRVH{q}", f"ghl{q}", gh, d.edge_s, groups=groups)
              + ac.gate_drive(f"DRVL{q}", f"gll{q}", gl, d.edge_s, groups=groups))
    # the current's path: in at the input rail, through the high side, the inductor and
    # its DCR, out at the output. The low side hangs from the switch node to ground.
    return bridge + coil, driver, [f"SHS{q}", f"L{q}", f"RDCR{q}"]


def build(d: SheetDesign, tstop_s: float) -> Sheet:
    """The whole sheet as one circuit, ready to simulate, with its sections recorded."""
    sh = Sheet(f"two-phase buck, closed loop in ADS ({LABEL})")
    cin_c, cin_esr, cin_esl = d.cin
    cout_c, cout_esr, cout_esl = d.cout
    p = ac.CotParams(fsw=d.fsw, vout=d.vout, vin_nom=d.vin, ton_scale=d.ton_scale)

    # Input: supply, bulk bank with its own ESR and ESL, then the copper to the IC pin.
    # The ESR terminates at ground, not the ESL -- see buck._banks for why that matters.
    sh.add("Input",
           ck.VDC("VIN", "src", "0", d.vin),
           ck.R("RSRC", "src", "vin", 0.02), group="source")
    sh.add("Input",
           ck.C("CIN", "vin", "cina", cin_c, ic_v=d.vin),
           ck.L("LIN", "cina", "cinb", cin_esl),
           ck.R("RIN", "cinb", "0", cin_esr), group="input bank")
    sh.add("Input",
           ck.L("LHOT", "vin", "vh", d.l_hot_h),
           ck.R("RHOT", "vh", "vic", d.r_hot_ohm),
           ck.C("CVIC", "vic", "0", d.c_vin_pin_f, ic_v=d.vin), group="hot loop")
    sh.spine["Input"] = ["RSRC", "LHOT", "RHOT"]

    # Every phase is built by the same function, so the reference phase's parts line up
    # with each real phase's part for part, in order. That is where the roles come from:
    # no string surgery, and it is wrong only if _phase stops being one function, which
    # the check below would catch.
    # The gate driver -- dead time, then gate drive into the switches -- is one circuit
    # placed once per phase, so it is drawn once, as its own cell, and instantiated. The
    # reference copy IS that cell: built with no phase index, its parts are named RGHA and
    # its nets pwm, gh and gl, which are the symbol's pins.
    ref_groups: dict = {}
    ref_power, ref_driver, _ = _phase(ROLE_INDEX, d, ref_groups)
    sh.declare_sub(SubSheet(
        "driver",
        "GATE DRIVER of one phase: dead time, then gate drive into the switches. One cell, "
        "placed once per phase on the sheet above; the phases cannot differ.",
        ref_driver, ["pwm", "gh", "gl"], {e.name: ref_groups[e.name] for e in ref_driver}))
    reference = ref_power + ref_driver
    for k in range(1, d.phases + 1):
        power, driver, spine = _phase(k, d, sh.group)
        parts = power + driver
        if [type(e).__name__ for e in parts] != [type(e).__name__ for e in reference]:
            raise ValueError(f"phase {k} is not built like the reference phase: "
                             f"{len(parts)} parts against {len(reference)}")
        sh.add(f"Phase {k}", *parts)
        sh.repeat[f"Phase {k}"] = "phase"
        sh.spine[f"Phase {k}"] = spine
        for e, ref in zip(parts, reference):
            sh.role[e.name] = ref.name
        sh.place_sub("driver", f"DRV{k}", f"Phase {k}", [e.name for e in driver],
                     group=f"driver {k}", role="DRV")
    sh.circuit.models.append(ck.DiodeModel("DBODY", 1e-12, 1.05, 0.01))
    # the model card is drawn as a part, so it needs a frame like everything else
    sh.section["DBODY"] = "Device models"
    sh.group["DBODY"] = "models"

    sh.add("Output and Load",
           ck.C("COUT", "vout", "couta", cout_c, ic_v=0.0),
           ck.L("LOUT", "couta", "coutb", cout_esl),
           ck.R("ROUT", "coutb", "0", cout_esr), group="output bank")
    sh.add("Output and Load",
           ck.R("ROUTP", "vout", "vop", d.r_out_path_ohm),
           ck.L("LOUTP", "vop", "vload", d.l_out_path_h), group="output path")
    sh.add("Output and Load",
           d.load.element("ILOAD", "vload", "lgnd"),
           ck.R("RGNDP", "lgnd", "lgp", d.r_gnd_path_ohm),
           ck.L("LGNDP", "lgp", "0", d.l_gnd_path_h), group="load")
    # the load and its ground return hang from the end of the output path, the way the
    # output bank hangs from its start
    sh.spine["Output and Load"] = ["ROUTP", "LOUTP"]

    trigger = "fire" if (d.phases > 1 and d.rotate) else "fire1"
    sh.add("Control", *ac.feedback("", "sw1", "vout", trigger, ac.LoopParams(
        vref=d.vout, gain_ac=d.gain_ac, dead_s=d.dead_s, edge_s=d.edge_s), sh.group))
    sh.add("Control", *ac.one_shot("1", "vic", "fire1", "pwm1", p, sh.group))
    if d.phases > 1:
        if d.rotate:
            # Each pulse goes to the phase carrying less current, which is what a real
            # multiphase controller does and what a fixed delay cannot express.
            sh.add("Control", *ac.rotate("R", "fire", "lx1", "lx2", "fire1", "fire2",
                                         tau_s=d.share_tau_s, groups=sh.group))
        else:
            sh.add("Control",
                   ck.Delay("DPH", "fire1", "fire2",
                            d.interleave_s or 1 / (d.fsw * d.phases)),
                   ck.R("RDPH", "fire2", "0", 50.0), group="interleave")
        sh.add("Control", *ac.one_shot("2", "vic", "fire2", "pwm2", p, sh.group))

    # The controller is what every reference draws as one IC, and it is drawn as one
    # cell with the nets that cross its boundary as pins. Placed once, so its parts are
    # their own reference and the port map is the identity; the cell is the Control
    # section moved one level down, and the sheet above keeps one symbol of it.
    members = sh.members("Control")
    inside = set(members)
    ports = ["vic", "sw1", "vout"] + [f"pwm{k}" for k in range(1, d.phases + 1)]
    if d.phases > 1 and d.rotate:
        ports += ["lx1", "lx2"]                  # the rotation senses both phase currents
    sh.declare_sub(SubSheet(
        "controller",
        f"CONSTANT-ON-TIME CONTROLLER ({LABEL}): ripple-injected feedback, a trimming "
        "integrator, one one-shot per phase, interleaved by a fixed delay. One cell, placed "
        "once on the sheet above; every reference draws this as one IC.",
        [e for e in sh.circuit.elements if e.name in inside], ports,
        {n: sh.group[n] for n in members}))
    sh.place_sub("controller", "CTRL", "Control", members, group="controller", role="CTRL")

    # Auxiliary rails: behavioural sources, labelled as such rather than modelled.
    sh.add("Auxiliary Power",
           ck.VDC("V5", "v5", "0", 5.0), ck.R("R5", "v5", "0", 1e3), group="5 V rail")
    sh.add("Auxiliary Power",
           ck.VDC("V3P3", "v3p3", "0", 3.3), ck.R("R3P3", "v3p3", "0", 1e3), group="3.3 V rail")

    sh.circuit.tran = ck.Tran(tstop_s / 20000, tstop_s, 1e-9, True, "gear", None, 1e-4)
    sh.check_subs()
    return sh


# The data display the requirement asks for. Voltages are nodes; currents are not, so they
# are read as the drop across copper that is in the circuit anyway -- the source lead for
# the input, the inductors' own DCR for each phase, and the output path for the load. No
# probe components are added to make the display work: a current you can only see by
# inserting something that is not on the board is not the current the board has.
DISPLAY_SIGNALS = [
    ("VIN",            "node",  "vin"),
    ("input current",  "shunt", ("src", "vin", "r_src")),
    ("SW1",            "node",  "sw1"),
    ("SW2",            "node",  "sw2"),
    ("IL1",            "shunt", ("lx1", "vout", "l_dcr_ohm")),
    ("IL2",            "shunt", ("lx2", "vout", "l_dcr_ohm")),
    ("PWM1",           "node",  "pwm1"),
    ("PWM2",           "node",  "pwm2"),
    ("VOUT",           "node",  "vout"),
    ("load current",   "shunt", ("vout", "vop", "r_out_path_ohm")),
    ("5 V",            "node",  "v5"),
    ("3.3 V",          "node",  "v3p3"),
]


def display_signals(res, d: SheetDesign) -> dict:
    """Everything the display has to show, by the name the requirement gives it."""
    import numpy as np
    r_src = 0.02
    out = {"time": np.asarray(res["time"])}
    for label, kind, how in DISPLAY_SIGNALS:
        if kind == "node":
            out[label] = np.asarray(res[how]) if how in res else None
        else:
            a, b, attr = how
            ohm = r_src if attr == "r_src" else getattr(d, attr)
            out[label] = ((np.asarray(res[a]) - np.asarray(res[b])) / ohm
                          if a in res and b in res else None)
    return out


def missing_signals(res, d: SheetDesign) -> list[str]:
    return [k for k, v in display_signals(res, d).items() if v is None]


def _overlap(a, b, slack: float = 0.0) -> bool:
    return (a[0] < b[2] - slack and b[0] < a[2] - slack
            and a[1] < b[3] - slack and b[1] < a[3] - slack)


def readability(geometry: dict, sections: dict, intent: dict | None = None,
                layout: dict | None = None, groups: dict | None = None) -> dict:
    """Check a drawn sheet against the complaint it exists to answer.

    "Parts are still isolated and text are stacked on top of each other" is a geometric
    statement, so it can be checked geometrically rather than argued about: every part
    inside the frame of its own section, frames that do not run into each other, and no
    two labels occupying the same space.

    Given ``intent`` (``core.orient.plan`` over the rendered circuit) it also answers
    whether each part is drawn the way round it was meant to be, read from the pin
    coordinates on the sheet rather than from the request that drew it. Without it that
    question is left out rather than answered with a default: these three checks all
    returned ``readable: True`` on a sheet that read as a parts bin, and silently widening
    their scope is how that happens again.

    Given ``layout`` (``core.arrangement.plan`` over the same circuit) it also checks the
    arrangement: every spine part on its rail in order, every shunt stacked upright under
    its node, and no section still drawn as a uniform lattice -- read from the pins and
    the part positions on the sheet, not from what the planner asked for.
    """
    parts = geometry.get("parts") or {}
    rects = [list(map(float, r)) for r in (geometry.get("rects") or [])]
    texts = geometry.get("texts") or []

    outside = []
    for name, box in parts.items():
        box = list(map(float, box))
        if not any(_overlap(box, r) and box[0] >= r[0] - 0.5 and box[2] <= r[2] + 0.5
                   for r in rects):
            outside.append(name)

    frame_clashes = [(i, j) for i in range(len(rects)) for j in range(i + 1, len(rects))
                     if _overlap(rects[i], rects[j], slack=0.01)]

    # a blank line is drawn as a space to keep its height; two of those sharing a spot is
    # not the "text stacked on text" complaint, so only real labels are compared
    texts = [t for t in texts if (t.get("text") or "").strip()]

    def stacked_in(items):
        out = []
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                if _overlap(list(map(float, items[i]["bbox"])),
                            list(map(float, items[j]["bbox"])), slack=0.01):
                    out.append((items[i]["text"][:40], items[j]["text"][:40]))
        return out

    stacked = stacked_in(texts)
    # The net names on the wires and each part's name where ADS annotates it are text a
    # reader has to read too, and any two on one spot are the same complaint. They are
    # read back only since the picture needed them, and the first comparison found 22
    # on the simulation sheet (a switch's annotation block over its neighbours' names,
    # net names on part names) and none on the deliverable. Reported, not yet gating:
    # the placement has to learn the annotation boxes before the gate can close.
    words = list(texts)
    words += [{"text": t.get("text") or "", "bbox": t["bbox"]} for t in (geometry.get("labels") or [])
              if (t.get("text") or "").strip()]
    words += [{"text": name, "bbox": inst["annotation"]}
              for name, inst in (geometry.get("instances") or {}).items()
              if inst.get("annotation") and not inst.get("sim")]
    stacked_words = [pair for pair in stacked_in(words) if pair not in stacked]

    wrong_way = []
    if intent:
        from .orient import violations
        wrong_way = violations(intent, geometry.get("pins") or {})

    out = {
        "parts": len(parts), "frames": len(rects), "labels": len(texts),
        "texts_compared": len(words), "texts_on_top_of_each_other": stacked_words,
        "parts_outside_any_frame": outside,
        "frames_that_overlap": frame_clashes,
        "labels_on_top_of_each_other": stacked,
        "readable": not outside and not frame_clashes and not stacked,
    }
    if intent:
        out["parts_drawn_the_wrong_way"] = wrong_way
        out["readable"] = out["readable"] and not wrong_way
    if layout is not None:
        # an EMPTY layout is a sheet with no rail -- a cell of clusters -- and its spacing
        # is still checked; only a caller that passes nothing opts out. The driver cell was
        # judged with no spacing check at all until this said "is not None"
        from .arrangement import faults, spacing
        off_rail = faults(geometry.get("pins") or {}, layout)
        centres = {n: ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
                   for n, b in ((n, list(map(float, b))) for n, b in parts.items())}
        lattice = spacing(centres, sections, groups or {}, layout)
        out["parts_off_their_rail"] = off_rail
        out["group_separation"] = lattice["group_separation"]
        out["sections_still_a_lattice"] = lattice["sections_still_a_lattice"]
        out["readable"] = (out["readable"] and not off_rail
                           and not lattice["sections_still_a_lattice"])
    return out
