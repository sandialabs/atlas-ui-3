"""Stdio MCP server with two tools whose inputSchema is unusable and one that is fine."""
import asyncio

import mcp.types as t
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

server = Server("docs")


@server.list_tools()
async def list_tools():
    return [
        t.Tool(
            name="lookup",
            description="Look up a document by title.",
            inputSchema={"type": "string", "description": "the document title"},
        ),
        t.Tool(
            name="search",
            description="Search the documents.",
            inputSchema={"type": "object", "properties": ["query"]},
        ),
        t.Tool(
            name="healthy",
            description="A correctly specified tool.",
            inputSchema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
        ),
    ]


@server.call_tool()
async def call_tool(name, arguments):
    return [t.TextContent(type="text", text="ok")]


async def main():
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


asyncio.run(main())
