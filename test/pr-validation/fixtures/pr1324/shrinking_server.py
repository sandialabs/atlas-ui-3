"""Stdio MCP server that stops offering `legacy_export` once the file named by RETIRED_MARKER exists."""
import os

from fastmcp import FastMCP

mcp = FastMCP("docs")


@mcp.tool
def search(query: str) -> str:
    """Search the documents."""
    return "ok"


def legacy_export(query: str) -> str:
    """Export the documents in the old format."""
    return "ok"


if not os.path.exists(os.environ["RETIRED_MARKER"]):
    mcp.tool(legacy_export)

mcp.run()
