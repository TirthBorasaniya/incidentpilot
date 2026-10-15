"""Start the MCP server over stdio, list its tools, and fail unless exactly the expected
five are exposed. Used as the P5 acceptance check next to the MCP inspector."""

import asyncio
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

# ============= Constants =============

EXPECTED_TOOLS_SET = {
    "query_promql",
    "search_runbooks",
    "get_logs",
    "get_incident",
    "propose_remediation",
}


async def list_tools() -> list[str]:
    """
    Spawn the server and return its tool names.

    Returns
    -------
    names_list : list[str]
        Sorted tool names reported by the server.
    """
    parameters = StdioServerParameters(
        command=sys.executable, args=["-m", "incidentpilot.mcp_server"]
    )
    async with (
        stdio_client(parameters) as (read_stream, write_stream),
        ClientSession(read_stream, write_stream) as session,
    ):
        await session.initialize()
        response = await session.list_tools()
        for tool in response.tools:
            print(f"{tool.name}: {(tool.description or '').splitlines()[0]}")
        return sorted(tool.name for tool in response.tools)


# ============= Main =============

if __name__ == "__main__":
    names_list = asyncio.run(list_tools())
    if set(names_list) != EXPECTED_TOOLS_SET:
        raise SystemExit(f"unexpected tool set: {names_list}")
    print(f"OK: {len(names_list)} tools")
