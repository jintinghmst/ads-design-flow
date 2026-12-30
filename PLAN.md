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
| Part orientation | `orient.violations` reads the drawn pins back and fails on the old all-at-angle-0 sheet |
| Arrangement | `arrangement.faults` and `.spacing` read the drawn sheet back; both reject the grid it replaced |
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

**1.1 Grouping with variable spacing. DONE for the power path; clusters for the rest.**
The idiom was copied from `good2`, the TI PMP21872 -- a 1 V, 40 A two-phase buck, which is
this converter: the current path is a rail running left to right, the series parts sit in
it, the shunt parts hang below the node they are on, upright, side by side, down to a
ground symbol, and the whitespace falls between the clusters.

What is declared and what is derived. The builder declares each power section's SPINE
(`Input`: RSRC, LHOT, RHOT; each phase: SHS, L, RDCR; `Output`: ROUTP, LOUTP) because it
wrote those parts, and every helper in `adscot` declares the GROUP its parts belong to
through a `groups=` argument -- 40 groups, none bigger than 6, carried rather than
recovered, as sections, roles and repeats already were. `core/arrangement.py` derives the
rest from the netlist: the nodes the spine passes through, the shunt chains under each
node, the parts in parallel with a spine part. The half-bridge is never named: the low
side, the switch-node capacitor and the body diode hang under `sw` and the other diode
shadows the high side because that is what the wiring says. The worker turns the plan
into coordinates (`_arrange`) and places those parts by their PINS, measuring each
symbol's geometry so a chain stacks pin to pin; nothing is relaxed afterwards, because a
slot swap would pull a part off its rail, so the two phases match by construction.

Measured on the drawn sheet, read back from ADS: every spine part on its rail in order and
every chain upright under its node (`arrangement.faults`: none); no section a lattice
(`arrangement.spacing`: nearest part outside a group 2.17x further than inside it in the
phases, 1.83x in Control, against 1.0x on the grid); phases 27 of 27 aligned; wire
segments **238**, the fewest yet (242 on the grid, 250 with rotation); the final node
voltage unchanged to twelve figures. Rendered, the current path can be read for the first
time: in at the source, down through the bank, across the hot loop, through the high side,
down through the low side, out through the inductor to the bank and the load.

**What it does not do.** Control is 50 discrete logic parts standing in for what every
reference draws as one controller IC. They are clustered by helper now -- the one-shot's
gates, the ramp, the dead-time delays -- with whitespace between, and that is as far as
placement can take them: no arrangement of comparators and summing resistors reads like
`good2`'s U2. That is a modelling choice (PLAN 1.5, a sub-sheet or a symbol), not a
placement problem.

**Two checks had to be replaced on the way, both by the sheet they were built to pass.**
The spacing check first measured nearest-neighbour spread and could not tell clusters
drawn at one pitch from a lattice -- every nearest neighbour is at the same distance in
both -- and it called the arranged Control section a lattice. It now measures the
reference's sentence directly: how much further the nearest part outside a group is than
the nearest inside. And the per-part orientation rule of 1.2 reported six parts of the
first arranged sheet as drawn the wrong way: a bank's capacitor and ESL stand upright in
the stack although only the ESR touches ground, which one part at a time cannot know. The
intent is now layout-aware. In both cases the drawing was right and the check was narrow,
which is a better failure than the reverse and still a failure.

**Open.** A part's labels are not in its bounding box (measured: `inst.bbox` is the bare
symbol), so `read_sheet` cannot see them and the pitches are conservative guesses, not
measurements. Label stacking is unverified from this side until the API gives the label
geometry.

**1.2 Rotation. DONE.** `core/orient.py` decides, from what a part is wired to and nothing
else, that a two-terminal part with one end on ground stands upright with the ground at the
bottom and that everything else lies along the path it serves. It decides *intent*, never an
angle: an angle only means something against a symbol's own orientation, so the backend
measures the symbol it is about to place (`worker._pin_geometry`) and converts
(`worker._angle_for`). Measured on ADS 2026, every two-pin symbol in use is drawn lying
down -- so a fixed 270 degrees would work *today*, which is exactly the unsourced constant
this project keeps being bitten by.

