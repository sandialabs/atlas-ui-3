"""Test that tool details (description and inputSchema) are included in config API response."""

import os
import sys

import pytest

# Ensure backend is on path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from atlas.modules.mcp_tools.client import MCPToolManager
from atlas.routes.config_routes import _atlas_tools_info


class FakeTool:
    """Mock tool object for testing."""
    def __init__(self, name, description="", input_schema=None):
        self.name = name
        self.description = description
        self.input_schema = input_schema or {"type": "object", "properties": {}}


@pytest.fixture
def mock_mcp_manager(monkeypatch):
    """Create a mock MCP manager with test data."""
    manager = MCPToolManager()

    # Mock available_tools with detailed tool information
    manager.available_tools = {
        "test_server": {
            "tools": [
                FakeTool(
                    "test_tool",
                    "This is a test tool description",
                    {
                        "type": "object",
                        "properties": {
                            "arg1": {
                                "type": "string",
                                "description": "First argument"
                            },
                            "arg2": {
                                "type": "number",
                                "description": "Second argument"
                            }
                        },
                        "required": ["arg1"]
                    }
                )
            ],
            "config": {
                "description": "Test server",
                "author": "Test Author"
            }
        }
    }

    manager.available_prompts = {}
    return manager


def test_tools_detailed_includes_description_and_schema(mock_mcp_manager):
    """Test that tools_detailed field contains description and inputSchema."""
    server_tools = mock_mcp_manager.available_tools["test_server"]["tools"]
    # Simulate what the config endpoint does
    tools_detailed = []
    for tool in server_tools:
        tool_detail = {
            'name': tool.name,
            'description': tool.description or '',
            'inputSchema': getattr(tool, 'input_schema', {}) or {}
        }
        tools_detailed.append(tool_detail)

    # Verify the structure
    assert len(tools_detailed) == 1
    assert tools_detailed[0]['name'] == 'test_tool'
    assert tools_detailed[0]['description'] == 'This is a test tool description'
    assert 'inputSchema' in tools_detailed[0]
    assert 'properties' in tools_detailed[0]['inputSchema']
    assert 'arg1' in tools_detailed[0]['inputSchema']['properties']
    assert tools_detailed[0]['inputSchema']['properties']['arg1']['type'] == 'string'
    assert tools_detailed[0]['inputSchema']['properties']['arg1']['description'] == 'First argument'


def test_canvas_tool_has_detailed_info():
    """Test that canvas pseudo-tool has detailed information."""
    canvas_tools_detailed = [{
        'name': 'canvas',
        'description': 'Display final rendered content in a visual canvas panel. Use this for: 1) Complete code (not code discussions), 2) Final reports/documents (not report discussions), 3) Data visualizations, 4) Any polished content that should be viewed separately from the conversation.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'content': {
                    'type': 'string',
                    'description': 'The content to display in the canvas. Can be markdown, code, or plain text.'
                }
            },
            'required': ['content']
        }
    }]

    # Verify canvas tool structure
    assert len(canvas_tools_detailed) == 1
    assert canvas_tools_detailed[0]['name'] == 'canvas'
    assert 'description' in canvas_tools_detailed[0]
    assert len(canvas_tools_detailed[0]['description']) > 0
    assert 'inputSchema' in canvas_tools_detailed[0]
    assert 'content' in canvas_tools_detailed[0]['inputSchema']['properties']


def test_atlas_pseudo_server_has_tools_panel_info():
    """The consolidated ATLAS server exposes all four built-ins (#855)."""
    tools_info = _atlas_tools_info(sleep_enabled=True, search_enabled=True)

    assert tools_info["server"] == "atlas"
    assert sorted(tools_info["tools"]) == [
        "canvas",
        "discover_sources",
        "search",
        "sleep",
    ]
    assert tools_info["tool_count"] == 4

    detailed = {tool["name"]: tool for tool in tools_info["tools_detailed"]}
    # ``query`` is the only *required* argument; the other two tune retrieval
    # and cannot name a source.
    assert detailed["search"]["inputSchema"]["required"] == ["query"]
    assert list(detailed["search"]["inputSchema"]["properties"]) == [
        "query",
        "max_results",
        "depth",
    ]
    # Discovery takes nothing at all -- the authenticated user decides the
    # result, and the user is not a model input.
    assert detailed["discover_sources"]["inputSchema"]["properties"] == {}
    assert "content" in detailed["canvas"]["inputSchema"]["properties"]
    assert "seconds" in detailed["sleep"]["inputSchema"]["properties"]

    # The built-in server is permitted under every classification (#1261),
    # not pinned to one level.
    assert tools_info["all_data_classifications"] is True
    assert tools_info["compliance_level"] is None
    # Without compliance levels there is no level list to enumerate.
    assert tools_info["allowed_data_classifications"] is None

    # User identity must never be advertised as a model-facing parameter.
    for tool in tools_info["tools_detailed"]:
        assert "_atlas_user" not in tool["inputSchema"].get("properties", {})


def test_atlas_pseudo_server_includes_observation_tools_when_launch_is_enabled():
    tools_info = _atlas_tools_info(
        sleep_enabled=True, search_enabled=True, launch_enabled=True
    )

    assert {"launch_subagent", "get_subagent_runs", "get_subagent_result"} <= set(tools_info["tools"])


def test_atlas_pseudo_server_drops_disabled_tools():
    """Gated built-ins drop out of the tool list; the server itself stays."""
    tools_info = _atlas_tools_info(sleep_enabled=False, search_enabled=False)

    assert tools_info["server"] == "atlas"
    assert tools_info["tools"] == ["canvas"]
    assert tools_info["tool_count"] == 1


def test_atlas_pseudo_server_lists_every_configured_classification():
    """With levels enabled, every configured level is allowed (#1261).

    A client that filters on ``allowed_data_classifications`` keeps the
    built-in server under any level, matching the policy exemption.
    """
    levels = ["Public", "Internal", "CUI"]
    tools_info = _atlas_tools_info(
        sleep_enabled=True, search_enabled=True, all_classifications=levels
    )

    assert tools_info["all_data_classifications"] is True
    assert tools_info["allowed_data_classifications"] == levels
    assert tools_info["allowed_data_classifications"] is not levels
    assert tools_info["compliance_level"] is None


def test_all_compliance_level_names_follows_the_feature_flag(monkeypatch):
    from types import SimpleNamespace

    import atlas.core.compliance as compliance
    from atlas.routes.config_routes import _all_compliance_level_names

    manager = SimpleNamespace(get_all_levels=lambda: ["Public", "Internal"])
    monkeypatch.setattr(compliance, "get_compliance_manager", lambda: manager)

    enabled = SimpleNamespace(feature_compliance_levels_enabled=True)
    disabled = SimpleNamespace(feature_compliance_levels_enabled=False)
    assert _all_compliance_level_names(enabled) == ["Public", "Internal"]
    assert _all_compliance_level_names(disabled) is None

    # No levels defined: no list rather than an empty one, which a client
    # filtering on the list would read as "permitted for nothing".
    manager.get_all_levels = lambda: []
    assert _all_compliance_level_names(enabled) is None

    # A malformed answer degrades to no list instead of failing /api/config.
    manager.get_all_levels = lambda: None
    assert _all_compliance_level_names(enabled) is None
    manager.get_all_levels = lambda: 42
    assert _all_compliance_level_names(enabled) is None

    def boom():
        raise RuntimeError("levels unavailable")

    monkeypatch.setattr(compliance, "get_compliance_manager", boom)
    assert _all_compliance_level_names(enabled) is None
