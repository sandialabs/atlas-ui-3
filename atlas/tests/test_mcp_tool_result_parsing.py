"""Tests for generic MCP tool result parsing.

These tests verify that Atlas can parse tool results from both:
1. MCP responses with structuredContent field
2. MCP responses with data only in content[0].text (without structuredContent)
"""

import json
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from pydantic import BaseModel

from atlas.domain.messages.models import ToolCall
from atlas.modules.mcp_tools.client import MCPToolManager
from atlas.modules.mcp_tools.mcp_result_processor import _describe_without_payloads


class MockTextContent:
    """Mock for MCP text content item."""
    def __init__(self, text: str):
        self.text = text
        self.type = "text"


IMAGE_DATA = "aW1hZ2UgYnl0ZXM="


# Dataclasses, because their repr shows the field values as the SDK objects' does.
@dataclass
class ImageBlock:
    data: str = IMAGE_DATA
    mimeType: str = "image/png"
    mime_type: str = "image/png"
    type: str = "image"


@dataclass
class TextBlock:
    text: str
    type: str = "text"


@dataclass
class ContentOnlyResult:
    content: list
    structured_content: Optional[Any] = None
    data: Optional[Any] = None


class MockMCPResultWithStructuredContent:
    """Mock MCP result that includes structured_content field."""
    def __init__(self, payload: dict):
        self.content = [MockTextContent(json.dumps(payload))]
        self.structured_content = payload
        self.data = None
        self.is_error = False
        self.meta = None


class MockMCPResultWithoutStructuredContent:
    """Mock MCP result that only has data in content[0].text (no structured_content)."""
    def __init__(self, payload: dict):
        self.content = [MockTextContent(json.dumps(payload))]
        self.structured_content = None
        self.data = None
        self.is_error = False
        self.meta = None


class MockMCPResultPlainText:
    """Mock MCP result with non-JSON plain text content."""
    def __init__(self, text: str = "Just a plain text result"):
        self.content = [MockTextContent(text)]
        self.structured_content = None
        self.data = None
        self.is_error = False


class MockMCPResultMalformedJson:
    """Mock MCP result with malformed JSON in content."""
    def __init__(self, text: str = "{invalid json: true"):
        self.content = [MockTextContent(text)]
        self.structured_content = None
        self.data = None
        self.is_error = False


class MockMCPResultWithRootData:
    """Mock MCP result whose ``data`` is a validated pydantic/dataclass "Root"
    instance — the FastMCP 3.x client-side shape for an object output_schema
    whose title was pruned. ``json.dumps`` cannot serialize this directly, which
    is the regression this result exercises."""
    def __init__(self, data_obj):
        self.content = [MockTextContent(json.dumps(data_obj.model_dump()))]
        self.structured_content = None
        self.data = data_obj
        self.is_error = False
        self.meta = None


