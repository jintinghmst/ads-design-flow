"""ads-design-flow: a staged, simulation-gated PCB design flow in Keysight ADS.

- ``adsflow.core``: ADS-independent stage gates, part data, checks and reports;
- ``adsflow.backend``: the contract to the EDA tool, a fake backend for tests, and ADS;
- ``adsflow.mcp``: the MCP server an AI agent drives the flow through.
"""
__version__ = "0.1.0"
