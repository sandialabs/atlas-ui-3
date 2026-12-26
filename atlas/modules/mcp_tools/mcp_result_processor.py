"""Tool-result normalization and artifact extraction for MCPToolManager.

Turns a FastMCP CallToolResult (or dict) into our result contract and pulls
out v2 artifacts / display config / image content. No base64 payloads are
inlined into the textual result to avoid prompt bloat.
"""
import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from atlas.domain.messages.models import MAX_TOOL_ARTIFACTS
from atlas.modules.mcp_tools.mcp_image_content import (
    ImageBlocks,
    describe_images,
    extract_image_blocks,
    short_label,
)

logger = logging.getLogger(__name__)

# Contract keys that tell Atlas what to do with a result, not what it found.
_NON_RESULT_KEYS = frozenset({
    "artifacts", "display", "meta_data", "meta-data", "metadata",
    "returned_file_names", "returned_file_contents",
})


def _to_jsonable(value: Any) -> Any:
    """Coerce a structured-content value to plain JSON-serializable Python.

    FastMCP validates a tool result's structuredContent against the tool's
    auto-generated output_schema on the client side. For object schemas the
    validator builds a pydantic model / dataclass (named "Root" when the schema
    has no title), so ``CallToolResult.data`` can be a model instance rather
    than a plain dict. ``json.dumps`` cannot serialize such instances, so they
    are normalized here. Primitives and plain containers pass through; any
    conversion failure falls back to the original value so a caller can still
    stringify it via ``default=str``.
    """
    if value is None:
        return value
    try:
        from pydantic_core import to_jsonable_python
    except Exception:  # pragma: no cover - pydantic_core is always installed
        return value
    try:
        return to_jsonable_python(value)
    except Exception:
        return value


def _describe_without_payloads(raw_result: Any) -> str:
    """Describe a result nothing could be extracted from, without its data.

    ``str(raw_result)`` would carry the base64 of every image block into the
    text sent to the model.
    """
    parts = []
    contents = getattr(raw_result, "content", None)
    for item in contents if isinstance(contents, (list, tuple)) else ():
        kind = getattr(item, "type", None)
        text = getattr(item, "text", None)
        if kind == "text" and isinstance(text, str):
            parts.append(text)
            continue
        mime_type = short_label(getattr(item, "mimeType", None)) or short_label(getattr(item, "mime_type", None))
        parts.append(f"[{short_label(kind) or 'unknown'} content omitted{f': {mime_type}' if mime_type else ''}]")
    return "\n".join(parts) or f"<{type(raw_result).__name__} result with no readable content>"


def _content_text(raw_result: Any) -> str:
    """Join the text blocks of a result."""
    contents = getattr(raw_result, "content", None)
    parts = []
    for item in contents if isinstance(contents, (list, tuple)) else ():
        text = getattr(item, "text", None)
        if getattr(item, "type", None) == "text" and text:
            parts.append(text)
    return "\n".join(parts)


def _has_result_data(structured: Dict[str, Any]) -> bool:
    """Whether structured content holds anything for the model to read."""
    return any(
        value not in (None, "", {}, []) if key in ("results", "result") else key not in _NON_RESULT_KEYS
        for key, value in structured.items()
    )


