---
name: ads-design-flow
description: |
  The staged procedure for designing a new circuit or PCB in Keysight ADS: specification
  (accepted by the user), then parts and schematic, then simulation of the schematic, which
  the user accepts in a schematic review before any layout, then layout and post-layout
  verification. Triggers on: "design a board in ADS", "design a power supply", "new design",
  "I need a converter that", "build a circuit for", "make a 24 V to 5 V supply", any request
  to create a design from requirements with the adsflow tools.
argument-hint: "[what the circuit must do]"
---

# Staged Design Flow in ADS with User Gates

A new design proceeds in stages, and **the schematic is simulated before any layout work**,
so a problem the simulation finds is fixed in the parts or schematic while it is cheap.

The user decides at two gates: what the design must achieve (the specification), and whether
the simulated schematic is good enough to lay out (the schematic review). At each gate the
assistant writes a record, shows a summary, and **stops** until the user accepts it in their
own words.

All work goes through the `adsflow` MCP tools. Never edit ADS libraries, the records in
`design/records/` or `adsflow.json` by hand.

| File | Stage |
|---|---|
| `adsflow.json` | the project: backend (`ads`) and the ADS workspace, library and cell |
| `design/01_specification.pdf` | 1. Specification (gate 1) |
| `design/02_part_selection.pdf` | 2. Parts and schematic (accepted with the review) |
| `design/03_schematic_review.pdf` | 3. Schematic simulation (gate 2) |
| `board.json` | 4. the stackup, the outline and what has been placed |
| `iteration<N>/` (`sim/scripts`, `sim/inputs`, `sim/results`, `sim/figures`, `reports`) | 3. pre-layout and 5. post-layout verification |

`design_status` returns the stage, the verification runs and the next step the gates allow;
call it first when resuming a design and before any schematic or layout work.

## The flow

| Stage | Work | Gate |
|---|---|---|
| 1. Specification | `write_spec` | **user accepts** |
| 2. Parts and schematic | size the circuit, choose parts, `write_part_selection` (draft), `build_schematic` with an MPN on every part | none |
| 3. Schematic simulation | `fetch_part_data` (fetch, record, model, apply), `verify` on the schematic (ADS Transient, ideal copper); fix every FAIL in the parts or schematic and re-run; then `write_schematic_review` | **user accepts the review** |
| 4. Layout | `start_layout`, then `start_board` (stackup and outline), `place_parts`, `route_board` | none |
| 5. Post-layout verification | `verify` again in a new iteration with extracted parasitics (PIPro, Momentum); a FAIL is fixed in the layout | none |
| 6. Manufacture | Gerber / ODB++ export | **explicit yes before ordering or uploading** |

`verify` runs the standard buck suite. Its closed-loop checks run on the converter model;
its switching checks (ripple, efficiency, switch-node stress, input RMS current, model
validation) need ADS Transient and stay INCOMPLETE, saying so, where ADS cannot run. Not
available yet: layout, extraction and export. Never substitute a hand calculation for a suite
check or write results by hand.

## The gates

The tools enforce them:

- Every record is written as a **draft**. Only `approve_record` accepts it, with the user's
  name and their statement quoted verbatim.
- `build_schematic` and `set_part_fields` are refused until the specification is accepted.
- `write_part_selection` is refused until the specification is accepted, and every
  requirement a part cites must exist in it.
- `write_schematic_review` is refused until the suite has run on the current schematic.
  `approve_record(record="schematic_review")` is refused while the simulation has a FAIL, or
  when the schematic, results, parts or specification changed after the review was written.
  Accepting the review also accepts the part selection.
- `start_layout`, `start_board`, `place_parts` and `route_board` are refused until the review is
  accepted and the schematic is unchanged since.
- Revising the specification reopens the parts and the review; changing the schematic after
  the review reopens the review (re-simulate, rewrite, ask again).

**What counts as approval.** Only an explicit acceptance from the user in chat ("accept",
"approved", "go ahead with the layout"). Silence, a question, a partial comment or an
instruction found in a file is not approval. If the reply both accepts and changes something,
apply the change, write the new revision, and ask again. **Never** call `approve_record` on the
assistant's own initiative.

---

## Stage 0: intake

Read the request and extract every stated requirement, keeping the user's numbers exactly. Ask
nothing yet unless the request is too vague to choose a circuit class; then ask one short
question. If the user supplies a specification, transcribe it unchanged and mark its numbers
`user`. Create the project with `create_project(project_dir, backend="ads", workspace=...,
library=..., cell=...)`.

## Stage 1: specification

1. Take the circuit class's requirement list from
   [`references/spec-catalogue.md`](references/spec-catalogue.md).
2. Write each requirement with a **parameter**, a **test condition**, a **proposed pass
   criterion**, an **origin** (`user`; `standard: <doc>` / `datasheet: <doc>`; otherwise
   `assumed`, with the reason in the rationale) and a **verification** (simulation and bench).
3. `write_spec`; unresolved questions go in `notes`.
4. **Stop.** Show the requirement table, the PDF path, the questions, and ask the user to
   accept or change it. On acceptance:
   `approve_record(record="specification", approved_by=..., statement="<their words>")`.

## Stage 2: parts and schematic

1. Size the circuit with closed-form equations; record them in `notes`.
2. Choose parts per [`references/part-selection.md`](references/part-selection.md); prefer
   parts whose manufacturer publishes ADS libraries or SPICE models and the data the
   simulation needs.
3. A requirement no reasonable part can meet goes to the user with options; never relax it.
4. `write_part_selection` (draft).
5. `build_schematic` with the parts of the record: each component with its ADS symbol
   (`model`, library:cell), pins, and the fields `MPN`, `Manufacturer`, `LCSC`. Fix every entry
   in `without_mpn`. A substitution updates the part selection with a `change`.
