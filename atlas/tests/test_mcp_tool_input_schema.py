"""A tool whose inputSchema a provider would reject is left out of the inventory (#727)."""

import json
import logging
import sys
import warnings
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import fastmcp
import mcp_types
import pytest
from fastmcp import Client, FastMCPDeprecationWarning
from fastmcp.client.transports import StdioTransport
from mcp_types.methods import validate_server_result
from pydantic import ValidationError

from atlas.modules.mcp_tools.client import MCPToolManager
from atlas.modules.mcp_tools.mcp_discovery import (
    ToolListingRefused,
    _input_schema_problem,
    describe_rejected_tool_listing,
    rejected_tool_listing,
    tool_listing_rejection_reason,
    usable_tools,
)

OBJECT_SCHEMA = {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}
STRING_SCHEMA = {"type": "string", "description": "the document title"}


def _tool(name, schema):
    # The SDK's Tool model names the field input_schema (MCP SDK v2).
    return SimpleNamespace(name=name, description="", input_schema=schema, execution=None)


def _sdk_tool(name, schema):
    return mcp_types.Tool(name=name, description="", input_schema=schema)


@pytest.fixture
def no_camelcase_bridge(monkeypatch):
    """FastMCP's camelCase shim off: tool.inputSchema raises AttributeError.

    The shim is deprecated (a deployment can turn it off with
    FASTMCP_MCP_CAMELCASE_COMPAT=false, and FastMCP plans to remove it), so
    the guard must not depend on it.
    """
    monkeypatch.setattr(fastmcp.settings, "mcp_camelcase_compat", False)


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


def test_usable_tools_reads_the_sdk_field_without_the_camelcase_bridge(no_camelcase_bridge, caplog):
    lookup, healthy = _sdk_tool("lookup", STRING_SCHEMA), _sdk_tool("healthy", OBJECT_SCHEMA)
    assert not hasattr(lookup, "inputSchema")

    with caplog.at_level(logging.WARNING, logger="atlas.modules.mcp_tools.mcp_discovery"):
        kept = usable_tools("docs", [lookup, healthy])

    assert kept == [healthy]
    assert "Skipping tool 'lookup' from MCP server 'docs'" in caplog.text


@pytest.mark.asyncio
async def test_startup_discovery_drops_a_bad_sdk_tool_without_the_camelcase_bridge(no_camelcase_bridge):
    manager = MCPToolManager(config_path="/tmp/nonexistent_mcp_test.json")
    manager.servers_config["docs"] = {}

    server_data = await manager._discover_tools_for_server(
        "docs", _client([_sdk_tool("lookup", STRING_SCHEMA), _sdk_tool("healthy", OBJECT_SCHEMA)])
    )

    assert [tool.name for tool in server_data["tools"]] == ["healthy"]


def test_usable_tools_does_not_read_the_deprecated_camelcase_field():
    with warnings.catch_warnings():
        warnings.simplefilter("error", FastMCPDeprecationWarning)
        kept = usable_tools("docs", [_sdk_tool("healthy", OBJECT_SCHEMA)])
    assert [tool.name for tool in kept] == ["healthy"]


# MCP Python SDK 2.x validates the whole tools/list result and refuses all of it
# when one tool is invalid, before usable_tools sees the listing
# (modelcontextprotocol/python-sdk#4149). Discovery then says which positions
# were rejected, instead of only the raw pydantic error.

REJECTED_LISTING = {
    "tools": [
        {"name": "lookup", "inputSchema": STRING_SCHEMA},
        {"name": "healthy", "inputSchema": OBJECT_SCHEMA},
        {"name": "search", "inputSchema": {"type": "object", "required": "query"}},
    ]
}


def _sdk_rejection():
    try:
        validate_server_result("tools/list", "2025-11-25", REJECTED_LISTING)
    except ValidationError as exc:
        return exc
    raise AssertionError("the SDK accepted a listing with an invalid inputSchema")


# Every invalid tool in REJECTED_LISTING, with the fields at fault.
REJECTED_TOOLS = {0: ["inputSchema.type"], 2: ["inputSchema.required"]}


def _sdk_refused_tools():
    """The refused tools as the installed SDK names them.

    mcp-types 2.3 names every invalid tool; 2.4 stops at the first invalid
    list item, so it names tool 0 only. Either way tool 0 must be named.
    """
    named = {error["loc"][1] for error in _sdk_rejection().errors() if error["loc"][:1] == ("tools",)}
    assert 0 in named, named
    return {position: fields for position, fields in REJECTED_TOOLS.items() if position in named}


def _sdk_refused_text():
    return "; ".join(f"{position} ({', '.join(fields)})" for position, fields in _sdk_refused_tools().items())


def test_rejected_tool_listing_names_each_refused_tool_and_field():
    assert rejected_tool_listing(ToolListingRefused(_sdk_rejection())) == _sdk_refused_tools()
    assert rejected_tool_listing(ValueError("boom")) is None
    assert "counted from 0: 0 (inputSchema.type); 2 (inputSchema.required)." in describe_rejected_tool_listing(
        {0: ["inputSchema.type"], 2: ["inputSchema.required"]}
    )