class TestMCPToolResultParsing:
    """Tests for parsing MCP tool results."""

    def _create_screenshot_payload(self):
        """Create a sample screenshot tool response payload."""
        return {
            "results": {"content": "Screenshot captured successfully"},
            "artifacts": [
                {
                    "name": "screenshot.jpg",
                    "b64": "/9j/4AAQSkZJRgABAQEAkACQAAD...",
                    "mime": "image/jpeg",
                    "size": 160805,
                    "description": "screenshot",
                    "viewer": "image"
                }
            ],
            "display": {
                "open_canvas": True,
                "primary_file": "screenshot.jpg",
                "mode": "replace",
                "viewer_hint": "image",
                "title": "screenshot.jpg"
            },
            "meta_data": {
                "capture_time": "2024-01-15T10:30:00Z"
            }
        }

    def test_normalize_mcp_tool_result_with_structured_content(self):
        """Test _normalize_mcp_tool_result with structured_content."""
        manager = MCPToolManager.__new__(MCPToolManager)
        payload = self._create_screenshot_payload()
        raw_result = MockMCPResultWithStructuredContent(payload)

        normalized = manager._normalize_mcp_tool_result(raw_result)

        assert "results" in normalized
        assert normalized["results"]["content"] == "Screenshot captured successfully"

    def test_normalize_mcp_tool_result_without_structured_content(self):
        """Test _normalize_mcp_tool_result falls back to parsing content[0].text."""
        manager = MCPToolManager.__new__(MCPToolManager)
        payload = self._create_screenshot_payload()
        raw_result = MockMCPResultWithoutStructuredContent(payload)

        normalized = manager._normalize_mcp_tool_result(raw_result)

        assert "results" in normalized
        assert normalized["results"]["content"] == "Screenshot captured successfully"

    def test_normalize_keeps_a_json_array_and_leaves_the_image_out(self):
        manager = MCPToolManager.__new__(MCPToolManager)
        raw_result = ContentOnlyResult([TextBlock("[1, 2, 3]"), ImageBlock()])

        normalized = manager._normalize_mcp_tool_result(raw_result)
        artifacts, _, _ = manager._extract_v2_components(raw_result, "plots_series")

        assert IMAGE_DATA not in json.dumps(normalized, default=str)
        assert normalized == {"results": [1, 2, 3]}
        assert [artifact["b64"] for artifact in artifacts] == [IMAGE_DATA]

    @pytest.mark.parametrize("text, expected", [("[]", []), ('[{"id": 1}, {"id": 2}]', [{"id": 1}, {"id": 2}])])
    def test_normalize_keeps_a_json_array_from_content_text(self, text, expected):
        manager = MCPToolManager.__new__(MCPToolManager)

        normalized = manager._normalize_mcp_tool_result(ContentOnlyResult([TextBlock(text)]))

        assert normalized == {"results": expected}

    @pytest.mark.parametrize("via", ["data", "structured_content", "content_text"])
    def test_normalize_keeps_a_large_object_result_without_a_results_key(self, via):
        """A tool returning a big dict (the default for a FastMCP ``-> dict``
        tool, and for any server that does not use the ``results`` key) must
        reach the model whole, not as a list of its key names."""
        manager = MCPToolManager.__new__(MCPToolManager)
        payload = {"id": "r1", "title": "Quarterly report", "body": "x" * 9000}
        if via == "data":
            raw_result = ContentOnlyResult([TextBlock(json.dumps(payload))], data=payload)
        elif via == "structured_content":
            raw_result = ContentOnlyResult([TextBlock(json.dumps(payload))], structured_content=payload)
        else:
            raw_result = ContentOnlyResult([TextBlock(json.dumps(payload))])

        normalized = manager._normalize_mcp_tool_result(raw_result)

        assert normalized == {"results": payload}

    def test_normalize_object_fallback_leaves_out_artifact_bytes(self):
        manager = MCPToolManager.__new__(MCPToolManager)
        payload = {
            "summary": "rendered",
            "artifacts": [{"name": "plot.png", "b64": IMAGE_DATA, "mime": "image/png"}],
        }

        normalized = manager._normalize_mcp_tool_result(ContentOnlyResult([], structured_content=payload))
        artifacts, _, _ = manager._extract_v2_components(ContentOnlyResult([], structured_content=payload), "plots")

        assert IMAGE_DATA not in json.dumps(normalized)
        assert normalized == {
            "results": {"summary": "rendered", "artifacts": [{"name": "plot.png", "mime": "image/png"}]}
        }
        assert [artifact["b64"] for artifact in artifacts] == [IMAGE_DATA]

    def test_normalize_object_fallback_leaves_out_bytes_of_an_unnamed_artifact(self, caplog):
        manager = MCPToolManager.__new__(MCPToolManager)
        payload = {"summary": "rendered", "artifacts": [{"b64": IMAGE_DATA, "mime": "image/png"}]}

        with caplog.at_level("WARNING", logger="atlas.modules.mcp_tools.mcp_result_processor"):
            normalized = manager._normalize_mcp_tool_result(ContentOnlyResult([], structured_content=payload))

        assert normalized == {"results": {"summary": "rendered", "artifacts": [{"mime": "image/png"}]}}
        assert "without a name" in caplog.text

    def test_normalize_object_fallback_does_not_copy_metadata_or_display_into_results(self):
        manager = MCPToolManager.__new__(MCPToolManager)
        small = {"answer": 42, "meta_data": {"took_ms": 3}, "display": {"open_canvas": False}}
        large = {"answer": 42, "meta_data": {"log": "x" * 5000}}

        small_normalized = manager._normalize_mcp_tool_result(ContentOnlyResult([], structured_content=small))
        large_normalized = manager._normalize_mcp_tool_result(ContentOnlyResult([], structured_content=large))

        assert small_normalized == {"results": {"answer": 42}, "meta_data": {"took_ms": 3}}
        assert large_normalized["meta_data_truncated"] is True

    def test_normalize_object_fallback_keeps_metadata_too_large_for_meta_data(self, caplog):
        manager = MCPToolManager.__new__(MCPToolManager)
        payload = {"answer": 42, "metadata": {"log": "x" * 5000}}

        with caplog.at_level("WARNING", logger="atlas.modules.mcp_tools.mcp_result_processor"):
            normalized = manager._normalize_mcp_tool_result(ContentOnlyResult([], structured_content=payload))

        assert normalized == {"results": payload, "meta_data_truncated": True}
        assert "keeping it in the results" in caplog.text

    def test_normalize_object_fallback_drops_oversized_metadata_when_the_answer_then_fits(self, caplog):
        manager = MCPToolManager.__new__(MCPToolManager)
        payload = {"metadata": {"log": "x" * 250_000}, "answer": 42}

        with caplog.at_level("WARNING", logger="atlas.modules.mcp_tools.mcp_result_processor"):
            normalized = manager._normalize_mcp_tool_result(ContentOnlyResult([], structured_content=payload))

        assert normalized["meta_data_truncated"] is True
        assert "results_truncated" not in normalized
        assert normalized["results"]["answer"] == 42
        assert normalized["results"]["metadata"].startswith("[omitted: too large")
        assert "leaving it out" in caplog.text

    def test_object_fallback_moves_oversized_metadata_last_when_the_answer_alone_is_too_large(self, monkeypatch):
        from atlas.modules.mcp_tools import mcp_result_processor

        monkeypatch.setattr(mcp_result_processor, "MAX_OBJECT_RESULT_CHARS", 1000)
        payload = {"metadata": {"log": "m" * 5000}, "answer": "a" * 1500}

        results, truncated = mcp_result_processor._object_fallback_results(payload, meta_data_kept=False)

        assert truncated is True
        assert results.startswith('{"answer": "aaa')
        assert "m" * 10 not in results

    def test_normalize_object_fallback_keeps_a_display_that_is_not_canvas_config(self):
        manager = MCPToolManager.__new__(MCPToolManager)
        payload = {"answer": 42, "display": "42 widgets"}

        normalized = manager._normalize_mcp_tool_result(ContentOnlyResult([], structured_content=payload))
        _, display_config, _ = manager._extract_v2_components(ContentOnlyResult([], structured_content=payload), "t")

        assert normalized == {"results": payload}
        assert display_config is None

    def test_normalize_object_fallback_survives_a_reference_cycle(self, caplog):
        manager = MCPToolManager.__new__(MCPToolManager)
        payload = {"id": "r1"}
        payload["self"] = payload

        with caplog.at_level("WARNING", logger="atlas.modules.mcp_tools.mcp_result_processor"):
            normalized = manager._normalize_mcp_tool_result(ContentOnlyResult([], structured_content=payload))

        assert isinstance(normalized["results"], str)
        assert "'id': 'r1'" in normalized["results"]
        assert "results_truncated" not in normalized
        assert "not JSON-serializable" in caplog.text
        json.dumps(normalized)

    def test_object_fallback_survives_non_string_keys(self):
        from atlas.modules.mcp_tools.mcp_result_processor import _object_fallback_results

        results, truncated = _object_fallback_results({"id": "r1", ("a", "b"): "x"})

        assert truncated is False
        assert isinstance(results, str)
        assert "('a', 'b'): 'x'" in results

    def test_normalize_object_fallback_survives_deep_nesting(self, caplog):
        manager = MCPToolManager.__new__(MCPToolManager)
        nested: dict = {}
        payload = {"id": "r1", "tree": nested}
        for _ in range(100_000):
            nested["child"] = {}
            nested = nested["child"]

        with caplog.at_level("WARNING", logger="atlas.modules.mcp_tools.mcp_result_processor"):
            normalized = manager._normalize_mcp_tool_result(ContentOnlyResult([], structured_content=payload))

        assert normalized["results"] == "<unserializable tool result: dict>"
        assert "sending a placeholder" in caplog.text

    def test_object_fallback_survives_a_value_whose_repr_raises(self, caplog):
        from atlas.modules.mcp_tools.mcp_result_processor import _object_fallback_results

        class Hostile:
            def __repr__(self):
                raise RuntimeError("no repr")

        with caplog.at_level("WARNING", logger="atlas.modules.mcp_tools.mcp_result_processor"):
            results, truncated = _object_fallback_results({"id": "r1", "handle": Hostile()})

        assert (results, truncated) == ("<unserializable tool result: dict>", False)
        assert "sending a placeholder" in caplog.text

    def test_object_fallback_truncates_an_unserializable_object_past_the_ceiling(self, monkeypatch):
        from atlas.modules.mcp_tools import mcp_result_processor

        monkeypatch.setattr(mcp_result_processor, "MAX_OBJECT_RESULT_CHARS", 100)
        results, truncated = mcp_result_processor._object_fallback_results({("k",): "x" * 500})

        assert truncated is True
        assert "[truncated: result was" in results
        assert len(results) < 200

    def test_normalize_object_fallback_truncates_past_the_ceiling(self, caplog, monkeypatch):
        from atlas.modules.mcp_tools import mcp_result_processor

        monkeypatch.setattr(mcp_result_processor, "MAX_OBJECT_RESULT_CHARS", 1000)
        manager = MCPToolManager.__new__(MCPToolManager)
        payload = {"id": "r1", "body": "x" * 5000}

        with caplog.at_level("WARNING", logger="atlas.modules.mcp_tools.mcp_result_processor"):
            normalized = manager._normalize_mcp_tool_result(ContentOnlyResult([], structured_content=payload))

        assert normalized["results_truncated"] is True
        assert normalized["results"].startswith(json.dumps(payload)[:1000])
        assert "[truncated: result was" in normalized["results"]
        assert len(normalized["results"]) < 1200
        assert "over the 1000 limit" in caplog.text

    def test_normalize_object_fallback_handles_a_value_that_is_not_json_serializable(self):
        class Opaque:
            def __str__(self):
                return "opaque-value"

        manager = MCPToolManager.__new__(MCPToolManager)
        payload = {"id": "r1", "handle": Opaque()}

        normalized = manager._normalize_mcp_tool_result(ContentOnlyResult([], structured_content=payload))

        assert normalized["results"]["id"] == "r1"
        # The tool message is built with default=str, as in mcp_execution.
        assert '"handle": "opaque-value"' in json.dumps(normalized, ensure_ascii=False, default=str)

    def test_normalize_describes_an_unextractable_result_without_its_image_data(self):
        manager = MCPToolManager.__new__(MCPToolManager)
        raw_result = ContentOnlyResult([TextBlock("see the plot"), ImageBlock()], structured_content=[1])

        normalized = manager._normalize_mcp_tool_result(raw_result)

        assert normalized == {"results": "see the plot\n[image content omitted: image/png]"}

    @pytest.mark.parametrize(
        "raw_result, described",
        [
            (ContentOnlyResult([SimpleNamespace(type="image", data=IMAGE_DATA, mime_type="image/png")]),
             "[image content omitted: image/png]"),
            (ContentOnlyResult([SimpleNamespace(type="image", data=IMAGE_DATA, mimeType=IMAGE_DATA + "\nmore")]),
             "[image content omitted]"),
            (ContentOnlyResult([SimpleNamespace(type="text", text={"not": "a string"})]),
             "[text content omitted]"),
            (ContentOnlyResult([]), "<ContentOnlyResult result with no readable content>"),
            (object(), "<object result with no readable content>"),
        ],
        ids=["mime_type", "unusual-mime", "non-string-text", "no-blocks", "no-content"],
    )
    def test_describe_without_payloads_names_blocks_and_never_copies_them(self, raw_result, described):
        assert _describe_without_payloads(raw_result) == described

    @pytest.mark.asyncio
    async def test_execute_tool_extracts_artifacts_from_structured_content(self):
        """Test execute_tool extracts artifacts when structured_content is present."""
        server_config = {
            "url": "http://localhost:8001/mcp",
            "transport": "http",
        }

        with patch('atlas.modules.mcp_tools.client.config_manager') as mock_config_manager:
            mock_config_manager.mcp_config.servers = {"test-server": Mock()}
            mock_config_manager.mcp_config.servers["test-server"].model_dump.return_value = server_config
            mock_config_manager.app_settings.mcp_call_timeout = 120

            manager = MCPToolManager()
            manager.servers_config = {"test-server": server_config}

            with patch('atlas.modules.mcp_tools.client.Client') as MockFastMCPClient:
                mock_client_instance = MockFastMCPClient.return_value
                mock_client_instance.__aenter__.return_value = mock_client_instance

                payload = self._create_screenshot_payload()
                mock_result = MockMCPResultWithStructuredContent(payload)
                mock_client_instance.call_tool = AsyncMock(return_value=mock_result)

                await manager.initialize_clients()

                tool_call = ToolCall(id="call_1", name="test-server_capture", arguments={})
                mock_tool = Mock()
                mock_tool.name = "capture"
                manager._tool_index = {
                    "test-server_capture": {
                        'server': 'test-server',
                        'tool': mock_tool
                    }
                }

                result = await manager.execute_tool(tool_call)

                assert result.success is True
                assert len(result.artifacts) == 1
                assert result.artifacts[0]["name"] == "screenshot.jpg"
                assert result.artifacts[0]["b64"] is not None
                assert result.display_config is not None
                assert result.display_config["open_canvas"] is True
                assert result.meta_data is not None
                assert result.meta_data["capture_time"] == "2024-01-15T10:30:00Z"

    @pytest.mark.asyncio
    async def test_execute_tool_extracts_artifacts_from_content_text_fallback(self):
        """Test execute_tool extracts artifacts when only content[0].text is available.

        This is the key fix: artifacts/display/meta_data should be extracted
        even when structured_content is not present in the MCP response.
        """
        server_config = {
            "url": "http://localhost:8001/mcp",
            "transport": "http",
        }

        with patch('atlas.modules.mcp_tools.client.config_manager') as mock_config_manager:
            mock_config_manager.mcp_config.servers = {"test-server": Mock()}
            mock_config_manager.mcp_config.servers["test-server"].model_dump.return_value = server_config
            mock_config_manager.app_settings.mcp_call_timeout = 120

            manager = MCPToolManager()
            manager.servers_config = {"test-server": server_config}

            with patch('atlas.modules.mcp_tools.client.Client') as MockFastMCPClient:
                mock_client_instance = MockFastMCPClient.return_value
                mock_client_instance.__aenter__.return_value = mock_client_instance

                payload = self._create_screenshot_payload()
                # Use result WITHOUT structured_content - only has data in content[0].text
                mock_result = MockMCPResultWithoutStructuredContent(payload)
                mock_client_instance.call_tool = AsyncMock(return_value=mock_result)

                await manager.initialize_clients()

                tool_call = ToolCall(id="call_1", name="test-server_capture", arguments={})
                mock_tool = Mock()
                mock_tool.name = "capture"
                manager._tool_index = {
                    "test-server_capture": {
                        'server': 'test-server',
                        'tool': mock_tool
                    }
                }

                result = await manager.execute_tool(tool_call)

                assert result.success is True
                # These assertions verify the fix - artifacts/display/metadata
                # should be extracted even without structured_content
                assert len(result.artifacts) == 1
                assert result.artifacts[0]["name"] == "screenshot.jpg"
                assert result.artifacts[0]["b64"] is not None
                assert result.display_config is not None
                assert result.display_config["open_canvas"] is True
                assert result.meta_data is not None
                assert result.meta_data["capture_time"] == "2024-01-15T10:30:00Z"

    @pytest.mark.asyncio
    async def test_execute_tool_handles_empty_content(self):
        """Test execute_tool handles result with no parseable content gracefully."""
        server_config = {
            "url": "http://localhost:8001/mcp",
            "transport": "http",
        }

        with patch('atlas.modules.mcp_tools.client.config_manager') as mock_config_manager:
            mock_config_manager.mcp_config.servers = {"test-server": Mock()}
            mock_config_manager.mcp_config.servers["test-server"].model_dump.return_value = server_config
            mock_config_manager.app_settings.mcp_call_timeout = 120

            manager = MCPToolManager()
            manager.servers_config = {"test-server": server_config}

            with patch('atlas.modules.mcp_tools.client.Client') as MockFastMCPClient:
                mock_client_instance = MockFastMCPClient.return_value
                mock_client_instance.__aenter__.return_value = mock_client_instance

                mock_client_instance.call_tool = AsyncMock(return_value=MockMCPResultPlainText())

                await manager.initialize_clients()

                tool_call = ToolCall(id="call_1", name="test-server_plain", arguments={})
                mock_tool = Mock()
                mock_tool.name = "plain"
                manager._tool_index = {
                    "test-server_plain": {
                        'server': 'test-server',
                        'tool': mock_tool
                    }
                }

                result = await manager.execute_tool(tool_call)

                # Should succeed but with no artifacts/display/metadata
                assert result.success is True
                assert result.artifacts == []
                assert result.display_config is None
                assert result.meta_data is None

    @pytest.mark.asyncio
    async def test_execute_tool_handles_malformed_json_in_content(self):
        """Test execute_tool handles malformed JSON in content[0].text gracefully."""
        server_config = {
            "url": "http://localhost:8001/mcp",
            "transport": "http",
        }

        with patch('atlas.modules.mcp_tools.client.config_manager') as mock_config_manager:
            mock_config_manager.mcp_config.servers = {"test-server": Mock()}
            mock_config_manager.mcp_config.servers["test-server"].model_dump.return_value = server_config
            mock_config_manager.app_settings.mcp_call_timeout = 120

            manager = MCPToolManager()
            manager.servers_config = {"test-server": server_config}

            with patch('atlas.modules.mcp_tools.client.Client') as MockFastMCPClient:
                mock_client_instance = MockFastMCPClient.return_value
                mock_client_instance.__aenter__.return_value = mock_client_instance

                mock_client_instance.call_tool = AsyncMock(return_value=MockMCPResultMalformedJson())

                await manager.initialize_clients()

                tool_call = ToolCall(id="call_1", name="test-server_malformed", arguments={})
                mock_tool = Mock()
                mock_tool.name = "malformed"
                manager._tool_index = {
                    "test-server_malformed": {
                        'server': 'test-server',
                        'tool': mock_tool
                    }
                }

                result = await manager.execute_tool(tool_call)

                # Should still succeed but with no extracted artifacts
                assert result.success is True
                assert result.artifacts == []
                assert result.display_config is None
                assert result.meta_data is None

    @pytest.mark.asyncio
    async def test_execute_tool_serializes_root_data_object(self):
        """execute_tool must serialize a "Root" validated-data object.

        FastMCP 3.x validates object structuredContent client-side into a
        pydantic model/dataclass named "Root" (title pruned from the output
        schema). Without coercion this raised
        "Object of type Root is not JSON serializable" at the json.dumps step
        and failed the whole tool call. The result content must now be valid
        JSON carrying the object's fields.
        """
        server_config = {
            "url": "http://localhost:8001/mcp",
            "transport": "http",
        }

        class RootDoc(BaseModel):
            query: str
            answers: list

        with patch('atlas.modules.mcp_tools.client.config_manager') as mock_config_manager:
            mock_config_manager.mcp_config.servers = {"test-server": Mock()}
            mock_config_manager.mcp_config.servers["test-server"].model_dump.return_value = server_config
            mock_config_manager.app_settings.mcp_call_timeout = 120

            manager = MCPToolManager()
            manager.servers_config = {"test-server": server_config}

            with patch('atlas.modules.mcp_tools.client.Client') as MockFastMCPClient:
                mock_client_instance = MockFastMCPClient.return_value
                mock_client_instance.__aenter__.return_value = mock_client_instance

                root_obj = RootDoc(query="hello", answers=["a1", "a2"])
                mock_result = MockMCPResultWithRootData(root_obj)
                mock_client_instance.call_tool = AsyncMock(return_value=mock_result)

                await manager.initialize_clients()

                tool_call = ToolCall(id="call_1", name="test-server_query", arguments={})
                mock_tool = Mock()
                mock_tool.name = "query"
                manager._tool_index = {
                    "test-server_query": {
                        'server': 'test-server',
                        'tool': mock_tool
                    }
                }

                result = await manager.execute_tool(tool_call)

                assert result.success is True
                decoded = json.loads(result.content)
                assert decoded["results"]["query"] == "hello"
                assert decoded["results"]["answers"] == ["a1", "a2"]


