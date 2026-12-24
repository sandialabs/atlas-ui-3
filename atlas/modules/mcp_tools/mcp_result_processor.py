"""Tool-result normalization and artifact extraction for MCPToolManager.

Turns a FastMCP CallToolResult (or dict) into our result contract and pulls
out v2 artifacts / display config / image content. Base64 in the known
payload fields (``returned_file_contents``, ``artifacts[].b64``, image
content blocks) is left out of the textual result to avoid prompt bloat;
base64 under other keys of a tool's own object is not detected.
"""
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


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


def _short_label(value: Any) -> Optional[str]:
    """A server sets these labels, so only a short plain one reaches the model."""
    return value if isinstance(value, str) and re.fullmatch(r"[\w.+/-]{1,64}", value) else None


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
        mime_type = _short_label(getattr(item, "mimeType", None)) or _short_label(getattr(item, "mime_type", None))
        parts.append(f"[{_short_label(kind) or 'unknown'} content omitted{f': {mime_type}' if mime_type else ''}]")
    return "\n".join(parts) or f"<{type(raw_result).__name__} result with no readable content>"


# Ceiling for a structured result that has no ``results`` key and is sent
# to the model whole. Generous on purpose: it only stops a pathological
# object from swamping the model request.
MAX_OBJECT_RESULT_CHARS = 200_000

_META_KEYS = ("meta_data", "meta-data", "metadata")


def _object_fallback_results(structured: Dict[str, Any], meta_data_kept: bool = True) -> Tuple[Any, bool]:
    """The model-facing results for a structured dict without a ``results`` key.

    Returns ``(results, truncated)``. Leaves out what reaches the user another
    way: ``returned_file_contents`` and the ``b64`` bytes of ``artifacts``
    entries (canvas, via _extract_v2_components), a dict ``display`` (canvas
    config) and the metadata key when ``meta_data_kept`` says its value is in
    the normalized ``meta_data``. A metadata value that was too large to keep
    there, or a non-dict ``display``, stays in the results; if that metadata
    pushes the object over MAX_OBJECT_RESULT_CHARS it is replaced by a notice
    when the rest then fits, and otherwise moved last so the answer is cut
    after it. The rest is the tool's answer and is kept whole up to
    MAX_OBJECT_RESULT_CHARS; past that it is cut, with a notice, to a string.
    """
    meta_key = next((k for k in _META_KEYS if structured.get(k)), None)
    prune_keys = {"returned_file_contents"}
    if isinstance(structured.get("display"), dict):
        prune_keys.add("display")
    if meta_key is not None:
        if meta_data_kept:
            prune_keys.add(meta_key)
        else:
            logger.warning(
                "MCP tool result: %r was too large or unreadable for meta_data; keeping it in the results",
                meta_key,
            )
    pruned = {k: v for k, v in structured.items() if k not in prune_keys}

    if isinstance(pruned.get("artifacts"), list):
        stripped = 0
        kept_artifacts = []
        for art in pruned["artifacts"]:
            if isinstance(art, dict) and "b64" in art:
                stripped += 1
                if not (art.get("name") and art.get("b64")):
                    logger.warning(
                        "MCP tool result: artifact entry without a name or data; its b64 is left out of the "
                        "model input and it is not shown on the canvas"
                    )
                art = {k: v for k, v in art.items() if k != "b64"}
            kept_artifacts.append(art)
        pruned["artifacts"] = kept_artifacts
        if stripped:
            logger.debug("MCP tool result: left b64 out of %d artifact entr%s", stripped, "y" if stripped == 1 else "ies")

    serialized, as_text = _serialize_for_model(pruned)
    if len(serialized) > MAX_OBJECT_RESULT_CHARS and meta_key is not None and meta_key in pruned:
        # The metadata kept above would eat the truncation budget ahead of
        # the tool's answer. Drop it with a notice when the rest then fits;
        # otherwise move it last so the answer is cut after it, not before.
        rest = {k: v for k, v in pruned.items() if k != meta_key}
        rest[meta_key] = f"[omitted: too large to include within the {MAX_OBJECT_RESULT_CHARS}-character result limit]"
        if len(_serialize_for_model(rest)[0]) <= MAX_OBJECT_RESULT_CHARS:
            logger.warning("MCP tool result: %r would push the object over the limit; leaving it out", meta_key)
        else:
            rest[meta_key] = pruned[meta_key]
        pruned = rest
        serialized, as_text = _serialize_for_model(pruned)

    if len(serialized) <= MAX_OBJECT_RESULT_CHARS:
        return (serialized if as_text else pruned), False
    logger.warning(
        "MCP tool result object is %d characters, over the %d limit; truncating it for the model",
        len(serialized),
        MAX_OBJECT_RESULT_CHARS,
    )
    return (
        serialized[:MAX_OBJECT_RESULT_CHARS]
        + f"\n[truncated: result was {len(serialized)} characters, first {MAX_OBJECT_RESULT_CHARS} shown]"
    ), True