def _rejection_of(raw):
    try:
        validate_server_result("tools/list", "2025-11-25", raw)
    except ValidationError as exc:
        return exc
    raise AssertionError("the SDK accepted the listing")


def test_rejected_tool_listing_names_fields_other_than_the_input_schema():
    # The SDK refuses a listing over any invalid tool field, so the message
    # must not send the admin to inputSchema when the fault is elsewhere.
    raw = {"tools": [{"inputSchema": OBJECT_SCHEMA, "outputSchema": STRING_SCHEMA}]}
    assert rejected_tool_listing(ToolListingRefused(_rejection_of(raw))) == {0: ["name", "outputSchema.type"]}


def test_rejected_tool_listing_ignores_a_listing_refused_without_a_tool_at_fault():
    # No tool is to blame here, so discovery keeps its generic diagnosis.
    assert rejected_tool_listing(ToolListingRefused(_rejection_of({"tools": "not a list"}))) is None


def test_rejected_tool_listing_does_not_depend_on_the_sdk_model_title():
    # The pydantic title is an SDK detail; the same error locations under a
    # renamed result model must still be explained. The errors are built here,
    # not taken from the SDK, so this also covers several refused tools on SDK
    # versions that stop at the first one.
    renamed = ValidationError.from_exception_data(
        "RenamedToolsResult",
        [
            {"type": "literal_error", "loc": ("tools", 0, "inputSchema", "type"), "input": "string",
             "ctx": {"expected": "'object'"}},
            {"type": "list_type", "loc": ("tools", 2, "inputSchema", "required"), "input": "query"},
        ],
    )
    assert renamed.title == "RenamedToolsResult"
    assert rejected_tool_listing(ToolListingRefused(renamed)) == REJECTED_TOOLS


def test_a_validation_error_outside_tools_list_is_not_a_refused_listing():
    # Same error locations, but not raised by list_server_tools: a handshake
    # error must keep the generic diagnosis.
    assert rejected_tool_listing(_sdk_rejection()) is None


def test_an_unmapped_listing_refusal_is_explained_and_counted_without_its_own_warning(caplog):
    # The caller logs the returned line, so the helper itself logs nothing:
    # one refused attempt is one warning and one metric.
    with patch("atlas.modules.mcp_tools.mcp_discovery.log_metric") as metric, caplog.at_level(
        logging.WARNING, logger="atlas.modules.mcp_tools.mcp_discovery"
    ):
        reason = tool_listing_rejection_reason(
            "docs", ToolListingRefused(_rejection_of({"tools": "not a list"}))
        )

    assert reason.startswith(
        "the MCP SDK refused the server's tool list with a validation error that names no tool position (1 error(s))"
    )
    assert caplog.text == ""
    metric.assert_called_once_with(
        "mcp_tool_listing_unmapped_validation_error", server="docs", error_count=1
    )


def test_other_discovery_errors_are_not_counted_as_unmapped_listings(caplog):
    with patch("atlas.modules.mcp_tools.mcp_discovery.log_metric") as metric, caplog.at_level(
        logging.WARNING, logger="atlas.modules.mcp_tools.mcp_discovery"
    ):
        assert tool_listing_rejection_reason("docs", TimeoutError("slow")) is None
        # A validation error from the handshake, not from tools/list.
        assert tool_listing_rejection_reason("docs", _rejection_of({"tools": "not a list"})) is None
        assert tool_listing_rejection_reason("docs", ToolListingRefused(_sdk_rejection())).startswith(
            "the MCP SDK refused"
        )

    metric.assert_not_called()
    assert "names no tool position" not in caplog.text


def _handshake_rejection():
    # A schema-invalid initialize result, refused the way the SDK refuses one.
    try:
        validate_server_result("initialize", "2025-11-25", {"protocolVersion": "2025-11-25"})
    except ValidationError as exc:
        return exc
    raise AssertionError("the SDK accepted an initialize result without capabilities")


@pytest.mark.asyncio
async def test_startup_discovery_does_not_read_a_handshake_error_as_a_refused_listing(caplog):
    manager = MCPToolManager(config_path="/tmp/nonexistent_mcp_test.json")
    manager.servers_config["docs"] = {}
    client = _client([])
    client.__aenter__.side_effect = _handshake_rejection()

    with patch("atlas.modules.mcp_tools.mcp_discovery.log_metric") as metric, caplog.at_level(
        logging.WARNING, logger="atlas.modules.mcp_tools.mcp_discovery"
    ):
        server_data = await manager._discover_tools_for_server("docs", client)

    assert server_data["tools"] == []
    client.list_tools.assert_not_called()
    metric.assert_not_called()
    assert "Invalid tool listing" not in caplog.text
    assert "refused the server's" not in manager._failed_servers["docs"]["error"]


