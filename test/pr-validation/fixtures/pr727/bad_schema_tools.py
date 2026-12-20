"""Discover the fixture server through MCPToolManager and check what a turn would be sent."""
import asyncio
import json
import logging
import os
import sys
import tempfile

from atlas.domain.messages.models import ToolCall
from atlas.modules.mcp_tools.client import MCPToolManager

HERE = os.path.dirname(os.path.abspath(__file__))
SELECTED = ["docs_lookup", "docs_search", "docs_healthy"]


# MCP Python SDK 2.x refuses the whole tools/list result when one tool is
# invalid, so the server's valid tool is lost with the two bad ones
# (modelcontextprotocol/python-sdk#4149). Until that changes, this script checks
# that Atlas explains the failure and never sends a bad schema. Once the SDK
# keeps valid tools, the known-gap branch fails on purpose: remove it, and the
# xfail marker on test_a_server_keeps_its_valid_tools_when_one_tool_is_invalid.
SDK_GAP = "modelcontextprotocol/python-sdk#4149"


class Warnings(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def check(passed: bool, what: str) -> bool:
    print(f"{'PASSED' if passed else 'FAILED'}: {what}")
    return passed


async def main() -> int:
    warnings = Warnings()
    discovery_log = logging.getLogger("atlas.modules.mcp_tools.mcp_discovery")
    discovery_log.setLevel(logging.WARNING)
    discovery_log.addHandler(warnings)

    with tempfile.TemporaryDirectory(prefix="pr727_") as config_dir:
        return await discover_and_check(os.path.join(config_dir, "mcp.json"), warnings)


async def discover_and_check(config: str, warnings: Warnings) -> int:
    with open(config, "w") as handle:
        json.dump(
            {"docs": {"command": [sys.executable, os.path.join(HERE, "bad_schema_server.py")], "cwd": HERE, "groups": ["users"]}},
            handle,
        )
    manager = MCPToolManager(config_path=config)
    await manager.initialize_clients()
    await manager.discover_tools()
    user = {"user_email": "alice@example.com"}

    discovered = [tool.name for tool in manager.available_tools["docs"]["tools"]]
    schemas = manager.get_tools_schema(SELECTED, user["user_email"])
    healthy = await manager.execute_tool(ToolCall(id="c1", name="docs_healthy", arguments={"query": "x"}), user)
    skipped = [line for line in warnings.lines if line.startswith("Skipping tool")]
    print(f"discovered: {discovered}")
    for schema in schemas:
        print(f"sent to the provider: {schema['function']['name']} {json.dumps(schema['function']['parameters'])}")
    for line in skipped:
        print(f"WARNING {line}")

    listing_rejected = [line for line in warnings.lines if line.startswith("DEBUG: Invalid tool listing from 'docs'")]
    if not discovered and listing_rejected:
        print(f"KNOWN GAP ({SDK_GAP}): the SDK refused the whole tool list, so 'healthy' is lost too")
        checks = [
            check(not schemas, "no tool from the refused listing is sent to the provider"),
            check(not healthy.success, "no tool from the refused listing runs"),
            check(
                # mcp-types 2.4 stops at the first invalid tool, 2.3 also names tool 1.
                "counted from 0: 0 (inputSchema.type)" in listing_rejected[0] and SDK_GAP in listing_rejected[0],
                "the failure names the server, the refused tools and fields, and the SDK issue",
            ),
        ]
        return 0 if all(checks) else 1

    print(f"{SDK_GAP} looks fixed: the SDK no longer refuses the whole listing. Update this script.")
    checks = [
        check(False, "known-gap branch removed after the SDK change"),
        check(discovered == ["healthy"], "only the tool with an object schema is in the inventory"),
        check([s["function"]["name"] for s in schemas] == ["docs_healthy"], "a turn selecting all three is sent only the usable tool"),
        check(all(s["function"]["parameters"].get("type") == "object" for s in schemas), "every schema sent is an object schema"),
        check(healthy.success, "the usable tool still runs"),
    ]
    return 0 if all(checks) else 1


sys.exit(asyncio.run(main()))