class TestSessionTerminatedEviction:
    """Tests for execute_tool's session eviction on 'session terminated' errors."""

    @pytest.mark.asyncio
    async def test_execute_tool_evicts_session_on_session_terminated_error(self):
        """execute_tool should call session_manager.release when call_tool raises
        a 'Session terminated' exception with a known conversation_id."""
        server_config = {
            "url": "http://localhost:8001/mcp",
            "transport": "http",
        }

        with patch('atlas.modules.mcp_tools.client.config_manager') as mock_config_manager:
            mock_config_manager.mcp_config.servers = {"test-server": Mock()}
            mock_config_manager.mcp_config.servers["test-server"].model_dump.return_value = server_config
            mock_config_manager.app_settings.mcp_call_timeout = 120

            manager = MCPToolManager()
            manager.servers_config = {"test-server": server_config}

            with patch('atlas.modules.mcp_tools.client.Client') as MockFastMCPClient:
                mock_client_instance = MockFastMCPClient.return_value
                mock_client_instance.__aenter__.return_value = mock_client_instance
                mock_client_instance.is_connected = MagicMock(return_value=True)
                mock_client_instance.call_tool = AsyncMock(
                    side_effect=Exception("Session terminated")
                )

                await manager.initialize_clients()

                tool_call = ToolCall(id="call_1", name="test-server_get_state", arguments={})
                mock_tool = Mock()
                mock_tool.name = "get_state"
                manager._tool_index = {
                    "test-server_get_state": {
                        'server': 'test-server',
                        'tool': mock_tool
                    }
                }

                release_mock = AsyncMock()
                manager._session_manager.release = release_mock

                result = await manager.execute_tool(
                    tool_call,
                    context={
                        "conversation_id": "conv-abc",
                        "user_email": "test@example.com",
                        "update_callback": None,
                    }
                )

                assert result.success is False
                assert "Session terminated" in result.error
                release_mock.assert_awaited_once_with(
                    "conv-abc", "test-server", user_email="test@example.com"
                )

    @pytest.mark.asyncio
    async def test_execute_tool_evicts_session_on_wrapped_session_terminated_error(self):
        """execute_tool should evict when the session-terminated error is wrapped
        in an outer exception (FastMCP may wrap before re-raising)."""
        server_config = {
            "url": "http://localhost:8001/mcp",
            "transport": "http",
        }

        with patch('atlas.modules.mcp_tools.client.config_manager') as mock_config_manager:
            mock_config_manager.mcp_config.servers = {"test-server": Mock()}
            mock_config_manager.mcp_config.servers["test-server"].model_dump.return_value = server_config
            mock_config_manager.app_settings.mcp_call_timeout = 120

            manager = MCPToolManager()
            manager.servers_config = {"test-server": server_config}

            with patch('atlas.modules.mcp_tools.client.Client') as MockFastMCPClient:
                mock_client_instance = MockFastMCPClient.return_value
                mock_client_instance.__aenter__.return_value = mock_client_instance
                mock_client_instance.is_connected = MagicMock(return_value=True)

                # Simulate FastMCP wrapping: outer message is generic, inner cause
                # carries the real "session terminated" text.
                inner = Exception("Session terminated by server")
                outer = Exception("MCP call failed")
                outer.__cause__ = inner
                mock_client_instance.call_tool = AsyncMock(side_effect=outer)

                await manager.initialize_clients()

                tool_call = ToolCall(id="call_2", name="test-server_get_state", arguments={})
                mock_tool = Mock()
                mock_tool.name = "get_state"
                manager._tool_index = {
                    "test-server_get_state": {
                        'server': 'test-server',
                        'tool': mock_tool
                    }
                }

                release_mock = AsyncMock()
                manager._session_manager.release = release_mock

                result = await manager.execute_tool(
                    tool_call,
                    context={
                        "conversation_id": "conv-xyz",
                        "user_email": "test@example.com",
                        "update_callback": None,
                    }
                )

                assert result.success is False
                release_mock.assert_awaited_once_with(
                    "conv-xyz", "test-server", user_email="test@example.com"
                )

    @pytest.mark.asyncio
    async def test_execute_tool_does_not_evict_session_on_unrelated_error(self):
        """execute_tool should NOT call release for errors unrelated to session termination."""
        server_config = {
            "url": "http://localhost:8001/mcp",
            "transport": "http",
        }

        with patch('atlas.modules.mcp_tools.client.config_manager') as mock_config_manager:
            mock_config_manager.mcp_config.servers = {"test-server": Mock()}
            mock_config_manager.mcp_config.servers["test-server"].model_dump.return_value = server_config
            mock_config_manager.app_settings.mcp_call_timeout = 120

            manager = MCPToolManager()
            manager.servers_config = {"test-server": server_config}

            with patch('atlas.modules.mcp_tools.client.Client') as MockFastMCPClient:
                mock_client_instance = MockFastMCPClient.return_value
                mock_client_instance.__aenter__.return_value = mock_client_instance
                mock_client_instance.is_connected = MagicMock(return_value=True)
                mock_client_instance.call_tool = AsyncMock(
                    side_effect=ValueError("Tool argument validation failed")
                )

                await manager.initialize_clients()

                tool_call = ToolCall(id="call_3", name="test-server_get_state", arguments={})
                mock_tool = Mock()
                mock_tool.name = "get_state"
                manager._tool_index = {
                    "test-server_get_state": {
                        'server': 'test-server',
                        'tool': mock_tool
                    }
                }

                release_mock = AsyncMock()
                manager._session_manager.release = release_mock

                result = await manager.execute_tool(
                    tool_call,
                    context={
                        "conversation_id": "conv-def",
                        "user_email": "test@example.com",
                        "update_callback": None,
                    }
                )

                assert result.success is False
                release_mock.assert_not_awaited()