@pytest.mark.asyncio
async def test_per_user_discovery_does_not_read_a_handshake_error_as_a_refused_listing(caplog):
    manager = MCPToolManager.__new__(MCPToolManager)
    client = _client([])
    client.__aenter__.side_effect = _handshake_rejection()

    with patch.object(MCPToolManager, "_discovery_timeout", return_value=5), patch(
        "atlas.modules.mcp_tools.mcp_discovery.log_metric"
    ) as metric, caplog.at_level(logging.WARNING):
        assert await manager._list_tools_with_client("docs", client) is None

    metric.assert_not_called()
    assert "refused the server's" not in caplog.text


@pytest.mark.asyncio
async def test_per_user_discovery_logs_one_warning_and_one_metric_per_unmapped_refusal(caplog):
    manager = MCPToolManager.__new__(MCPToolManager)
    client = _client([])
    client.list_tools = AsyncMock(side_effect=_rejection_of({"tools": "not a list"}))
    client.__aenter__.return_value = client

    with patch.object(MCPToolManager, "_discovery_timeout", return_value=5), patch(
        "atlas.modules.mcp_tools.mcp_discovery.log_metric"
    ) as metric, caplog.at_level(logging.WARNING):
        assert await manager._list_tools_with_client("docs", client) is None

    warnings_logged = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings_logged) == 1, [record.getMessage() for record in warnings_logged]
    assert "names no tool position" in warnings_logged[0].getMessage()
    metric.assert_called_once()


@pytest.mark.asyncio
async def test_startup_discovery_explains_a_rejected_tool_listing(caplog):
    manager = MCPToolManager(config_path="/tmp/nonexistent_mcp_test.json")
    manager.servers_config["docs"] = {}
    client = AsyncMock()
    client.list_tools = AsyncMock(side_effect=_sdk_rejection())

    with caplog.at_level(logging.ERROR, logger="atlas.modules.mcp_tools.mcp_discovery"):
        server_data = await manager._discover_tools_for_server("docs", client)

    assert server_data["tools"] == []
    assert "Invalid tool listing from 'docs'" in caplog.text
    assert _sdk_refused_text() in caplog.text
    assert _sdk_refused_text() in manager._failed_servers["docs"]["error"]


RAW_SERVER = '''
import json, sys
TOOLS = %s
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method, params = request.get("method"), request.get("params") or {}
    if method == "initialize":
        result = {"protocolVersion": params.get("protocolVersion"), "capabilities": {"tools": {}},
                  "serverInfo": {"name": "docs", "version": "1.0.0"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                          "error": {"code": -32601, "message": "Method not found"}}), flush=True)
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
''' % json.dumps(REJECTED_LISTING["tools"])


class _KnownSdkGap(Exception):
    """The SDK refused the canary listing for the reason the canary tracks."""


@pytest.mark.asyncio
@pytest.mark.xfail(
    strict=True,
    raises=_KnownSdkGap,
    reason="MCP SDK 2.x refuses a whole tools/list for one invalid tool "
    "(modelcontextprotocol/python-sdk#4149). When this passes, the SDK keeps "
    "valid tools: remove this marker and the known-gap branch in "
    "test/pr-validation/fixtures/pr727/bad_schema_tools.py.",
)
async def test_a_server_keeps_its_valid_tools_when_one_tool_is_invalid(tmp_path):
    server = tmp_path / "server.py"
    server.write_text(RAW_SERVER)
    manager = MCPToolManager(config_path="/tmp/nonexistent_mcp_test.json")
    manager.servers_config["docs"] = {}
    client = Client(StdioTransport(command=sys.executable, args=[str(server)]))

    server_data = await manager._discover_tools_for_server("docs", client)

    if not server_data["tools"]:
        # Only the tracked SDK refusal counts as the expected gap. Any other
        # failure (a fixture that does not start, a timeout, a refusal naming
        # other fields) fails this test outright instead of reading as xfail.
        error = manager._failed_servers.get("docs", {}).get("error", "")
        assert _sdk_refused_text() in error, error
        raise _KnownSdkGap(error)
    assert [tool.name for tool in server_data["tools"]] == ["healthy"]


@pytest.mark.asyncio
async def test_per_user_discovery_explains_a_rejected_tool_listing(caplog):
    manager = MCPToolManager.__new__(MCPToolManager)
    client = _client([])
    client.list_tools = AsyncMock(side_effect=_sdk_rejection())
    client.__aenter__.return_value = client

    with patch.object(MCPToolManager, "_discovery_timeout", return_value=5), caplog.at_level(
        logging.WARNING, logger="atlas.modules.mcp_tools.mcp_user_discovery"
    ):
        tools = await manager._list_tools_with_client("docs", client)

    assert tools is None
    assert "Per-user tool discovery failed for server 'docs': ToolListingRefused: the MCP SDK refused" in caplog.text
    assert _sdk_refused_text() in caplog.text
