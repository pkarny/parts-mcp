"""Start the real server over stdio, list tools, call bom_read."""
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

FIXTURE = Path(__file__).parent / "fixtures"


async def _run(tmp_env):
    params = StdioServerParameters(command=sys.executable, args=["-m", "parts_mcp.server"], env=tmp_env)
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            res = await session.call_tool("bom_read", {"files": [{"path": str(FIXTURE / "mini.net"), "boards": 2}]})
            status = await session.call_tool("parts_status", {})
            return tools, res, status


def test_stdio_roundtrip(tmp_path):
    FIXTURE.mkdir(exist_ok=True)
    from tests.test_quote_bom import NETLIST
    (FIXTURE / "mini.net").write_text(NETLIST)
    env = {**os.environ, "PARTS_ALLOWED_ROOTS": str(FIXTURE), "PARTS_MCP_ENV": str(tmp_path / "none.env"),
           "HOME": str(tmp_path)}
    tools, res, status = asyncio.run(_run(env))
    assert {"bom_read", "tme_lookup_mpns", "tme_quote", "tme_export_quickbuy", "inv_check_bom", "inv_receive"} <= tools
    payload = json.loads(res.content[0].text)
    assert payload["summary"]["parts_needed"] == 8
    st = json.loads(status.content[0].text)
    assert st["tme"]["configured"] is False and st["inventree"]["configured"] is False
