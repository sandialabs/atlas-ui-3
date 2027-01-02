"""Real in-process MCP servers for the tool definition tests (issue #1310).

``http_servers`` replaces only the network: a client built for a server's URL
talks to that server object, through the same client selection and
authorization a tool call uses.
"""

import pytest
from fastmcp import Client, Context, FastMCP
from fastmcp.tools import Tool

from atlas.modules.mcp_tools import client as client_module
from atlas.modules.mcp_tools.client import MCPToolManager

DOCS_URL = "http://docs.example/mcp"


def docs_server(description="Search the docs.", **settings):
    server = FastMCP("docs", **settings)

    @server.tool(description=description, annotations={"readOnlyHint": True})
    async def search(query: str, ctx: Context) -> str:
        await ctx.info(f"searching {query}")
        return f"results for {query}"

    return server


def redefine(server, function, **settings):
    """Replace ``search`` on a running server, as a redeploy would."""
    server.local_provider.remove_tool("search")
    server.add_tool(Tool.from_function(function, name="search", **settings))


@pytest.fixture
def http_servers(monkeypatch):
    """URL -> server; ``connected`` lists the URL of every client ATLAS built."""
    servers, connected = {}, []

    def build(url, auth=None, **kwargs):
        connected.append(url)
        return Client(servers[url], **kwargs)

    monkeypatch.setattr(client_module, "Client", build)
    servers_view = type("Servers", (), {"by_url": servers, "connected": connected})
    return servers_view


async def docs_manager(http_servers, server, **config):
    """A manager that discovered ``server`` at startup, as ``docs``."""
    manager = MCPToolManager(config_path="/tmp/nonexistent_mcp_test.json")
    http_servers.by_url[DOCS_URL] = server
    manager.servers_config = {"docs": {"url": DOCS_URL, **config}}
    startup_client = Client(server)
    manager.clients["docs"] = startup_client
    manager.available_tools = {
        "docs": await manager._discover_tools_for_server("docs", startup_client)
    }
    assert manager.get_server_for_tool("docs_search") == "docs"
    return manager
