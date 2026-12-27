# Automating schematic design and simulation

## The problem this has to solve

Generating a schematic or a simulation is not the hard part. Deciding whether what came
out is any good is the hard part, and everything in this project that went wrong went
wrong there.

Four defects sat in the ADS backend for the entire project and were found only when the
switch model was finally tested on its own against a datasheet: initial conditions
silently discarded, so every run started from a dead board; the solver ladder inert, so
its fallbacks never did anything; capacitor banks reaching ground through their ESL, which
put the input node at tens of megavolts once a cycle while the waveforms stayed plausible;
and both switches of a leg conducting together every cycle at 929 A. None of these made
anything fail. They made things produce confident numbers.

The same pattern in the drawing: the sheet passed every geometric check -- nothing outside
a frame, no frames overlapping, no labels stacked -- and read as a parts bin. `readable:
True` and *unreadable* were true at the same time, and only rendering it settled the
question.

And the same pattern in validation: a gate edge 2.5 times too slow passed the Figure 7
loss check, because a constant fitted to the same curve absorbed the error without the
agreement degrading.

So the organising principle is not "generate better". It is:

> **Every generated artefact needs an independent check that is capable of failing, and
> the check must be stated in terms a person can argue with.**

Checks that cannot fail are decoration. Checks that restate what the generator did are
circular. Both are worse than nothing, because they read like assurance.

---

## Where it stands

### Working, and checked

| | How it is checked |
| --- | --- |
| R01–R22 verification | runs end to end, reproducible bit-for-bit across two runs |
| Switch model | measured against TDA21472 Figure 7, 8.8% worst over a 4:1 current range |
| Closed-loop COT in ADS | regulates from a dead start to 0.19% |
| Five test cases | each gated on steady state, time-step halving, switch-node sanity |
| Provenance | 14 values sourced, 12 assumed and each carrying a range |
| Sheet / parts cross-check | compares the simulation sheet with the real parts, by construction |
| BOM, report, people/machine split | generated, with gaps named rather than hidden |

### Built, not trustworthy

- **Averaged model.** Four real defects found and fixed; still does not regulate. Not
  usable until it does.
- **Current-sharing rotation.** Worse than the fixed delay it replaced -- 55–80% spread
  against 0.3–1.5%. Off by default.
- **Beat-frequency test.** Runs, shows no failure, and cannot show one: the fixed T/2
  interleave removes the mechanism it is testing for.

### Not automated at all

- **Layout.** No board, so 19 of 20 checks carry INCOMPLETE and every layout-dependent
  number assumes ideal copper.
- **Gerber / manufacturing output.** Needs GUI-driven AEL.
- **Schematic drawing to a reviewable standard.** The subject of Phase 1.

---

## Phase 1 — Schematics a reviewer would accept

The reference schematics supplied show what is missing, and it is specific.

**1.1 Grouping with variable spacing.** The single biggest difference. In every reference
a part sits beside the node it serves -- compensation at the compensation pin, input
capacitors under the input node, the feedback divider between output and ground.
Proximity carries meaning. A uniform grid carries none, and slot-swapping on one cannot
create meaning because every slot is equidistant: it only reorders. Needs sub-circuit
detection (a phase leg, a capacitor bank, an RC network), tight packing within a group,
whitespace between groups.

**1.2 Rotation and mirroring.** Every part is currently placed at angle 0. References put
every ground-referenced capacitor vertical and resistors along the path they serve. Cheap
to implement, large visually, and the schema already exists in the literature (the
EEschematic JSON carries `rotation` and `flip`).

**1.3 Ground and power as symbols.** Ground is currently the net name `"0"`; references use
a local symbol pointing down, repeated freely rather than wired across the page. Power
rails point up. This is convention, it is checkable, and it removes long crossing wires.

**1.4 Repeated sections drawn identically.** Half-done. The current rule strips a trailing
phase digit, so `RM1A` and `RGH1A` -- digit in the middle -- still land differently: 15 of
32 phase parts mismatch. Needs the phase index to be carried explicitly by the builder
rather than recovered from the name.

**1.5 Hierarchy.** 144 parts on one flat sheet may be past what any placement can rescue.
Sub-sheets per section with a top-level block diagram. This is a judgement call about the
deliverable, not a technical one, and needs the user's decision.

