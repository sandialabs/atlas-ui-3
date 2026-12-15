"""A tool whose inputSchema a provider would reject is left out of the inventory (#727)."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from atlas.modules.mcp_tools.client import MCPToolManager
from atlas.modules.mcp_tools.mcp_discovery import _input_schema_problem, usable_tools

OBJECT_SCHEMA = {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}
STRING_SCHEMA = {"type": "string", "description": "the document title"}


def _tool(name, schema):
    return SimpleNamespace(name=name, description="", inputSchema=schema, execution=None)


def _client(tools):
    client = AsyncMock()
    client.list_tools = AsyncMock(return_value=tools)
    return client


@pytest.mark.parametrize(
    "schema",
    [
        None,
        {},
        OBJECT_SCHEMA,
        {"type": "object"},
        {"properties": {"query": {"type": "string"}}},
        {"type": ["object", "null"]},
        {"type": None, "properties": None, "required": None},
        {"anyOf": [{"type": "object"}]},
    ],
    ids=[
        "none",
        "empty",
        "object",
        "object-without-properties",
        "properties-without-type",
        "object-or-null",
        "null-type-properties-and-required",
        "any-of-without-type",
    ],
)
def test_schemas_that_can_describe_an_object_are_kept(schema):
    assert _input_schema_problem(schema) is None


@pytest.mark.parametrize(
    "schema, problem",
    [
        (STRING_SCHEMA, "inputSchema type is 'string', not 'object'"),
        ({"type": ["string", "null"]}, "inputSchema type is ['string', 'null'], not 'object'"),
        ({"type": "object", "properties": ["query"]}, "inputSchema properties is not an object"),
        ({"type": "object", "required": "query"}, "inputSchema required is not a list of names"),
        ({"type": "object", "required": [1]}, "inputSchema required is not a list of names"),
        ({"type": "object", "properties": ""}, "inputSchema properties is not an object"),
        ({"type": "object", "required": 0}, "inputSchema required is not a list of names"),
        ({"type": []}, "inputSchema type is [], not 'object'"),
        ({"type": "x" * 500}, "inputSchema type is '" + "x" * 76 + "..., not 'object'"),
    ],
    ids=[
        "string-type",
        "type-list",
        "properties-list",
        "required-string",
        "required-numbers",
        "properties-empty-string",
        "required-zero",
        "type-empty-list",
        "long-type",
    ],
)
def test_schemas_that_cannot_describe_an_object_are_named(schema, problem):
    assert _input_schema_problem(schema) == problem


def test_usable_tools_drops_the_bad_tool_and_says_which_server(caplog):
    lookup, healthy = _tool("lookup", STRING_SCHEMA), _tool("healthy", OBJECT_SCHEMA)

    with caplog.at_level(logging.WARNING, logger="atlas.modules.mcp_tools.mcp_discovery"):
        kept = usable_tools("docs", [lookup, healthy])

    assert kept == [healthy]
    assert "Skipping tool 'lookup' from MCP server 'docs': inputSchema type is 'string', not 'object'" in caplog.text


@pytest.mark.asyncio
async def test_startup_discovery_leaves_the_bad_tool_out_of_the_inventory():
    manager = MCPToolManager(config_path="/tmp/nonexistent_mcp_test.json")
    manager.servers_config["docs"] = {}

    server_data = await manager._discover_tools_for_server(
        "docs", _client([_tool("lookup", STRING_SCHEMA), _tool("healthy", OBJECT_SCHEMA)])
    )
    manager.available_tools["docs"] = server_data

    assert [tool.name for tool in server_data["tools"]] == ["healthy"]
    schemas = manager.get_tools_schema(["docs_lookup", "docs_healthy"])
    assert [schema["function"]["name"] for schema in schemas] == ["docs_healthy"]


@pytest.mark.asyncio
async def test_per_user_discovery_leaves_the_bad_tool_out():
    manager = MCPToolManager.__new__(MCPToolManager)
    client = _client([_tool("lookup", STRING_SCHEMA), _tool("healthy", OBJECT_SCHEMA)])
    client.__aenter__.return_value = client

    with patch.object(MCPToolManager, "_discovery_timeout", return_value=5):
        tools = await manager._list_tools_with_client("docs", client)

    assert [tool.name for tool in tools] == ["healthy"]