`orient.violations` is the half that can fail: it reads the pin coordinates back off the
drawn sheet and names every part not drawn as asked. It is wired into
`simsheet.readability`, and run against the old sheet -- every part at angle 0 -- it
reports **51 of the 118 two-terminal parts as drawn the wrong way**, which is the test that
it is capable of failing at all. Of the 125 parts on the two-phase sheet, 51 now stand on a
ground symbol, 67 lie along the path they serve, and 7 have more or fewer than two pins and
are left to their own symbols. Confirmed end to end on ADS 2026
(`test_a_grounded_part_is_drawn_upright_with_its_ground_at_the_bottom`).

Measured on the drawn sheet, rule off against rule on: upright parts 0 -> 51, wire
segments **242 -> 250** (+3.3%), stacked labels 0 both, and the final node voltage
identical to thirteen significant figures -- the netlist means exactly what it did, which
is the thing that had to be true. The 242 reproduces the figure recorded in `c15d44f`, so
the comparison is measuring the same sheet that commit measured.

**And it does not fix the complaint.** Rendered and looked at, the sheet still reads as a
parts bin. Fifty-one parts standing on ground symbols is a real local gain -- which parts
terminate on ground is now legible at a glance -- but the uniform lattice dominates, and
turning half of a lattice leaves a lattice. There is still no half-bridge to see and no
current path from the input through the inductor to the load. This is 1.1's argument
arriving from the other direction: rotation was correctly scoped as cheap and locally
valuable, and the parts-bin impression breaks on grouping and variable spacing, not here.

Mirroring is not done and is not obviously needed yet.

**1.3 Ground and power as symbols. GROUND WAS ALREADY DONE; POWER CANNOT BE.** The claim
above was stale: `worker._draw_nets` has been ending every ground net on an `ads_rflib`
`GROUND` symbol -- with a shared trunk where the pins line up -- since the sheet was first
drawn with real wires, and it is confirmed on ADS 2026.

Power rails are a different matter and the answer is no. **ADS has no power-rail symbol.**
`$HPEESOF_DIR/oalibs/itemmap.txt` lists `GROUND`/`SYM_Ground` and nothing equivalent for a
supply; `GLOBALNODE` exists and its semantics are unverified; `DC_Feed` is a real RF
component and putting one on a rail would change the netlist. The ADS idiom for a rail is
the labelled stub, which is what `_draw_nets` already draws. Unless `GLOBALNODE` turns out
to be a pure annotation, "power rails point up" is a KiCad convention that does not
transfer, and chasing it would mean generating a fake one-pin symbol and hoping the
netlister ignores it.

**1.4 Repeated sections drawn identically. DONE.** The phase index is now carried by the
builder. `simsheet.build` builds a reference phase through the same `_phase()` function
with a canonical index and zips it positionally against each real phase, so `RGH1A` and
`RGH2A` both carry the role `RGH0A` by construction -- no string surgery, and wrong only
if `_phase` stops being one function, which a structural check now raises on. Sections
declare their repeat group the same way, instead of it being read off a trailing digit.

Measured on the drawn sheet, trailing-digit rule against roles: parts landing in their
counterpart's place **4 of 27 -> 27 of 27**, and the two legs are identical rather than
merely similar. Rendered, the two frames now read as two copies of one circuit, which is
the more visible of the two Phase 1 gains so far.

The plan said "15 of 32 phase parts mismatch". The sheet has 27 parts per phase, of which
6 were mis-keyed -- every `RGH*`/`RGL*` dead-time gate part. The 6 matter far more than
their number suggests: an unkeyed part sorts to the end of the ranking and shifts every
slot after it, so 6 bad keys displaced 23 parts.

**The report for this had to be replaced.** The first version counted parts whose key was
recognised and said 21 of 27 about a sheet where only 4 of 27 had landed in the right
place. It now measures where each part ended up against where its counterpart sits, and
agrees with an independent check that reads the positions back off the drawing. A check
that grades the generator's intent rather than its output is the circular kind this plan
opens by warning about, and it got written here anyway.

