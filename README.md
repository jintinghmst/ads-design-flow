# ads-design-flow

A staged, simulation-gated PCB design flow in **Keysight ADS** (verified on ADS 2026), driven by
an AI agent over MCP. An engineer stays in control at two gates:

| Stage | Work | Gate |
|---|---|---|
| 1. Specification | requirements with test condition and pass criterion | **user accepts** |
| 2. Parts and schematic | parts chosen for the specification (draft record), schematic drawn in ADS | none |
| 3. Schematic simulation | the standard suite on the schematic (ADS Transient/AC); no FAIL may remain; schematic review | **user accepts the review** |
| 4. Layout | ADS layout: substrate from the fabricator stackup, outline, footprints, copper | none |
| 5. Post-layout verification | the suite again with extracted parasitics (PIPro, Momentum); a FAIL is fixed in the layout | none |
| 6. Manufacture | Gerber / ODB++ export | **explicit yes** |

A check is PASS or FAIL only when every input it uses is sourced (datasheet, vendor model,
accepted specification, extraction); otherwise it is INCOMPLETE and says what would decide it.

## Layout

```
src/adsflow/core/      ADS-independent: stage gates, part data, checks, reports (from Konnect)
src/adsflow/backend/   the backend contract, a fake backend for tests, and the ADS backend
src/adsflow/mcp/       the MCP server
skills/                Claude Code skills for the flow
docs/                  design notes; ads-verification.md lists the ADS API calls still to be confirmed
```

## Status

- Phase 0 (core, backend contract, fake backend, gate tests): done.
- Phase 1 (MCP server on the fake backend, the `ads-design-flow` skill, plugin manifest): done.
- Phase 2 (done, **verified on ADS 2026**): the standard buck suite runs on the backend; its
  switching testbench is a simulator-neutral circuit (`core/circuit.py`). The ADS backend
  (`backend/ads/`) builds and reads schematics and runs the testbench in ADS Transient through a
  worker under ADS's own Python. Stages 1-3 have now run against a real installation (ADS 2026,
  `keysight.ads.de` build 630): `adsflow-doctor` passes, the schematic round trip and the buck
  testbench run headless, and a 24 V to 5 V buck simulates to 4.487 V with 40 mV of ripple.
  `docs/ads-verification.md` records what is confirmed, the six things the first run corrected,
  and what is still open.
- Phase 3 (stage 4, the layout, **verified on ADS 2026**): `start_board` builds the substrate
  from the fabricator stackup (Keysight's own material catalogue: `FR_4`, `Rogers_RO4350`,
  `Copper`, ...) and draws the outline, `place_parts` places each component's layout view,
  `route_board` adds traces, vias and pours, and `read_board` reads the board back.
- Phase 4 (stages 5 and 6): not implemented. Post-layout extraction needs PIPro and Momentum
  automation (`MomEngine.exe` runs headless; the PIPro route is unknown), and Gerber / ODB++
  export has no Python API at all -- `keysight.ads.pcb` only imports. See
  `docs/ads-verification.md`.

## Use with Claude Code

```
pip install -e .[mcp]
claude mcp add adsflow -- adsflow-mcp
```

or install the repository as a plugin (`.claude-plugin/plugin.json`), which adds the server and
the `skills/`. The tools: `create_project`, `write_spec`, `write_part_selection`,
`build_schematic`, `set_part_fields`, `read_schematic`, `fetch_part_data`,
`arrange_schematic`, `render_schematic`, `run_template`, `verify`, `review_sheet`, `write_schematic_review`, `approve_record`, `design_status`, `start_layout`,
`start_board`, `place_parts`, `route_board`, `read_board`.

## Development

```
pip install -e .[test,mcp]
pytest            # tests marked @ads run only where HPEESOF_DIR points at an ADS installation
```

Vendor libraries (Murata, TDK) and datasheets are cached per user (`%APPDATA%/adsflow`), never in
this repository: their licences forbid redistribution.

## Licence

AGPL-3.0-only. Parts of `src/adsflow/core` derive from Konnect (AGPL-3.0); see `NOTICE`.
