"""
MCP server that demonstrates returning images with FastMCP's Image type.

Return an Image, or a list containing Images, and Atlas shows the pictures in
the canvas and passes them to vision-capable models. No base64 handling,
artifact dictionaries or display hints are needed.
"""

from io import BytesIO
from pathlib import Path

from fastmcp.tools import ToolResult
from fastmcp.utilities.types import Image
from PIL import Image as PILImage
from PIL import ImageDraw

from atlas.mcp_shared.server_factory import create_stdio_server

mcp = create_stdio_server("Image Demo MCP")

SAMPLE_IMAGE = Path(__file__).parent / "sample.png"


def _to_image(picture: PILImage.Image, format: str = "png") -> Image:
    """Encode a Pillow picture as a FastMCP Image."""
    buffer = BytesIO()
    picture.save(buffer, format=format)
    return Image(data=buffer.getvalue(), format=format)


def _draw_bar_chart(values: list[float]) -> PILImage.Image:
    """Draw a plain bar chart of non-negative values."""
    width, height, margin = 400, 300, 20
    picture = PILImage.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(picture)
    slot = (width - 2 * margin) / len(values)
    gap = min(4, slot / 4)
    tallest = max(values) or 1
    for index, value in enumerate(values):
        left = margin + index * slot
        top = height - margin - (height - 2 * margin) * value / tallest
        draw.rectangle([left + gap, top, left + slot - gap, height - margin], fill=(40, 100, 200))
    draw.line([margin, height - margin, width - margin, height - margin], fill="black", width=2)
    return picture


@mcp.tool
def generate_test_image() -> Image:
    """Generate one 400x300 gradient test image."""
    picture = PILImage.new("RGB", (400, 300))
    draw = ImageDraw.Draw(picture)
    for y in range(300):
        shade = int(255 * y / 300)
        draw.line([(0, y), (400, y)], fill=(shade, 100, 255 - shade))
    draw.text((50, 140), "Test image from an MCP tool", fill="white")
    return _to_image(picture)


@mcp.tool
def generate_multiple_images() -> list[Image]:
    """Generate three images: a white circle on red, on green and on blue."""
    images = []
    for color in [(255, 100, 100), (100, 255, 100), (100, 100, 255)]:
        picture = PILImage.new("RGB", (200, 200), color)
        ImageDraw.Draw(picture).ellipse([50, 50, 150, 150], fill="white")
        images.append(_to_image(picture))
    return images


@mcp.tool
def load_sample_image() -> Image:
    """Return a sample image stored as a file next to this server."""
    return Image(path=SAMPLE_IMAGE)


@mcp.tool
def describe_and_show_image() -> list[str | Image]:
    """Return a caption together with the image it describes."""
    picture = PILImage.new("RGB", (200, 200), "white")
    ImageDraw.Draw(picture).polygon([(100, 30), (30, 170), (170, 170)], fill=(230, 120, 30))
    return ["An orange triangle on a white background.", _to_image(picture, "jpeg")]


@mcp.tool
def plot_values(values: list[float]) -> ToolResult:
    """Draw a bar chart of non-negative values and return their statistics with it."""
    if not values or min(values) < 0:
        raise ValueError("values must be a non-empty list of non-negative numbers")
    return ToolResult(
        content=[_to_image(_draw_bar_chart(values))],
        structured_content={
            "results": {"count": len(values), "max": max(values), "mean": sum(values) / len(values)}
        },
    )


if __name__ == "__main__":
    mcp.run(show_banner=False)