**1.6 The render-and-critique loop.** Now possible and not before: `sheetview` draws the
geometry read back out of ADS, so a generated sheet can be looked at, criticised and
revised. This is the loop the EEschematic paper calls Visual Chain-of-Thought, and it is
what found both layout faults the geometric checks passed. Automate: render after every
placement change, compare against the reference set, keep the rules that survive.

**1.7 Turn the references into rules.** From `design/references/COMPARISON.md`: a part
should be nearer the parts it shares a net with than the sheet average; a capacitor with
one end on ground should be vertical; ground should be a symbol; an IC's control pins left
and power pins right; whitespace between groups, not between parts. Each is mechanically
checkable and each can fail.

**Ceiling, stated plainly.** Symbol shapes belong to the ADS library and routing to its
router. The achievable outcome is a competently arranged ADS schematic, not something that
looks hand-drawn.

---

## Phase 2 — Close the simulation gaps

**2.1 Layout extraction.** The highest-value item in the whole plan. It clears the
INCOMPLETE status on 19 of 20 checks, closes R21, and replaces the assumed hot-loop
inductance -- which is what the switch-node stress currently rests on -- with an extracted
one. Everything downstream of "assume ideal copper" stays provisional until this exists.

**2.2 Make the suite read sourced values.** The verification still reads `ic.t_edge`, an
unsourced 10 ns, while the datasheet gives 3.94 ns; dead time is then derived from it, so
one unsourced number feeds two. The simulation sheet already reads the sourced figure. The
suite should too, and the numbers will move.

**2.3 A working averaged model.** Fast loop-gain and load-step checks, seconds instead of
tens of minutes. Four defects already fixed; the remaining fault is in the operating
point. Worth finishing because it makes design iteration cheap, but it is a cross-check,
never evidence -- every compensator value in it is assumed.

**2.4 Current sharing that can fail.** The beat test cannot falsify a sharing risk while
interleaving is a fixed delay. Needs per-pulse arbitration against a shared current
reference, which is what the real part does, rather than electing a winner on a slow
filter.

**2.5 Start-up.** The switch node reaches −8.33 V against a −5 V absolute minimum. This is
the one outright design failure found so far and it is unaddressed.

---

## Phase 3 — Generalise past this converter

The flow is currently a buck converter with a buck suite. To automate *schematic design*
rather than *this schematic*:

- A substructure library -- phase leg, capacitor bank, feedback divider, gate drive,
  auxiliary rail -- each with a known-good relative placement. This is what makes Phase
  1.1 reusable rather than a one-off, and it is the piece the EEschematic paper leans on
  hardest.
- Topology-independent checks: the gates (steady state, time-step, physical sanity) and
  the provenance rule already generalise. The suites do not.

---

## Phase 4 — The loop itself

End to end: spec → parts → schematic → simulation → report, with the review gates between
stages that already exist. The missing pieces are Phases 1 and 2; the staging is built.

**What must stay human, and should be designed to stay human:**

- Accepting a risk. A model can say the switch node exceeds its rating; only a person
  decides whether to spend a part number on it.
- Part selection judgement where the data is incomplete, which it usually is.
- Deciding what the deliverable is -- flat sheet or hierarchy, what a reviewer needs.
- Design intent. The references annotate *why*, and no generator knows why.

---

## Risks, in the order I would worry about them

1. **A check that cannot fail.** The most dangerous output of this project is a confident
   number nobody can argue with. Every new check should be tested by breaking the thing it
   checks and confirming it notices.
2. **Fitted constants absorbing input errors.** Already happened once. Any free parameter
   fitted to the curve it is validated against will hide a wrong input.
3. **Assumed values passing as facts.** The provenance list is hand-written, so it covers
   what its author remembered -- it missed the body-diode parameters entirely until a
   reader spotted them on a symbol. It should scan the code for hard-coded constants, not
   rely on recall.
4. **Vendor models that cannot be obtained.** R14/R15 rests on one unsourced compensation
   constant and no MP2888A model is available. This will not resolve itself.
5. **Tooling dependence.** ADS has no headless render and no Verilog-A API; AEL's
   design-level functions are undefined headless. Several directions are closed, and
   finding that out costs a day each time.
