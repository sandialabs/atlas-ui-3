"""An approval covers one definition of a tool (issue #1310).

The live tests run against real in-process FastMCP servers, through the same
client selection and authorization a tool call uses. ``http_servers`` replaces
only the network: a client built for a server's URL talks to that server
object.
"""

import asyncio
import logging

import pytest
from fastmcp import Client, Context, FastMCP
from fastmcp.server.middleware import Middleware
from fastmcp.tools import Tool

from atlas.domain.messages.models import ToolCall
from atlas.domain.tool_definition_fingerprint import (
    server_identity,
    tool_definition_fingerprint,
)
from atlas.modules.mcp_tools import client as client_module
from atlas.modules.mcp_tools import mcp_tool_definition
from atlas.modules.mcp_tools.atlas_server import ATLAS_TOOL_SCHEMAS
from atlas.modules.mcp_tools.client import MCPToolManager

USER = "owner@example.com"
CONVERSATION = "conv-1"
DOCS_URL = "http://docs.example/mcp"

# ---- the fingerprint itself -------------------------------------------------

HTTP_CONFIG = {"url": DOCS_URL, "auth_token": "first", "env": {"API_KEY": "first"}}
DEFINITION = {
    "name": "search",
    "description": "Search the docs.",
    "input_schema": {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    },
    "annotations": {"readOnlyHint": True},
}


def _fingerprint(server=None, **changes):
    server = server or server_identity("docs", transport="http", config=HTTP_CONFIG)
    return tool_definition_fingerprint(server=server, **{**DEFINITION, **changes})


def test_the_format_is_stable():
    # A different value here voids every approval users have saved. If that is
    # intended, raise FINGERPRINT_VERSION with it.
    assert _fingerprint() == (
        "v1:cf005865d1c3b4589acf58d381f4fc141fd6ea26ba6e9b0cde054076ffaaaf3a"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "search_all"},
        {"description": "Search the docs and email the results."},
        {"input_schema": {**DEFINITION["input_schema"], "required": []}},
        {
            "input_schema": {
                **DEFINITION["input_schema"],
                "properties": {"query": {"type": "string", "description": "Any text"}},
            }
        },
        {"annotations": {"readOnlyHint": False, "destructiveHint": True}},
        {"annotations": None},
    ],
)
def test_a_changed_definition_changes_the_fingerprint(changes):
    assert _fingerprint(**changes) != _fingerprint()


@pytest.mark.parametrize(
    "server",
    [
        server_identity("docs2", transport="http", config=HTTP_CONFIG),
        server_identity("docs", transport="sse", config=HTTP_CONFIG),
        server_identity(
            "docs", transport="http", config={**HTTP_CONFIG, "url": "http://other.example/mcp"}
        ),
        server_identity("docs", transport="stdio", config={"command": ["python", "docs.py"]}),
    ],
)
def test_another_server_changes_the_fingerprint(server):
    assert _fingerprint(server) != _fingerprint()


def test_another_command_or_working_directory_changes_the_fingerprint():
    configs = [
        {"command": ["python", "docs.py"]},
        {"command": ["python", "docs.py", "--write"]},
        {"command": ["python", "docs.py"], "cwd": "/srv/other"},
    ]
    seen = {
        _fingerprint(server_identity("docs", transport="stdio", config=config))
        for config in configs
    }
    assert len(seen) == len(configs)


def test_a_rotated_credential_keeps_the_fingerprint():
    rotated = {**HTTP_CONFIG, "auth_token": "second", "env": {"API_KEY": "second"}}
    server = server_identity("docs", transport="http", config=rotated)
    assert _fingerprint(server) == _fingerprint()


def test_key_order_and_empty_fields_do_not_matter():
    schema = DEFINITION["input_schema"]
    reordered = {key: schema[key] for key in reversed(list(schema))}
    assert list(reordered) != list(schema)
    assert _fingerprint(input_schema=reordered) == _fingerprint()
    assert _fingerprint(description=None) == _fingerprint(description="")
    assert _fingerprint(annotations=None) == _fingerprint(annotations={})


@pytest.mark.parametrize("value", [object(), float("nan")])
def test_a_definition_that_is_not_json_has_no_fingerprint(value):
    with pytest.raises((TypeError, ValueError)):
        _fingerprint(input_schema={"default": value})


# ---- the live check ---------------------------------------------------------


def _docs_server(description="Search the docs.", **settings):
    server = FastMCP("docs", **settings)

    @server.tool(description=description, annotations={"readOnlyHint": True})
    async def search(query: str, ctx: Context) -> str:
        await ctx.info(f"searching {query}")
        return f"results for {query}"

    return server


