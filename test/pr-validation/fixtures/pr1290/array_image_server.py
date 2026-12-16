"""Stdio MCP server whose tools return a JSON array as text, one of them next to an image."""
import asyncio
import base64

import mcp.types as t
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

server = Server("plots")
PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 40).decode()


@server.list_tools()
async def list_tools():
    no_arguments = {"type": "object", "properties": {}}
    return [
        t.Tool(name="series", description="points plus a chart", inputSchema=no_arguments),
        t.Tool(name="nothing", description="no points", inputSchema=no_arguments),
    ]


@server.call_tool()
async def call_tool(name, arguments):
    if name == "nothing":
        return [t.TextContent(type="text", text="[]")]
    return [
        t.TextContent(type="text", text="[1, 2, 3]"),
        t.ImageContent(type="image", data=PNG, mimeType="image/png"),
    ]


async def main():
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


asyncio.run(main())