**Also fixed: a feature that had never reached a sheet.** No caller passed `section_row2`,
so the two-row layout of `f4bdb54` -- power path across the top, control and housekeeping
beneath -- existed in the worker and the session and applied to nothing. `f4bdb54`'s own
message records catching this exact failure once ("the function grew an argument nobody
passed, so the feature was half-built and looked finished"); it was fixed in the planner
and never at the call site. `simcases.run_case` now passes the second row, the roles and
the repeats, and a test asserts the call site keeps doing so.

**1.5 Hierarchy. DECIDED, AND THE DRIVER IS DONE.** The owner chose it: the circuits every
reference draws as one IC are drawn as their own cells and instantiated. A probe first
(`probe_hier.py`, recorded in `docs/ads-verification.md`): a schematic takes hierarchy
pins with the four calls the symbol generator already uses, a cell placed twice netlists as
`define ... end` with two instances, simulates, and reads back -- headless, on ADS 2026.

What is simulated does not change. The flat circuit keeps every copy's parts; the
hierarchy is how they are DRAWN. `simsheet.SubSheet` declares a cell -- the reference
phase, built with an EMPTY index so its part names are the roles and its nets `pwm`, `gh`,
`gl` are the symbol's pins -- and `Sheet.place_sub` hides each copy's parts behind one
instance, reading the port map off the parts pin for pin. `Sheet.check_subs` refuses a
declaration whose ports are not exactly the nets that cross the boundary, at build time,
rather than drawing a cell with a net floating. The worker builds each cell before the
sheet above measures its symbol; the review loop judges every sheet, the cells included.

Measured on ADS 2026: the sheet above goes from 125 parts to 87 with the gate driver as
one cell placed once per phase; readable, both legs 8 of 8 aligned (seven power parts and
the instance); the netlist defines the cell and instantiates it twice; and the final output
voltage of the hierarchical drawing equals the flat one's to one part in 10^9, which is the
test that it is the same converter. Wire segments on the sheet above 246 -> 169, and the
nets the router had to label rather than wire 30 -> 18: taking forty parts off the sheet
made it easier to wire, not harder. The driver cell itself: 20 parts, readable.

Two things the first drawing got wrong, both measured and fixed: a cell's symbol was
generated before the library was open (the probe made the same mistake first), and the
instances stood a unit outside their frames because `inst.bbox` is a generated symbol's
BODY and its leads reach a unit past it -- the clusters now size every slot from the box
and the pins together, which is also what lets a 5-pin controller symbol sit in a frame.

**And the controller is done.** One cell, placed once, ports `vic`, `sw1`, `vout`, `pwm1`,
`pwm2` (and the two `lx` nets when rotation is on, which `check_subs` confirms cross).
Measured on ADS 2026: the sheet above is **38 parts** -- `good2`'s scale -- readable, both
legs 8 of 8; wire segments 72, and the nets labelled rather than wired **3**, against 30 on
the flat sheet; the netlist defines both cells; the output voltage equals the flat
drawing's to one part in 10^9. The controller cell: 50 parts in 13 clusters, readable,
group separation 2.19x; the driver cell 2.63x. The Control frame on the sheet above holds
one symbol, labelled generic COT controller and not the MP2888A, which is what every
reference draws there.

One more thing the review caught. The geometry probe measures symbols in a scratch cell in
the machinery workspace, where the project's own library -- the one generated symbols live
in -- was not registered, so every generated symbol silently got no geometry and the
controller's instance was slotted as a unit part. The driver's had been doing the same
within the frame check's slack. The probe now registers the project library there. A check
that passes by slack is the quiet kind, and it took a second, larger instance to make it
loud.

**What hierarchy does not fix.** The cells' insides are still discrete logic drawn as
clusters: opening the controller shows 50 comparators and resistors as before, on their own
sheet. And every reader of the deliverable schematic (`read_schematic`, `designnet.load`,
`pin_positions`) still reads one design; hierarchy is used only on the simulation sheet,
which nothing reads back but the review. If the deliverable schematic ever goes
hierarchical, those readers descend or they lie.

**1.6 The render-and-critique loop. DONE.** `core/sheetreview.review` is the loop as one
call: draw the sheet without simulating it (a `draw_only` path in the worker: seconds, where
the simulation is minutes), read the geometry back out of ADS, run every check the project
has against that geometry -- frames, labels, orientation, rail and shunts, group
separation, repeat alignment -- render the picture, and write `simsheet.png` and
`simsheet_review.json` side by side with a one-line `verdict` naming what failed.
`review_sheet` is the tool: it builds the sheet from the real parts through the suite's own
context, so the sheet it judges is the design's. The checks are the rules the references
were turned into (1.7); the picture is for what the checks cannot reach, which is why the
tool's doc says to look at it. Confirmed on ADS 2026 in 27 seconds end to end.

What this does not do: it does not compare pixels with the reference images, and it is
not run by anything automatically -- it is a tool the flow's stage 3 now names. Wiring it
to run after every `transient` would cost a draw per simulation for sheets that have not
changed; running it after every change to the builder is the discipline, and the skill
says so.

**1.7 Turn the references into rules. DONE, with one rule found not to discriminate.**
From `design/references/COMPARISON.md`: a capacitor with one end on ground vertical
(`orient.violations`); ground a symbol (`_draw_nets`); whitespace between groups
(`arrangement.spacing`); a part beside the node it serves (`arrangement.faults`). The
proximity rule -- a part nearer its net-mates than the sheet average -- was measured on
the grid before any of this and 114 of 118 parts already satisfied it, so it cannot tell a
parts bin from a schematic; it is a guard, not a goal. The IC pin rule has nothing to
apply to while the controller is discrete logic.

**1.8 The deliverable schematic. DONE for arrangement; the symbols are the next lever.**
Everything above was done to the simulation sheet, which is a model of parasitics and can
never look like a real schematic because it is not one. The deliverable schematic -- 101
real parts: the MP2888A, two TDA21472 power stages, three inductors, 60 capacitors, 30
resistors, headers, the bias rails -- had never been through the engine: an agent had
placed it by hand. `core/declare.py` derives its declarations, taking what the records
already say first (the suite's inputs name the power stage's VIN and SW pins, the inductor
and every bank capacitor by reference) and the netlist for the rest (an IC with an
inductor on a pin is a stage; a net on eight pins or more is a rail; a part on a local
net that touches an IC pin belongs to that IC), and says in `notes` which was which. The
planner learnt three things for it: the rail passes THROUGH an IC, in at one pin and out
at another; a section can be a bare rail with a bank under it, wrapped at eight to a row;
and a part on an IC's pin hangs from that pin, upright, in a row running away from the
IC at the pin's height, with its far end down -- the compensation at COMP, the divider at
FB, the bootstrap at BOOT. `arrange_schematic` is the tool: it redraws, checks that every
pin's net is unchanged, reads the drawing back and renders it.

Measured on the project's own `vrm` cell, ADS 2026: readable, every check empty, the
netlist identical pin for pin; 303 wire segments, 7 nets named rather than wired. The
sheet reads as its topology now: input bank, two identical stages with their parts at
their pins and the inductor on the rail, output bank and connector, the controller with
its parts at its pins on both sides, the bias regulator with its own bank.

**What the picture says next.** The ICs. A generated symbol is a rectangle with its pins
alternating sides in number order, so a 15-pin power stage is sixteen units tall and five
wide, its periphery all hangs on one side, and the rail enters it somewhere in the middle
of its left edge. Every reference draws an IC proportioned like a part, with its pins
grouped by function -- power on one side, control on the other -- and that is what
decides which side a part hangs on and where the rail goes in and out. The pinout is in
the datasheet; the part record can carry it. That is the next item, and the renderer that
still draws every symbol as a box is the one after.

**1.9 IC symbols from declared pinouts. DONE; the renderer is the next lever.**
The generated symbol alternated pins by number. Now every IC's pinout is declared: each
pin's number, datasheet name and function group -- `vin`, `supply`, `in` on the left,
`sw`, `boot`, `out` on the right, `gnd`, `nc` along the bottom -- recorded in the parts
cache by MPN with the page and the verbatim pin-table row it comes from, checked the same
way the electrical values are (`partdata.record_pinout`, `fetch_part_data` "pinout").
`core/pinout.py` plans the symbol from the declaration in numbers only: VIN first on the
left and SW first on the right, level, so the rail runs straight through; a hand-drawn
pitch of one unit, two under a pin whose row carries parts on the sheet (the session
says which, from the arrangement); runs of one name (six VINs, ten PGNDs) named once
along the bottom; numbers outside, names inside. The worker draws exactly that plan, and
`symbol_faults` reads the pins back off the sheet and judges them against it. Every
datasheet pin is drawn, connected or not: a symbol that shows only the pins the
schematic uses hides the ones it does not.

Measured on the project's own `vrm` cell, ADS 2026, all five ICs from sourced pinouts
(MP2888A and TDA21472 41 pins each, TPS62125 9, TLV70233 5): symbol faults none, the
netlist identical pin for pin, the rail straight through both power stages into their
inductors, the bootstrap at BOOT, the bypass capacitors at VDRV and VCC on the left, the
controller's parts at its pins on both sides. The verdict is **not readable**, and that
is the finding: the TPS62125 in the schematic has VIN on pin 1 and SW on pin 2, which
in the datasheet are GND and VIN, so with the datasheet's symbol the rail bends through
the body. `pins_left_open` found the rest of what a full-pin symbol exists to show: each
power stage has five of its six VIN pins, nine of its ten SW pins and nine of its ten
PGND pins open; the controller's CS3-CS10 are open where the datasheet says to short
unused CS pins to AGND or CSSUM; the TLV70233's OUT (pin 5) is open because the
schematic put the 3.3 V rail on pin 3, which is EN. Those are netlist errors the
arrangement must not fix (it keeps the netlist identical by design); they go back to
stage 2.

**The schematic fixed against the datasheets (2026-12-28).** The errors the symbols
exposed were corrected through `build_schematic`, the agent's own tool, and recorded in
`iteration18/reports/schematic_changes.md`: every VIN, SW and PGND pin of both power
stages connected; the TPS62125 renumbered to its datasheet (GND 1, VIN 2, EN 3, FB 5,
VOS 6, SW 7, pad 9); the TLV70233's output moved from EN (3) to OUT (5) and EN tied to
IN; CS3-CS10 of the controller shorted to AGND as its datasheet directs. The only pins
still open are the ones the datasheets allow open. Three things in the engine gave way
under symbols with all their pins and were fixed with it: a net's fanout is counted in
parts, not pins (ten SW pins on one part made the switch node a rail and lost the
stage); one stage is derived per inductor, through one IC pin; and a net's own earlier
hops are no longer "conflicts" for its later ones -- which had been labelling every net
of three pins or more since the router was written. Measured after: readable, every
check empty, 25 nets wired and none unroutable (16 and 9 before), the rail a straight
wire from each stage's SW pins to its inductor, the VIN and PGND pins bussed. `verify`
has not been re-run against the new fingerprint; the review record waits on it.

**1.10 The picture draws what ADS keeps. DONE.**
The renderer drew every part as a box and every wire as the diagonal of its bounding box,
because that was all `read_sheet` could get. It can get everything: an ADS `Line` has no
`points` but its `get_outline()` has the vertices; every symbol view is readable,
`ads_rflib`'s included, as lines, arcs (radius in database units, 25600 to the unit),
ellipses and texts; an instance has its origin, orientation, annotation box and
parameters; a wire knows its net and its label. `read_sheet` now returns all of it and
`sheetview.render` draws it placed as ADS placed it -- capacitor plates, inductor bumps,
resistor zigzags, ground symbols, the generated symbols with their pin names and numbers
and titles, each part's name and value where ADS annotates it, the net names where ADS
put them, and wires with their corners. `render_schematic` draws the picture of the
schematic as it is, without redrawing it, plus one close-up per section at a scale the
pin names read at. The stacked-text check compares the net names and the part names as
well as the section titles now that they are read back (`texts_on_top_of_each_other`):
on the vrm sheet none of 201 texts is on another; on the simulation sheet 22 are -- a
switch's annotation block over its neighbours' names, net names on part names -- which
is the first time that check has had anything to find. It is reported and not yet
gating, because the placement does not know the annotation boxes it would have to make
room for; that is the next item, and then the gate closes.

**What the picture says next.** Net names sit on the ends of their stubs as ADS places
them, which on a dense IC puts them against the pin numbers; a hand-drawn sheet offsets
them. The placement has to learn the annotation boxes (the probe can measure them as it
measures the pins) and the stubs have to leave room for a name. And the picture is
matplotlib's fonts and weights, not ADS's: it is the geometry, not the look.

**1.11 The simulation template: fill a sheet a person drew, run it as given. DONE.**
The flow's own simulation sheet had a fault a reader found at once and no check could:
its ramp-reset switches expect 0-5 V and its comparators give 0-1 V, so phase 1 fires
once and the output falls. The colleague's template (`vrm_template_wrk`: a generic
constant-on-time controller, one power-stage cell per phase, the input network, both
output banks, the load path, a pulsed load and an injection source, with three VAR
blocks) replaces it, under its author's rule: change values only in the three VAR
blocks. `core/template.py` fills the blocks from the iteration's inputs and says where
each value came from (23 of 48 from the inputs with sources, the rest the template's
own, marked so); `run_template` runs the load-step test first, then the loop gain by the
template's own injection (one frequency per run, bisected to 0 dB), and takes every
number from the template's dataset. Measured, iteration 19, 37 s per run: the load step
2 -> 38 -> 2 A at 2 A/us dips to 0.980 V and rises to 1.022 V about 1.000 V, within the
0.965-1.035 V window and the 35 mV deviation limit, 4.0 mVpp ripple before the step,
level 1.0002 V. The loop gain by injection at 20 A, five runs bisecting from the
template's 60 kHz: crossover 69.0 kHz, phase margin 79.4 deg -- the 79-80 deg the
template's author measured, against the 55.7 deg the flow's own averaged model gave
for R14. That 55.7 was the old 2 mOhm polymer ESR living on in the model's constants
while the inputs said 9 mOhm; the template reads the inputs.