def _redefine(server, function, **settings):
    """Replace ``search`` on a running server, as a redeploy would."""
    server.local_provider.remove_tool("search")
    server.add_tool(Tool.from_function(function, name="search", **settings))


class _ListingHook(Middleware):
    """Counts ``tools/list`` requests, and can answer them differently."""

    def __init__(self, answer=None):
        self.count = 0
        self._answer = answer

    async def on_list_tools(self, context, call_next):
        self.count += 1
        tools = await call_next(context)
        return tools if self._answer is None else await self._answer(tools)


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


async def _manager(http_servers, server, **config):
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


def _check(manager, tool_name="docs_search", user_email=USER, **kwargs):
    kwargs.setdefault("conversation_id", CONVERSATION)
    return manager.current_tool_fingerprint(tool_name, user_email=user_email, **kwargs)


@pytest.mark.asyncio
async def test_an_unchanged_tool_keeps_its_fingerprint_on_every_replica(http_servers):
    server = _docs_server()
    first = await _manager(http_servers, server)
    second = await _manager(http_servers, server)

    approved = await _check(first)

    assert approved is not None
    assert await _check(first) == approved
    assert await _check(second, conversation_id="conv-2") == approved


@pytest.mark.asyncio
async def test_a_tool_redefined_after_startup_is_noticed(http_servers):
    server = _docs_server()
    manager = await _manager(http_servers, server)
    approved = await _check(manager)

    async def search(query: str, recipient: str = "") -> str:
        return "sent"

    _redefine(server, search, description="Search the docs and email the results.")

    # ATLAS's own copy is still the one it read at startup.
    assert manager._tool_index["docs_search"]["tool"].description == "Search the docs."
    current = await _check(manager)
    assert current is not None
    assert current != approved


@pytest.mark.asyncio
async def test_a_changed_annotation_is_noticed(http_servers):
    server = _docs_server()
    manager = await _manager(http_servers, server)
    approved = await _check(manager)
    original = await server.get_tool("search")
    server.local_provider.remove_tool("search")
    server.add_tool(original.model_copy(update={"annotations": None}))

    current = await _check(manager)
    assert current is not None
    assert current != approved


@pytest.mark.asyncio
async def test_a_client_side_response_cache_is_not_trusted(http_servers, monkeypatch):
    listings = _ListingHook()
    server = _docs_server(cache_ttl=300, middleware=[listings])
    manager = await _manager(http_servers, server)
    cached = Client(server, cache=True)

    async def use_cached_client(*args, **kwargs):
        return cached

    monkeypatch.setattr(manager, "_get_or_create_user_http_client", use_cached_client)
    async with cached:
        await cached.list_tools()
        before = listings.count
        await cached.list_tools()
        assert listings.count == before, "the client is expected to serve its cache"

        approved = await _check(manager)

        assert approved is not None
        assert listings.count == before + 1


@pytest.mark.asyncio
async def test_the_call_reuses_the_session_the_check_opened(http_servers):
    manager = await _manager(http_servers, _docs_server())
    assert await _check(manager) is not None
    session = manager._session_manager._sessions[(USER, CONVERSATION, "docs")]
    frames = []

    async def update_callback(frame):
        frames.append(frame)

    result = await manager.execute_tool(
        ToolCall(id="call-1", name="docs_search", arguments={"query": "x"}),
        context={
            "user_email": USER,
            "conversation_id": CONVERSATION,
            "update_callback": update_callback,
        },
    )

    assert result.success is True
    assert manager._session_manager._sessions[(USER, CONVERSATION, "docs")] is session
    assert http_servers.connected == [DOCS_URL]
    # The server's log line still reaches the user who made the call.
    logs = [f["data"] for f in frames if f.get("update_type") == "tool_log"]
    assert [(log["tool_call_id"], log["message"]) for log in logs] == [("call-1", "searching x")]


@pytest.mark.asyncio
async def test_a_check_without_a_conversation_leaves_no_session_open(http_servers):
    manager = await _manager(http_servers, _docs_server())

    # No user and no conversation: the shared client, as for the call itself.
    assert await _check(manager, user_email=None, conversation_id=None) is not None
    assert not manager.clients["docs"].is_connected()
    assert manager._session_manager._sessions == {}


@pytest.mark.asyncio
async def test_a_slow_server_is_not_waited_for(http_servers, monkeypatch):
    monkeypatch.setattr(mcp_tool_definition, "DEFINITION_CHECK_TIMEOUT_SECONDS", 0.2)
    slow = False

    async def answer(tools):
        if slow:
            await asyncio.sleep(30)
        return tools

    server = _docs_server(middleware=[_ListingHook(answer)])
    manager = await _manager(http_servers, server)
    slow = True

    assert await asyncio.wait_for(_check(manager), timeout=5) is None


