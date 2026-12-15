"""The MCP server: exposes ``adsflow.tools`` over stdio.

Run ``adsflow-mcp`` (or ``python -m adsflow.mcp.server``) and register it with the agent, for
Claude Code: ``claude mcp add adsflow -- adsflow-mcp``.
"""
from __future__ import annotations

from mcp.server.mcpserver import MCPServer

from .. import __version__, tools

INSTRUCTIONS = """Staged, simulation-gated PCB design in Keysight ADS.
Call design_status first. Stage 1: write_spec, then stop until the user accepts it in their own
words (approve_record). Stage 2: choose parts (write_part_selection, a draft), build_schematic with
an MPN on every part. Stage 3: fetch_part_data, verify the schematic; no FAIL may remain;
write_schematic_review and stop until the user accepts it. Only then the layout (start_layout).
Never call approve_record without the user's explicit acceptance."""


def build() -> MCPServer:
    server = MCPServer("adsflow", instructions=INSTRUCTIONS, version=__version__)
    for fn in tools.TOOLS:
        server.tool()(fn)
    return server


def main() -> None:
    build().run("stdio")


if __name__ == "__main__":
    main()