The report is built from the template (`suites/buck_template.py`): the standard slot
list, every number from ten runs of the sheet -- the load step at each input corner, a
half-load run, five injection runs -- each run kept with the values it was made with and
the sheet's structure fingerprint and reused while both hold. Measured, iteration 19,
eight minutes the first time and half a minute after (the runs are reused): regulated
0.9999-1.0042 V over the corners at both loads; ripple 4.5 mVpp; load step 21.5 mV
deviation, 41 mVpp; phase margin 79.5 deg at 69 kHz; balance 1.3 %; interleaving exact;
switch node 15.6 V and VIN pin 16.4 V against 25 V; inductor 25.7 A peak against 60 A
Isat, 19.5 A RMS against 24.9 A; efficiency 92.9 % at 38 A and 94.0 % at 20 A as upper
bounds (the template has no gate, driver or bias loss); junction 55 C as a bound, with
the POSCAP and the input electrolytic quoted from their datasheets (9 mOhm, 3.9 A; 0.16
Ohm at 100 kHz, 0.6 A). Every check stays INCOMPLETE on the flow's own rule -- fourteen
of the template's values are its own and unsourced (the layout parasitics, the switch
capacitance and dead time, the model's sense and ramp constants, the capacitors' ESLs and
derating), and the efficiency and thermal figures omit losses -- and says so.
Five checks cannot be answered on the sheet as given and say why: start-up (its Tran is
460 us, the soft start 2 ms; held), line transient (V_IN is a DC source), short circuit
(a current-source load), input capacitor RMS current and input impedance (not saved, not
probed). Two things the sheet told about itself: its generic constant-on-time law runs
at 458-474 kHz for a 400 kHz setting, the conduction drops lengthening the duty while
the on-time stays fixed, so the closed-form comparison (S-06) is made at the measured
frequency and agrees within 3 % where at the nominal one it missed by 12 %; and its
transient's samples crowd the switching edges, so every level is a time average, not a
sample average -- a sample average read the light-load efficiency as 228 %.

**Ceiling, stated plainly.** Symbol shapes belong to the ADS library and routing to its
router. The achievable outcome is a competently arranged ADS schematic, not something that
looks hand-drawn.

---

Reviewed before the filled sheet went to its author (29 December, iteration 21). Four
readings were wrong and are fixed: the load voltage was read against the simulator's
ground, not across the load -- the template's return path lifts LGND by 3.8 mV at 38 A,
which neither the load nor the controller's remote sense sees, so the 38 A level read
1.0042 V where the load has 1.0004 V (`load_voltage`: VLOAD - LGND); the step's windows
ignored its 18 us ramp -- ADS's pulse Width is the time at the high level, so the fall
starts at 258 us, not 240 (`step_times`); the efficiency charged the template's assumed
20 mOhm source resistance to the converter (P_in is now at the board, after it); and
the flow's own modelling choice for Tau_ramp had displaced the author's assumption of
the same thing and then counted as sourced (a source text that declares itself a
MODELLING CHOICE is not a source: the template's own value stays). Three 10 uF input
capacitors carried the 22 uF part number; they are GRM31CR71E106KA12 now, with the
model's ESR and ESL. Bare numbers are written as the author writes them (2e6).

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
