"""The agent-facing tools hold the gates, and the MCP server serves them."""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from adsflow import tools

REQ = {"id": "R-01", "category": "Output ripple", "parameter": "Vout ripple", "condition": "Vin 24 V, Iout 1 A",
       "criterion": "<= 50 mVpp", "origin": "user"}
L1 = {"ref": "L1", "value": "22uH", "model": "murata:LQH", "fields": {"MPN": "SRN6045TA-220M"},
      "pins": [{"number": "1"}, {"number": "2"}]}
C1 = {"ref": "C1", "value": "22uF", "pins": [{"number": "1"}, {"number": "2"}]}


def test_tools_refuse_work_before_its_gate(tmp_path):
    p = str(tmp_path / "buck")
    out = tools.create_project(p, backend="fake")
    assert out["config"] == {"backend": "fake"} and "write the specification" in out["next"]
    with pytest.raises(ValueError, match="already a project"):
        tools.create_project(p, backend="fake")
    with pytest.raises(PermissionError, match="parts and the schematic is not allowed yet"):
        tools.build_schematic(p, [L1], [])
    tools.write_spec(p, "Buck", [REQ], documents=[])
    with pytest.raises(PermissionError):                      # a draft specification is not accepted
        tools.build_schematic(p, [L1], [])
    tools.approve_record(p, "specification", "user", "I accept", documents=[])

    out = tools.build_schematic(p, [L1, C1], [["L1", "1", "SW"], ["L1", "2", "VOUT"], ["C1", "1", "VOUT"],
                                              ["C1", "2", "GND"]])
    assert out["without_mpn"] == ["C1"] and out["nets"] == 3
    tools.set_part_fields(p, "C1", {"MPN": "GRM32ER71E226KE15"})
    sch = tools.read_schematic(p)
    assert sch["components"]["C1"]["fields"]["MPN"] == "GRM32ER71E226KE15"
    assert sch["nets"]["VOUT"] == [["L1", "2"], ["C1", "1"]]
    with pytest.raises(PermissionError, match="layout is not allowed yet"):
        tools.start_layout(p)
    out = tools.verify(p, write_template=True)
    assert Path(out["inputs"]).name == "buck_design.json"
    assert tools.fetch_part_data("apply", project_dir=p)["inputs"] == out["inputs"]
    with pytest.raises(ValueError, match="action must be"):
        tools.fetch_part_data("teleport")


def test_server_lists_every_tool_over_stdio(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    src = str(Path(__file__).resolve().parents[1] / "src")
    params = StdioServerParameters(command=sys.executable, args=["-m", "adsflow.mcp.server"],
                                   env=dict(os.environ, PYTHONPATH=src))

    async def run():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            listed = await s.list_tools()
            res = await s.call_tool("create_project", {"project_dir": str(tmp_path / "x"), "backend": "fake"})
            return {t.name for t in listed.tools}, res

    names, res = asyncio.run(run())
    assert names == {f.__name__ for f in tools.TOOLS}
    assert not res.is_error and "write the specification" in json.dumps(res.structured_content or res.content[0].text)


def test_render_schematic_refuses_where_nothing_drew(tmp_path):
    from adsflow.core.circuit import SimulationUnavailable
    p = str(tmp_path / "buck")
    tools.create_project(p, backend="fake")
    with pytest.raises(SimulationUnavailable, match="needs a backend that drew one"):
        tools.render_schematic(p)


def test_run_template_refuses_without_ads_or_a_template(tmp_path):
    from adsflow.core.circuit import SimulationUnavailable
    p = str(tmp_path / "buck")
    tools.create_project(p, backend="fake")
    tools.write_spec(p, "Buck", [REQ], documents=[])
    tools.approve_record(p, "specification", "user", "I accept", documents=[])
    with pytest.raises(SimulationUnavailable, match="template"):
        tools.run_template(p)


def test_review_sheet_refuses_where_nothing_can_draw(tmp_path):
    """The fake backend cannot draw a sheet, and the tool must say so rather than judge a
    drawing that does not exist. It is reached the same way verify is -- the suite's own
    context from the iteration's inputs -- so the sheet it would draw is the design's."""
    from adsflow.core.circuit import SimulationUnavailable
    p = str(tmp_path)
    tools.create_project(p, backend="fake")
    tools.write_spec(p, "Buck", [REQ], documents=[])
    tools.approve_record(p, "specification", "user", "I accept", documents=[])
    tools.build_schematic(p, [L1, C1], [["L1", "1", "SW"], ["L1", "2", "VOUT"], ["C1", "1", "VOUT"],
                                        ["C1", "2", "GND"]])
    with pytest.raises(SimulationUnavailable):
        tools.review_sheet(p)
