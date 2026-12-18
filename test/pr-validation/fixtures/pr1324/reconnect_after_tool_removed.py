"""Reconnect an MCP server that came back without one of its tools and check what a turn would be sent.

The outage is a redeploy: the server's working directory is gone while an admin
refreshes it, and is back, with a release that dropped `legacy_export`, by the
time the server is reconnected.
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile

WORK_DIR = tempfile.mkdtemp(prefix="pr1324_")
os.environ["APP_CONFIG_DIR"] = WORK_DIR  # refresh re-reads mcp.json through the config manager
os.environ["MCP_CONFIG_FILE"] = "mcp.json"

from atlas.modules.mcp_tools.client import MCPToolManager  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SELECTED = ["docs_search", "docs_legacy_export"]
USER = "alice@example.com"


def check(passed: bool, what: str) -> bool:
    print(f"{'PASSED' if passed else 'FAILED'}: {what}")
    return passed


def offered(manager: MCPToolManager) -> list:
    return [schema["function"]["name"] for schema in manager.get_tools_schema(SELECTED, USER)]


async def main() -> int:
    deploy_dir = os.path.join(WORK_DIR, "docs-server")
    marker = os.path.join(WORK_DIR, "retired")
    os.mkdir(deploy_dir)
    with open(os.path.join(WORK_DIR, "mcp.json"), "w") as handle:
        json.dump(
            {"docs": {
                "command": [sys.executable, os.path.join(HERE, "shrinking_server.py")],
                "cwd": deploy_dir,
                "env": {"RETIRED_MARKER": marker},
                "groups": ["users"],
            }},
            handle,
        )
    try:
        return await redeploy_and_check(deploy_dir, marker)
    finally:
        shutil.rmtree(WORK_DIR, ignore_errors=True)


async def redeploy_and_check(deploy_dir: str, marker: str) -> int:
    manager = MCPToolManager()
    await manager.initialize_clients()
    await manager.discover_tools()
    before = offered(manager)
    print(f"offered before the redeploy: {before}")

    shutil.rmtree(deploy_dir)
    refresh = await manager.refresh_server("docs")
    print(f"refresh during the redeploy: {refresh['status']} ({refresh['error']})")

    os.mkdir(deploy_dir)
    open(marker, "w").close()
    result = await manager.reconnect_failed_servers(force=True)
    after = offered(manager)
    print(f"reconnected: {result['reconnected']}")
    print(f"server now lists: {[tool.name for tool in manager.available_tools['docs']['tools']]}")
    print(f"offered after the reconnect: {after}")
    print(f"owner of docs_legacy_export: {manager.get_server_for_tool('docs_legacy_export')}")

    checks = [
        check(before == SELECTED, "both tools are offered before the redeploy"),
        check(refresh["status"] == "failed", "a refresh while the server is away fails"),
        check(result["reconnected"] == ["docs"], "the server reconnects once it is back"),
        check(after == ["docs_search"], "a turn selecting both is sent only the tool the server still has"),
        check(manager.get_server_for_tool("docs_legacy_export") is None, "the removed tool is no longer routable"),
    ]
    return 0 if all(checks) else 1


sys.exit(asyncio.run(main()))
