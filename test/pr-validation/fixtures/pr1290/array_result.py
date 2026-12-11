"""Call the fixture server's tools through MCPToolManager and check what the model is sent."""
import asyncio
import json
import os
import sys
import tempfile

from atlas.domain.messages.models import ToolCall
from atlas.modules.mcp_tools.client import MCPToolManager

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def check(passed: bool, what: str) -> bool:
    print(f"{'PASSED' if passed else 'FAILED'}: {what}")
    return passed


async def main() -> int:
    config = os.path.join(tempfile.mkdtemp(prefix="pr1290_"), "mcp.json")
    with open(config, "w") as handle:
        json.dump(
            {"plots": {"command": [sys.executable, os.path.join(HERE, "array_image_server.py")], "cwd": HERE, "groups": ["users"]}},
            handle,
        )
    manager = MCPToolManager(config_path=config)
    await manager.initialize_clients()
    await manager.discover_tools()
    user = {"user_email": "alice@example.com"}

    series = await manager.execute_tool(ToolCall(id="c1", name="plots_series", arguments={}), user)
    nothing = await manager.execute_tool(ToolCall(id="c2", name="plots_nothing", arguments={}), user)
    image_data = series.artifacts[0]["b64"] if series.artifacts else ""
    print(f"array next to an image: {len(series.content)} characters sent to the model: {series.content[:80]}")
    print(f"empty array: {nothing.content}")

    checks = [
        check(json.loads(series.content) == {"results": [1, 2, 3]}, "the array is the result the model is sent"),
        check(len(series.artifacts) == 1 and len(image_data) > 10000, "the image is still returned as an artifact"),
        check(bool(image_data) and image_data not in series.content, "the image data is not in the text sent to the model"),
        check(json.loads(nothing.content) == {"results": []}, "an empty array is sent as an empty array"),
    ]
    return 0 if all(checks) else 1


sys.exit(asyncio.run(main()))