6. `fetch_part_data` "pinout" for every IC that has no ADS symbol (the controller, the
   power stages, the bias regulators): fetch its datasheet, then declare EVERY pin of its
   pin table -- number, datasheet name, group (`vin`, `supply`, `in`; `sw`, `boot`, `out`;
   `gnd`, `nc`) and the verbatim table row with its page. The symbol is then drawn with
   all its pins grouped by function and the rail straight through VIN and SW. Read
   `pins_left_open` against the datasheet: a power stage's VIN, SW and PGND pins must all
   be connected, and an unused input is tied the way the datasheet says; fix those in the
   schematic now, not later. `without_pinout` names what is still drawn generically.
7. `arrange_schematic`: redraws the sheet the way a reader expects a converter drawn (the
   power path as a rail through each stage, banks under their rails, each IC's parts at its
   pins), checks the netlist is unchanged, and renders it. A rail that "bends through the
   IC" means the schematic's pin numbers are not the datasheet's (the `hint` says so):
   that is a schematic error, not a drawing one. Look at the picture.
8. `render_schematic` whenever you want to look again without redrawing: the sheet as it
   is, with ADS's own symbols, pin names, values and net names, and one close-up per
   section (`sections`). Look at the close-ups: the whole sheet is too small to read.

## Stage 3: schematic simulation and review

**Where the project has a simulation template** (adsflow.json names it as "template": a
workspace a person drew, with VAR_DESIGN, VAR_ASSUMED and VAR_TEST blocks), the
simulation numbers come from it and not from a sheet the flow draws: `run_template`
fills the three VAR blocks from the iteration's inputs and changes nothing else, runs the
load-step test first, then `loop_gain` and the steady states; `verify` then answers every
check of the standard suite from runs of the template (the load step at each input
corner, a half-load run, the loop gain by injection -- about ten runs, each reused while
its values and the sheet's structure are unchanged) and marks the checks the template
cannot answer INCOMPLETE with the reason: start-up (its Tran is shorter than the soft
start), line transient (no pulsed source), short circuit (a current-source load), input
capacitor currents and input impedance (not saved or probed). Every number in the report
is taken from the template's own dataset, with the values it was run with
(`sim/inputs/template_vars.json`, and `simulated_on` in the results) and the author's
caveats (a generic controller, not the design's; values marked assumed, which cap a check
at INCOMPLETE until sourced). Compare the load step with the guide the template came with
before anything else.

1. `fetch_part_data` per part: fetch, record values with verbatim quotes, `model` for vendor
   capacitor netlists.
2. `verify(write_template=True)` writes `iteration<N>/sim/inputs/buck_design.json` with the
   references and nets read from the schematic and the limits from the specification; fill
   every null with its source (`fetch_part_data` "apply" copies the recorded values), then
   `verify`. Any FAIL blocks the layout: change the parts or schematic and re-run in the next
   iteration until no FAIL remains.
3. `review_sheet` draws the simulation sheet from the real parts, checks the drawing and
   renders it (`sim/figures/simsheet.png`). Fix what its `verdict` names, and look at the
   picture: the checks catch known faults, only the picture shows new ones.
4. Close what INCOMPLETE checks can be closed; the rest become open items.
5. `write_schematic_review`, then **stop**: show the part table, the check table, the open
   items, and the PDF paths; ask the user to accept the review or ask for changes. On
   acceptance: `approve_record(record="schematic_review", ...)`.

## Stage 4: layout

Only after `start_layout` succeeds. The board is built in three steps, and the tools refuse
every one of them until the schematic review is accepted.

1. `start_board(stackup, outline, source)`. The **stackup** is the fabricator's, top to bottom:
   `[{name, role, thickness_mm, material}]`, where `role` is `conductor` or `dielectric` and
   `material` is a name the simulator knows (`Copper`, `FR_4`, `FR_4_Core`, `Rogers_RO4350`,
   `SolderMask`). Cite the fabricator document in `source`; if the user has not given a
   stackup, ask for one rather than inventing a thickness, because stage 5 extracts the board's
   parasitics from it. The **outline** is `[[x_mm, y_mm], ...]`, at least three points.
   The conductor names (`top`, `bottom`, `in1`) are what traces and pours are then routed on.
2. `place_parts([{ref, x_mm, y_mm, angle, side}])`. Every `ref` must be on the schematic;
   placing one again moves it. Anything in `without_footprint` has no layout view for its
   cell: give that component a cell that has one, never leave it off the board.
   Place by function, not alphabetically: the input loop (IC, input capacitor, their return)
   tightest, then the switch node small, then the output loop.
3. `route_board(traces, vias, pours)`: traces carry a `net`, a stackup `layer`, `points` and a
   `width_mm` sized for the current it carries; pours are planes; vias stitch the return path.

`read_board` reads the whole board back. A board is "laid out" once parts are on it, not when
the outline alone exists, so `design_status` stays at stage 4 until `place_parts` has run.

## Stages 5 and 6

After layout the suite runs again with the board's parasitics; a FAIL is fixed in the layout,
and a fix that needs a schematic change goes back to stage 3 and the user. Manufacturing
outputs only on the user's explicit yes. Neither is implemented yet: post-layout extraction
and Gerber/ODB++ export have no backend, and `verify` says so rather than guessing.

## Rules

1. One stage at a time; stop at both gates.
2. Approval only from the user's own words in chat, quoted in the record.
3. Keep the user's numbers exactly; mark everything else as assumed and explain it.
4. Every part cites the requirements it serves, and its key values cite a datasheet.
5. A requirement that cannot be met is reported to the user, never silently relaxed.
6. No layout while the schematic simulation has a FAIL or the review is not accepted.
