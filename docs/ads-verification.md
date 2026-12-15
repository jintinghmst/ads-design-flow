# ADS API calls to confirm on an ADS 2027 machine

The ADS backend is written from Keysight's published documentation. Until each item below is
run against a real ADS 2027 installation, treat it as unverified.

| Item | Source | Status |
|---|---|---|
| Standalone Python: `HPEESOF_DIR`, bundled `tools/python`, `import keysight.ads.de` | API docs, "execution" (ADS 2025U2 build 620) | unverified on 2027 |
| `de.db.Transaction` / `commit` around edits | API docs, example "ex_lpf" | unverified |
| `design.add_instance((lib, cell, "symbol"), (x, y), angle=...)`, `add_wire`, `add_wire_label` | API docs, example "ex_lpf" | unverified |
| `CircuitSimulator().run_netlist(netlist, output_dir)` | API docs, "ex_create_sim_and_plot" | unverified |
| `keysight.ads.dataset` reading the `.ds` result | same | unverified |
| `keysight.edatoolbox` | mentioned only | unknown API |
| `hpeesofsim` command line | forum reports only | unverified |
| Licence features for Transient, AC, DC, HB | Transient W3023E (replaces W2310EP) | others unknown |
| PIPro DC / AC automation from Python | not found in the docs | unknown |
| Momentum loop-inductance extraction from Python | not found in the docs | unknown |
| Gerber / ODB++ export from Python | ODB++/IPC-2581 import documented | export unverified |
| Keysight `ads-mcp` (8 tools, stdio) | third-party article on ADS 2027 | unverified |

Licensing: importing `keysight.ads.de` holds the schematic and layout licences for the whole
Python session; ADS 2027 needs FlexNet 11.19.8.5, codeword 2026.02, and a licence bound to a
physical network adapter.
