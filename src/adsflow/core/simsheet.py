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
# roles. Nothing is simulated from it; only its names are read.
ROLE_INDEX = 0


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


def _phase(k: int, d: SheetDesign, groups: dict | None = None) -> tuple[list, list[str]]:
    """One phase: its parts, and the names of the ones that carry the current, in order.
    Both phases are this function, so they cannot drift apart."""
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
    ac.declare(groups, f"half-bridge {q}", bridge)
    ac.declare(groups, f"inductor {q}", coil)
    parts = (bridge + coil
             + ac.dead_time(q, f"pwm{q}", f"ghl{q}", f"gll{q}", d.dead_s, groups)
             + ac.gate_drive(f"DRVH{q}", f"ghl{q}", gh, d.edge_s, groups=groups)
             + ac.gate_drive(f"DRVL{q}", f"gll{q}", gl, d.edge_s, groups=groups))
    # the current's path: in at the input rail, through the high side, the inductor and
    # its DCR, out at the output. The low side hangs from the switch node to ground.
    return parts, [f"SHS{q}", f"L{q}", f"RDCR{q}"]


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
    reference, _ = _phase(ROLE_INDEX, d)
    for k in range(1, d.phases + 1):
        parts, spine = _phase(k, d, sh.group)
        if [type(e).__name__ for e in parts] != [type(e).__name__ for e in reference]:
            raise ValueError(f"phase {k} is not built like the reference phase: "
                             f"{len(parts)} parts against {len(reference)}")
        sh.add(f"Phase {k}", *parts)
        sh.repeat[f"Phase {k}"] = "phase"
        sh.spine[f"Phase {k}"] = spine
        for e, ref in zip(parts, reference):
            sh.role[e.name] = ref.name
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

    # Auxiliary rails: behavioural sources, labelled as such rather than modelled.
    sh.add("Auxiliary Power",
           ck.VDC("V5", "v5", "0", 5.0), ck.R("R5", "v5", "0", 1e3), group="5 V rail")
    sh.add("Auxiliary Power",
           ck.VDC("V3P3", "v3p3", "0", 3.3), ck.R("R3P3", "v3p3", "0", 1e3), group="3.3 V rail")

    sh.circuit.tran = ck.Tran(tstop_s / 20000, tstop_s, 1e-9, True, "gear", None, 1e-4)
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
    stacked = []
    for i in range(len(texts)):
        for j in range(i + 1, len(texts)):
            if _overlap(list(map(float, texts[i]["bbox"])),
                        list(map(float, texts[j]["bbox"])), slack=0.01):
                stacked.append((texts[i]["text"][:40], texts[j]["text"][:40]))

    wrong_way = []
    if intent:
        from .orient import violations
        wrong_way = violations(intent, geometry.get("pins") or {})

    out = {
        "parts": len(parts), "frames": len(rects), "labels": len(texts),
        "parts_outside_any_frame": outside,
        "frames_that_overlap": frame_clashes,
        "labels_on_top_of_each_other": stacked,
        "readable": not outside and not frame_clashes and not stacked,
    }
    if intent:
        out["parts_drawn_the_wrong_way"] = wrong_way
        out["readable"] = out["readable"] and not wrong_way
    if layout:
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
