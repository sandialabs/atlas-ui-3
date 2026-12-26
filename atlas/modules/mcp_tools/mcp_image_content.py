"""Turn the image blocks of an MCP tool result into canvas artifacts.

A tool that returns FastMCP's ``Image`` (alone, in a list, or inside a
``ToolResult``) arrives here as one MCP ``ImageContent`` block per image. The
block carries only base64 data and the MIME type the server declared, so the
file name and the real type have to be worked out on this side.
"""
import base64
import hashlib
import logging
import re
from typing import Any, Dict, List, NamedTuple, Optional

from atlas.domain.messages.models import MAX_TOOL_ARTIFACTS

logger = logging.getLogger(__name__)

# Types the canvas can display, with the extension its viewer lookup expects.
IMAGE_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpeg",
    "image/gif": "gif",
    "image/svg+xml": "svg",
    "image/webp": "webp",
    "image/bmp": "bmp",
}

# Non-standard names that FastMCP 3 servers send for format="jpg" and "svg".
_MIME_ALIASES = {"image/jpg": "image/jpeg", "image/svg": "image/svg+xml"}

_SUPPORTED_LABEL = "PNG, JPEG, GIF, WebP, BMP or SVG"


class ImageBlocks(NamedTuple):
    """Image artifacts of a tool result, and why any other image was left out.

    ``over_limit`` counts the images past the per-call file limit. They are
    also named in ``skipped``, as one reason.
    """

    artifacts: List[Dict[str, Any]]
    skipped: List[str]
    over_limit: int = 0


def short_label(value: Any) -> Optional[str]:
    """A server sets these labels, so only a short plain one reaches the model."""
    return value if isinstance(value, str) and re.fullmatch(r"[\w.+/-]{1,64}", value) else None


def _sniff_image_mime(raw: bytes, declared: str) -> Optional[str]:
    """Return the raster type the bytes themselves declare, if recognized."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    # "BM" alone is too short to trust unless the server also says BMP; the
    # four reserved bytes are normally zero.
    if raw.startswith(b"BM") and (declared == "image/bmp" or raw[6:10] == b"\x00\x00\x00\x00"):
        return "image/bmp"
    return None


def _resolve_mime(declared: str, raw: bytes) -> Optional[str]:
    """Return the displayable type of an image block, or None.

    The bytes win over the declared type. FastMCP labels ``Image(data=...)``
    as PNG when no ``format`` is given and ``Image(path=...)`` as
    ``application/octet-stream`` when the extension is unknown, and model
    providers reject an image whose label does not match its bytes. So a
    raster label counts only when the bytes carry a known signature. SVG is
    text without one, and is taken at its word.
    """
    declared = declared.split(";", 1)[0].strip().lower()
    if not declared.startswith("image/") and declared != "application/octet-stream":
        return None
    sniffed = _sniff_image_mime(raw, declared)
    if sniffed:
        return sniffed
    return "image/svg+xml" if _MIME_ALIASES.get(declared, declared) == "image/svg+xml" else None


def extract_image_blocks(raw_result: Any, tool_name: str = "", limit: int = MAX_TOOL_ARTIFACTS) -> ImageBlocks:
    """Convert the image blocks of ``raw_result.content`` into artifacts.

    A block that cannot be displayed is skipped with a reason that is safe to
    show the model; it never fails the tool call. At most ``limit`` images are
    returned, so that everything named to the model is also saved.
    """
    artifacts: List[Dict[str, Any]] = []
    skipped: List[str] = []
    over_limit = 0
    contents = getattr(raw_result, "content", None)
    for item in contents if isinstance(contents, (list, tuple)) else ():
        if getattr(item, "type", None) != "image":
            continue
        if len(artifacts) >= limit:
            over_limit += 1
            continue
        data = getattr(item, "data", None)
        declared = getattr(item, "mime_type", None)
        if not data or not isinstance(declared, str) or not declared:
            skipped.append("image block without data or MIME type")
            continue
        try:
            raw = base64.b64decode(data, validate=True)
        except Exception:
            skipped.append("image block with invalid base64 data")
            continue
        mime = _resolve_mime(declared, raw)
        if mime is None:
            skipped.append(
                f"image data declared as {short_label(declared) or 'an unknown type'} "
                f"is not a supported image; return {_SUPPORTED_LABEL}, with format=\"svg\" for SVG"
            )
            continue

        # The digest keeps names distinct across calls: session files are keyed
        # by name, so a fixed name would let each call replace the last image.
        digest = hashlib.sha256(raw).hexdigest()[:8]
        artifacts.append({
            "name": f"mcp_image_{len(artifacts)}_{digest}.{IMAGE_EXTENSIONS[mime]}",
            "b64": data,
            "mime": mime,
            "viewer": "image",
            "description": f"Image returned by {tool_name}",
        })
    if over_limit:
        skipped.append(
            f"{over_limit} more image{'' if over_limit == 1 else 's'} not saved: "
            f"at most {MAX_TOOL_ARTIFACTS} files are kept per tool call"
        )
    return ImageBlocks(artifacts, skipped, over_limit)


def describe_images(images: ImageBlocks) -> str:
    """Describe a result's images in one line, for a result with no other text.

    Empty when the result had no image blocks.
    """
    count = len(images.artifacts)
    if count:
        names = ", ".join(artifact["name"] for artifact in images.artifacts)
        more = f" ({images.over_limit} more not saved)" if images.over_limit else ""
        return f"Returned {count} image{'' if count == 1 else 's'}: {names}{more}"
    return "No returned image could be used; see skipped_images for the reason." if images.skipped else ""