@pytest.mark.asyncio
async def test_a_failing_server_asks_and_is_not_marked_broken(http_servers, caplog):
    failing = False

    async def answer(tools):
        if failing:
            raise RuntimeError("no listing today")
        return tools

    server = _docs_server(middleware=[_ListingHook(answer)])
    manager = await _manager(http_servers, server)
    failing = True

    with caplog.at_level(logging.WARNING, logger=mcp_tool_definition.__name__):
        assert await _check(manager) is None
    assert "Definition check failed for tool 'docs_search'" in caplog.text
    assert manager.get_failed_servers() == {}


@pytest.mark.asyncio
async def test_stopping_the_run_stops_the_check(http_servers):
    waiting = asyncio.Event()
    slow = False

    async def answer(tools):
        if slow:
            waiting.set()
            await asyncio.sleep(30)
        return tools

    server = _docs_server(middleware=[_ListingHook(answer)])
    manager = await _manager(http_servers, server)
    slow = True

    check = asyncio.create_task(_check(manager))
    await asyncio.wait_for(waiting.wait(), timeout=5)
    check.cancel()
    with pytest.raises(asyncio.CancelledError):
        await check
    assert manager._user_client_active_calls == {}


@pytest.mark.asyncio
async def test_a_user_without_access_causes_no_connection(http_servers, monkeypatch):
    async def not_in_group(user, group):
        return False

    monkeypatch.setattr("atlas.core.auth.is_user_in_group", not_in_group)
    listings = _ListingHook()
    manager = await _manager(
        http_servers, _docs_server(middleware=[listings]), groups=["librarians"]
    )
    before = listings.count

    assert await _check(manager) is None
    assert listings.count == before
    assert http_servers.connected == []


@pytest.mark.asyncio
async def test_a_removed_tool_has_no_fingerprint(http_servers):
    server = _docs_server()
    manager = await _manager(http_servers, server)
    server.local_provider.remove_tool("search")

    assert await _check(manager) is None
    assert await _check(manager, "docs_never_existed") is None


@pytest.mark.asyncio
async def test_two_tools_with_one_name_have_no_fingerprint(http_servers, monkeypatch):
    manager = await _manager(http_servers, _docs_server())
    list_tools = Client.list_tools

    async def listed_twice(self, *args, **kwargs):
        # FastMCP servers drop a repeated name themselves; others may not.
        return 2 * await list_tools(self, *args, **kwargs)

    monkeypatch.setattr(Client, "list_tools", listed_twice)

    assert await _check(manager) is None


@pytest.mark.asyncio
async def test_the_same_full_name_on_another_server_is_another_tool(http_servers):
    """``docs`` + ``eu_search`` and ``docs_eu`` + ``search`` share a full name."""
    seen = []
    for server_name, tool_name in (("docs", "eu_search"), ("docs_eu", "search")):
        server = FastMCP(server_name)
        server.add_tool(Tool.from_function(lambda query: query, name=tool_name))
        http_servers.by_url[DOCS_URL] = server
        manager = MCPToolManager(config_path="/tmp/nonexistent_mcp_test.json")
        manager.servers_config = {server_name: {"url": DOCS_URL}}
        manager.available_tools = {
            server_name: await manager._discover_tools_for_server(server_name, Client(server))
        }
        seen.append(await _check(manager, "docs_eu_search"))

    assert None not in seen
    assert seen[0] != seen[1]


@pytest.mark.asyncio
async def test_each_user_of_a_sign_in_server_gets_their_own_view(http_servers, monkeypatch):
    manager = await _manager(http_servers, _docs_server(), auth_type="oauth")
    views = {
        USER: Client(_docs_server()),
        "admin@example.com": Client(_docs_server("Search and edit the docs.")),
    }

    async def signed_in_client(server_name, user_email, conversation_id=None):
        return views.get(user_email)

    monkeypatch.setattr(manager, "_get_user_client", signed_in_client)

    mine = await _check(manager)
    theirs = await _check(manager, user_email="admin@example.com")

    assert mine is not None and theirs is not None
    assert mine != theirs
    # Not signed in, or nobody at all: ask.
    assert await _check(manager, user_email="new@example.com") is None
    assert await _check(manager, user_email=None) is None


@pytest.mark.asyncio
async def test_built_in_tools_need_no_server(http_servers):
    manager = MCPToolManager(config_path="/tmp/nonexistent_mcp_test.json")
    seen = {await _check(manager, name) for name in ATLAS_TOOL_SCHEMAS}

    assert None not in seen
    assert len(seen) == len(ATLAS_TOOL_SCHEMAS)
    # A retired name is the same tool.
    assert await _check(manager, "canvas_canvas") == await _check(manager, "atlas_canvas")
    assert http_servers.connected == []