class ResultProcessorMixin:
    """Normalize MCP tool results and extract v2 artifact components."""

    def _normalize_mcp_tool_result(
        self, raw_result: Any, images: Optional[ImageBlocks] = None
    ) -> Dict[str, Any]:
        """Normalize a FastMCP CallToolResult (or similar object) into our contract.

        Returns a dict shaped like:
        {
          "results": <payload or string>,
          "meta_data": {...optional...},
          "returned_file_names": [...optional...],
          "returned_file_count": N (if file contents present),
          "skipped_images": [...reasons, if an image could not be used...]
        }

        Notes:
        - We never inline base64 file contents here to avoid prompt bloat.
        - Handles legacy key forms (result, meta-data, metadata).
        - Falls back to the text blocks, with other blocks named but not
          included, if structured extraction fails.
        - ``images`` is what ``_extract_components`` found in the same result;
          pass it to avoid decoding every image a second time.
        """
        if images is None:
            images = self._extract_components(raw_result, "")[3]
        normalized: Dict[str, Any] = {}
        structured: Dict[str, Any] = {}

        # Attempt extraction in priority order
        try:
            if hasattr(raw_result, "data") and raw_result.data:  # type: ignore[attr-defined]
                # FastMCP validated/deserialized structured content (highest fidelity).
                # For object output schemas this is a pydantic model/dataclass instance
                # (named "Root" when the schema has no title), so coerce it to plain
                # JSON-able Python before the dict checks below.
                data_value = _to_jsonable(raw_result.data)  # type: ignore[attr-defined]
                structured = data_value if isinstance(data_value, dict) else {"results": data_value}
            elif hasattr(raw_result, "structured_content") and raw_result.structured_content:  # type: ignore[attr-defined]
                structured = _to_jsonable(raw_result.structured_content)  # type: ignore[attr-defined]
            else:
                # Fallback: use the text blocks of the content array
                combined_text = _content_text(raw_result)
                # Try to parse as JSON if it looks like JSON
                if combined_text.strip().startswith(("{", "[")):
                    try:
                        logger.info("MCP tool result normalization: using content text JSON fallback for structured extraction")
                        parsed = json.loads(combined_text)
                        if isinstance(parsed, dict):
                            structured = parsed
                        else:
                            # A list has no contract keys to read below: it is the result.
                            normalized["results"] = parsed
                    except Exception:  # pragma: no cover - defensive
                        # Not valid JSON, use as plain text result
                        structured = {"results": combined_text}
                elif combined_text:
                    # Plain text - use as results directly
                    structured = {"results": combined_text}
        except Exception as parse_err:  # pragma: no cover - defensive
            logger.debug(f"Non-fatal parse issue extracting structured tool result: {parse_err}")

        if isinstance(structured, dict):
            # Support both correct and legacy key forms
            results_payload = structured.get("results") or structured.get("result")
            meta_payload = (
                structured.get("meta_data")
                or structured.get("meta-data")
                or structured.get("metadata")
            )
            returned_file_names = structured.get("returned_file_names")
            returned_file_contents = structured.get("returned_file_contents")

            if results_payload is not None:
                normalized["results"] = results_payload
            if meta_payload is not None:
                try:
                    # Heuristic to prevent very large meta blobs
                    if len(json.dumps(meta_payload)) < 4000:
                        normalized["meta_data"] = meta_payload
                    else:
                        normalized["meta_data_truncated"] = True
                except Exception:  # pragma: no cover
                    normalized["meta_data_parse_error"] = True
            if returned_file_names:
                normalized["returned_file_names"] = returned_file_names
            if returned_file_contents:
                normalized["returned_file_count"] = (
                    len(returned_file_contents) if isinstance(returned_file_contents, (list, tuple)) else 1
                )

            # Without data, the images are the result. {} or bare display hints
            # would read as "nothing came back".
            if "results" not in normalized and not _has_result_data(structured):
                image_text = describe_images(images)
                if image_text:
                    caption = _content_text(raw_result)
                    # Servers may repeat the structured content as JSON text; that is no caption.
                    is_caption = caption and not caption.lstrip().startswith("{")
                    normalized["results"] = caption if is_caption else image_text

            # Phase 5 fallback: if no explicit results key, treat *entire* structured dict (minus large/base64 fields) as results
            if "results" not in normalized:
                # Prune potentially huge / sensitive keys before fallback
                prune_keys = {"returned_file_contents"}
                pruned = {k: v for k, v in structured.items() if k not in prune_keys}
                try:
                    serialized = json.dumps(pruned)
                    if len(serialized) <= 8000:  # size guard
                        normalized["results"] = pruned
                    else:
                        normalized["results_summary"] = {
                            "keys": list(pruned.keys()),
                            "omitted_due_to_size": len(serialized)
                        }
                except Exception:  # pragma: no cover
                    # Fallback to string repr if serialization fails
                    normalized.setdefault("results", str(pruned))

        if not normalized:
            normalized = {"results": _describe_without_payloads(raw_result)}

        if images.skipped:
            normalized["skipped_images"] = images.skipped
        return normalized

    def _extract_v2_components(self, raw_result: Any, tool_name: str):
        """Extract v2 MCP components (artifacts, display config, metadata).

        Supports dict or FastMCP result objects and converts inline
        ImageContent blocks into image artifacts. Returns a 3-tuple of
        ``(artifacts, display_config, meta_data)``.
        """
        return self._extract_components(raw_result, tool_name)[:3]

    def _extract_components(
        self, raw_result: Any, tool_name: str
    ) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]], Optional[Dict[str, Any]], ImageBlocks]:
        """``_extract_v2_components`` plus the image blocks it decoded."""
        images = ImageBlocks([], [])
        artifacts: List[Dict[str, Any]] = []
        display_config: Optional[Dict[str, Any]] = None
        meta_data: Optional[Dict[str, Any]] = None

        try:
            if isinstance(raw_result, dict):
                structured = raw_result
            else:
                structured = {}
                if hasattr(raw_result, "data") and raw_result.data:  # type: ignore[attr-defined]
                    dt = _to_jsonable(raw_result.data)  # type: ignore[attr-defined]
                    if isinstance(dt, dict):
                        structured = dt
                elif hasattr(raw_result, "structured_content") and raw_result.structured_content:  # type: ignore[attr-defined]
                    sc = _to_jsonable(raw_result.structured_content)  # type: ignore[attr-defined]
                    if isinstance(sc, dict):
                        structured = sc
                else:
                    # Fallback: parse first textual content if JSON-like
                    # This handles MCP responses that return data only in content[0].text
                    if hasattr(raw_result, "content"):
                        contents = getattr(raw_result, "content")
                        if contents and len(contents) > 0 and hasattr(contents[0], "text"):
                            first_text = getattr(contents[0], "text")
                            if isinstance(first_text, str) and first_text.strip().startswith("{"):
                                try:
                                    structured = json.loads(first_text)
                                except Exception:
                                    # Not JSON-shaped after all; leave
                                    # structured empty and fall through.
                                    pass

            if isinstance(structured, dict) and structured:
                # Extract artifacts
                raw_artifacts = structured.get("artifacts")
                if isinstance(raw_artifacts, list):
                    for art in raw_artifacts:
                        if isinstance(art, dict):
                            name = art.get("name")
                            b64 = art.get("b64")
                            if name and b64:
                                artifacts.append(art)

                # Extract display
                disp = structured.get("display")
                if isinstance(disp, dict):
                    display_config = disp

                # Extract metadata
                md = structured.get("meta_data")
                if isinstance(md, dict):
                    meta_data = md

            # Artifacts the server named itself come first and share the limit.
            images = extract_image_blocks(raw_result, tool_name, max(0, MAX_TOOL_ARTIFACTS - len(artifacts)))
            for reason in images.skipped:
                logger.warning("Skipping image returned by a tool: %s", reason)
            artifacts.extend(images.artifacts)
            if images.artifacts and not display_config:
                # Returning an image is enough to show it; no display hint needed.
                display_config = {"primary_file": images.artifacts[0]["name"], "open_canvas": True}
        except Exception:
            logger.warning("Error extracting v2 MCP components from tool result", exc_info=True)

        return artifacts, display_config, meta_data, images