def _serialize_for_model(obj: Any) -> Tuple[str, bool]:
    """``(text, as_text)`` for the size check; never raises.

    ``as_text`` is True when ``obj`` could not be sent as JSON (non-string
    keys, a reference cycle, deep nesting, a value whose ``__str__`` raises)
    and the model gets its ``str()`` form, or a fixed placeholder if that
    fails too.
    """
    try:
        return json.dumps(obj, ensure_ascii=False, default=str), False
    except Exception as err:
        logger.warning("MCP tool result object is not JSON-serializable (%s); sending its text form", type(err).__name__)
    try:
        return str(obj), True
    except Exception as err:
        logger.warning("MCP tool result object has no usable text form (%s); sending a placeholder", type(err).__name__)
        return f"<unserializable tool result: {type(obj).__name__}>", True


class ResultProcessorMixin:
    """Normalize MCP tool results and extract v2 artifact components."""

    def _normalize_mcp_tool_result(self, raw_result: Any) -> Dict[str, Any]:
        """Normalize a FastMCP CallToolResult (or similar object) into our contract.

        Returns a dict shaped like:
        {
          "results": <payload or string>,
          "meta_data": {...optional...},
          "returned_file_names": [...optional...],
          "returned_file_count": N (if file contents present)
        }

        Notes:
        - Base64 in ``returned_file_contents`` and ``artifacts[].b64`` is
          left out of the results to avoid prompt bloat. Base64 under other
          keys of a tool's own object is passed through (up to
          MAX_OBJECT_RESULT_CHARS) and is not detected.
        - Handles legacy key forms (result, meta-data, metadata).
        - Falls back to the text blocks, with other blocks named but not
          included, if structured extraction fails.
        """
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
                # Fallback: extract text content from content array
                if hasattr(raw_result, "content"):
                    contents = getattr(raw_result, "content")
                    if contents:
                        # Collect all text from TextContent items
                        text_parts = []
                        for item in contents:
                            if hasattr(item, "type") and getattr(item, "type") == "text":
                                text = getattr(item, "text", None)
                                if text:
                                    text_parts.append(text)

                        if text_parts:
                            combined_text = "\n".join(text_parts)
                            # Try to parse as JSON if it looks like JSON
                            if combined_text.strip().startswith(("{", "[")):
                                try:
                                    logger.info("MCP tool result normalization: using content text JSON fallback for structured extraction")
                                    parsed = json.loads(combined_text)
                                    if not isinstance(parsed, dict):
                                        # A list would fail the dict check below and nothing would be extracted.
                                        return {"results": parsed}
                                    structured = parsed
                                except Exception:  # pragma: no cover - defensive
                                    # Not valid JSON, use as plain text result
                                    structured = {"results": combined_text}
                            else:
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

            # Phase 5 fallback: if no explicit results key, treat the structured
            # dict as the results, minus the payloads and fields handled elsewhere.
            if "results" not in normalized:
                normalized["results"], truncated = _object_fallback_results(
                    structured, meta_data_kept="meta_data" in normalized
                )
                if truncated:
                    normalized["results_truncated"] = True

        if not normalized:
            normalized = {"results": _describe_without_payloads(raw_result)}
        return normalized

    def _extract_v2_components(self, raw_result: Any, tool_name: str):
        """Extract v2 MCP components (artifacts, display config, metadata).

        Supports dict or FastMCP result objects and converts inline
        ImageContent blocks into image artifacts. Returns a 3-tuple of
        ``(artifacts, display_config, meta_data)``.
        """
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

            # Extract ImageContent from the content array
            # Allowlist of safe image MIME types
            ALLOWED_IMAGE_MIMES = {
                "image/png", "image/jpeg", "image/gif",
                "image/svg+xml", "image/webp", "image/bmp"
            }

            if hasattr(raw_result, "content"):
                contents = getattr(raw_result, "content")
                if isinstance(contents, list):
                    image_counter = 0
                    for item in contents:
                        # Check if this is an ImageContent object
                        if hasattr(item, "type") and getattr(item, "type") == "image":
                            data = getattr(item, "data", None)
                            mime_type = getattr(item, "mime_type", None)

                            # Validate mime type against allowlist
                            if mime_type and mime_type not in ALLOWED_IMAGE_MIMES:
                                logger.warning(
                                    f"Skipping ImageContent with unsupported mime type: {mime_type}"
                                )
                                continue

                            # Validate base64 data
                            if data:
                                try:
                                    import base64
                                    base64.b64decode(data, validate=True)
                                except Exception:
                                    logger.warning(
                                        "Skipping ImageContent with invalid base64 data"
                                    )
                                    continue

                            if data and mime_type:
                                # Generate a filename based on image counter and mime type
                                # Use mcp_image_ prefix to avoid collisions with structured artifacts
                                ext = mime_type.split("/")[-1] if "/" in mime_type else "bin"
                                filename = f"mcp_image_{image_counter}.{ext}"

                                # Create artifact in the expected format
                                artifact = {
                                    "name": filename,
                                    "b64": data,
                                    "mime": mime_type,
                                    "viewer": "image",
                                    "description": f"Image returned by {tool_name}"
                                }
                                artifacts.append(artifact)
                                logger.debug(f"Extracted ImageContent as artifact: {filename} ({mime_type})")

                                # If no display config exists and this is the first image, auto-open canvas
                                if not display_config and image_counter == 0:
                                    display_config = {
                                        "primary_file": filename,
                                        "open_canvas": True
                                    }

                                image_counter += 1
        except Exception:
            logger.warning("Error extracting v2 MCP components from tool result", exc_info=True)

        return artifacts, display_config, meta_data
