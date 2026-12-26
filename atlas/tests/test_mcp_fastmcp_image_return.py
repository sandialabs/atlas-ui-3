"""A tool returning FastMCP's ``Image`` reaches the canvas and the model.

No stand-in result objects: every test runs a real FastMCP server and client,
so a change in what FastMCP puts on the wire fails here.
"""

import base64
import io
import json
import sys
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from fastmcp.utilities.types import Image
from mcp.types import ImageContent
from PIL import Image as PILImage

from atlas.application.chat.utilities.file_processor import process_tool_artifacts
from atlas.application.chat.utilities.tool_image_context import (
    MAX_TOOL_IMAGE_B64_BYTES,
    ToolImageInjector,
    extract_llm_ready_images,
)
from atlas.domain.messages.models import ToolCall
from atlas.modules.file_storage.manager import FileManager
from atlas.modules.file_storage.mock_s3_client import MockS3StorageClient
from atlas.modules.mcp_tools import mcp_image_content
from atlas.modules.mcp_tools.client import MCPToolManager

USER = "test@test.com"
ATLAS_ROOT = Path(__file__).resolve().parents[1]


def _encode(fmt="PNG", color="red"):
    buffer = io.BytesIO()
    PILImage.new("RGB", (8, 8), color).save(buffer, fmt)
    return buffer.getvalue()


PNG, BLUE_PNG, JPEG = _encode(), _encode(color="blue"), _encode("JPEG")
SVG = b"<svg xmlns='http://www.w3.org/2000/svg' width='8' height='8'/>"
TIFF = _encode("TIFF")
NOT_PNG = {"tiff": TIFF, "svg": SVG, "text": b"not an image", "riff-audio": b"RIFF\x00\x00\x00\x00WAVEfmt "}


@pytest.fixture
def server(tmp_path):
    """Tools written the way a server author would write them."""
    for name, data in {
        "chart.png": PNG, "photo.jpg": JPEG, "drawing.svg": SVG, "render.tmp": PNG, "notes.xyz": b"not an image",
    }.items():
        (tmp_path / name).write_bytes(data)

    mcp = FastMCP("images")

    @mcp.tool
    def from_bytes() -> Image:
        return Image(data=PNG, format="png")

    @mcp.tool
    def other_bytes() -> Image:
        return Image(data=BLUE_PNG, format="png")

    @mcp.tool
    def unannotated():
        return Image(data=PNG)

    @mcp.tool
    def jpeg_without_format() -> Image:
        return Image(data=JPEG)

    @mcp.tool
    def svg_bytes() -> Image:
        return Image(data=SVG, format="svg")

    @mcp.tool
    def svg_from_fastmcp_3() -> ImageContent:
        return ImageContent(type="image", data=base64.b64encode(SVG).decode(), mime_type="image/svg")

    @mcp.tool
    def from_path(name: str) -> Image:
        return Image(path=tmp_path / name)

    @mcp.tool
    def several() -> list[Image]:
        return [Image(data=PNG), Image(data=JPEG, format="jpeg"), Image(data=BLUE_PNG)]

    @mcp.tool
    def captioned() -> list[str | Image]:
        return ["A red square", Image(data=PNG)]

    @mcp.tool
    def captioned_unannotated():
        return ["A red square", Image(data=PNG)]

    @mcp.tool
    def with_data() -> ToolResult:
        return ToolResult(content=[Image(data=PNG)], structured_content={"results": {"points": 3}})

    @mcp.tool
    def with_display() -> ToolResult:
        return ToolResult(
            content=[Image(data=PNG)],
            structured_content={"results": {"points": 3}, "display": {"open_canvas": False}},
        )

    @mcp.tool
    def mislabelled(kind: str) -> Image:
        return Image(data=NOT_PNG[kind])  # FastMCP declares image/png

    @mcp.tool
    def only_display(caption: str = "", good: bool = True) -> ToolResult:
        image = Image(data=PNG if good else TIFF)
        return ToolResult(
            content=[caption, image] if caption else [image],
            structured_content={"display": {"open_canvas": False}},
        )

    @mcp.tool
    def json_array_and_bad_image():
        return ToolResult(content=["[1, 2]", Image(data=TIFF)])

    @mcp.tool
    def many(count: int, caption: str = ""):
        images = [Image(data=PNG + bytes([i])) for i in range(count)]
        return ToolResult(content=[caption, *images] if caption else images)

    @mcp.tool
    def many_and_named() -> ToolResult:
        named = {"name": "named.png", "b64": base64.b64encode(PNG).decode(), "mime": "image/png"}
        return ToolResult(
            content=[Image(data=PNG + bytes([i])) for i in range(10)],
            structured_content={"artifacts": [named]},
        )

    @mcp.tool
    def one_good_one_bad() -> list[Image]:
        return [Image(data=b"II*\x00", format="tiff"), Image(data=PNG)]

    return mcp


@pytest.fixture
def run_tool(server, monkeypatch):
    """Run a tool through MCPToolManager.execute_tool over a real client."""
    manager = MCPToolManager(config_path="/tmp/atlas-noop-mcp.json")

    async def call_tool(server_name, tool_name, arguments, **kwargs):
        async with Client(server) as client:
            return await client.call_tool(tool_name, arguments)

    manager.servers_config = {"images": {"enabled": True}}
    monkeypatch.setattr(manager, "call_tool", call_tool)

    async def run(tool_name, **arguments):
        async with Client(server) as client:
            tool = next(t for t in await client.list_tools() if t.name == tool_name)
        manager._tool_index = {f"images_{tool_name}": {"server": "images", "tool": tool}}
        return await manager.execute_tool(
            ToolCall(id=f"call-{tool_name}", name=f"images_{tool_name}", arguments=arguments), context={},
        )

    return run


def _assert_opens_canvas(result):
    assert result.success
    assert result.display_config == {"primary_file": result.artifacts[0]["name"], "open_canvas": True}


@pytest.mark.parametrize("tool, arguments, mime, extension, data", [
    ("from_bytes", {}, "image/png", "png", PNG),
    ("unannotated", {}, "image/png", "png", PNG),
    ("svg_bytes", {}, "image/svg+xml", "svg", SVG),
    ("svg_from_fastmcp_3", {}, "image/svg+xml", "svg", SVG),
    ("from_path", {"name": "chart.png"}, "image/png", "png", PNG),
    ("from_path", {"name": "photo.jpg"}, "image/jpeg", "jpeg", JPEG),
    ("from_path", {"name": "drawing.svg"}, "image/svg+xml", "svg", SVG),
    # FastMCP labels these application/octet-stream and image/png.
    ("from_path", {"name": "render.tmp"}, "image/png", "png", PNG),
    ("jpeg_without_format", {}, "image/jpeg", "jpeg", JPEG),
], ids=["bytes", "unannotated", "svg-bytes", "svg-fastmcp-3", "png-path", "jpg-path", "svg-path", "unknown-extension", "jpeg-unlabelled"])
async def test_single_image_opens_in_canvas(run_tool, tool, arguments, mime, extension, data):
    result = await run_tool(tool, **arguments)

    _assert_opens_canvas(result)
    [artifact] = result.artifacts
    assert artifact["mime"] == mime
    assert artifact["name"].endswith(f".{extension}")
    assert artifact["viewer"] == "image"
    assert base64.b64decode(artifact["b64"]) == data


async def test_list_of_images_keeps_order(run_tool):
    result = await run_tool("several")

    _assert_opens_canvas(result)
    assert [base64.b64decode(a["b64"]) for a in result.artifacts] == [PNG, JPEG, BLUE_PNG]
    assert len({a["name"] for a in result.artifacts}) == 3


async def test_image_only_result_tells_the_model_what_came_back(run_tool):
    result = await run_tool("several")

    text = json.loads(result.content)["results"]
    assert text.startswith("Returned 3 images: ")
    assert all(a["name"] in text for a in result.artifacts)
    assert not any(a["b64"] in result.content for a in result.artifacts)


@pytest.mark.parametrize("tool", ["captioned", "captioned_unannotated"])
async def test_caption_is_the_text_result(run_tool, tool):
    result = await run_tool(tool)

    _assert_opens_canvas(result)
    assert json.loads(result.content) == {"results": "A red square"}


async def test_structured_data_and_image_together(run_tool):
    result = await run_tool("with_data")

    _assert_opens_canvas(result)
    assert json.loads(result.content) == {"results": {"points": 3}}


async def test_server_display_config_wins(run_tool):
    result = await run_tool("with_display")

    assert len(result.artifacts) == 1
    assert result.display_config == {"open_canvas": False}


async def test_unusable_image_is_reported_and_does_not_lose_the_others(run_tool):
    result = await run_tool("one_good_one_bad")

    _assert_opens_canvas(result)
    assert len(result.artifacts) == 1
    [reason] = json.loads(result.content)["skipped_images"]
    assert "image/tiff" in reason and "PNG" in reason


async def test_non_image_file_is_reported(run_tool):
    result = await run_tool("from_path", name="notes.xyz")

    assert result.success and not result.artifacts and result.display_config is None
    assert len(json.loads(result.content)["skipped_images"]) == 1


@pytest.mark.parametrize("kind", NOT_PNG)
async def test_png_label_is_not_trusted_without_a_png_signature(run_tool, kind):
    result = await run_tool("mislabelled", kind=kind)

    assert not result.artifacts and result.display_config is None
    content = json.loads(result.content)
    assert content["results"] == "No returned image could be used; see skipped_images for the reason."
    [reason] = content["skipped_images"]
    assert "image/png" in reason and 'format="svg"' in reason


async def test_display_hint_alone_does_not_hide_the_image_from_the_model(run_tool):
    result = await run_tool("only_display")
    assert json.loads(result.content) == {"results": f"Returned 1 image: {result.artifacts[0]['name']}"}
    assert result.display_config == {"open_canvas": False}

    captioned = await run_tool("only_display", caption="A red square")
    assert json.loads(captioned.content) == {"results": "A red square"}

    unusable = json.loads((await run_tool("only_display", good=False)).content)
    assert unusable["results"].startswith("No returned image could be used")
    assert len(unusable["skipped_images"]) == 1


async def test_bad_image_next_to_a_json_array_is_reported(run_tool):
    content = json.loads((await run_tool("json_array_and_bad_image")).content)

    assert content["results"] == [1, 2]
    assert len(content["skipped_images"]) == 1


async def test_model_is_told_only_about_images_that_are_saved(run_tool):
    session = _Session()
    result = await run_tool("many", count=12)
    await session.add(result)

    content = json.loads(result.content)
    [update] = session.canvas
    saved = [f["filename"] for f in update["files"]]
    assert len(saved) == 10
    assert content["results"] == f"Returned 10 images: {', '.join(saved)} (2 more not saved)"
    assert content["skipped_images"] == ["2 more images not saved: at most 10 files are kept per tool call"]

    # A caption replaces the list of names, not the notice.
    captioned = json.loads((await run_tool("many", count=11, caption="Frames")).content)
    assert captioned["results"] == "Frames"
    assert captioned["skipped_images"] == ["1 more image not saved: at most 10 files are kept per tool call"]


async def test_named_artifacts_count_towards_the_limit(run_tool):
    result = await run_tool("many_and_named")

    assert len(result.artifacts) == 10
    assert result.artifacts[0]["name"] == "named.png"
    content = json.loads(result.content)
    assert content["results"].startswith("Returned 9 images: ")
    assert len(content["skipped_images"]) == 1


async def test_each_image_is_decoded_once_per_call(run_tool, monkeypatch):
    decoded = []
    monkeypatch.setattr(
        mcp_image_content, "_resolve_mime", lambda declared, raw: decoded.append(raw) or "image/png",
    )

    await run_tool("several")

    assert decoded == [PNG, JPEG, BLUE_PNG]


@pytest.mark.parametrize("declared, raw, expected", [
    ("image/png", _encode("WEBP"), "image/webp"),
    ("image/png", _encode("GIF"), "image/gif"),
    ("image/png", _encode("BMP"), "image/bmp"),
    ("image/webp", b"RIFF\x00\x00\x00\x00WAVEfmt ", None),
    ("image/webp", b"RIFF", None),
    ("image/gif", b"GIF90a", None),
    ("image/png", b"BMW is a car maker", None),
    ("image/bmp", b"BM\x46\x00\x00\x00\x01\x00\x01\x00", "image/bmp"),
    ("image/bmp", b"not a bitmap", None),
    ("image/jpeg", b"\xff\xd8", None),
    ("text/plain", PNG, None),
])
def test_type_comes_from_the_signature(declared, raw, expected):
    assert mcp_image_content._resolve_mime(declared, raw) == expected


async def test_vision_model_receives_every_image(run_tool):
    result = await run_tool("several")
    messages = []

    ToolImageInjector(enabled=True).after_tool_results(messages, [result])

    urls = [b["image_url"]["url"] for b in messages[0]["content"] if b["type"] == "image_url"]
    assert [u.split(";")[0] for u in urls] == ["data:image/png", "data:image/jpeg", "data:image/png"]


async def test_vision_model_is_told_which_images_it_sees(run_tool):
    result = await run_tool("many", count=8)
    messages = []

    ToolImageInjector(enabled=True).after_tool_results(messages, [result])

    note, *shown = messages[0]["content"]
    names = [a["name"] for a in result.artifacts]
    assert len(shown) == 6
    assert f"returned 8 images, but only 6 of them can be shown below: {', '.join(names[-6:])}." in note["text"]


async def test_vision_model_is_told_about_images_it_cannot_see(run_tool):
    injector = ToolImageInjector(enabled=True)
    svg, png = await run_tool("svg_bytes"), await run_tool("from_bytes")
    messages = []

    injector.after_tool_results(messages, [svg])
    assert [m["role"] for m in messages] == ["system"]
    assert "images_svg_bytes returned image(s)" in messages[0]["content"]

    injector.after_tool_results(messages, [svg, png])
    note, *shown = messages[1]["content"]
    assert len(shown) == 1
    assert f"returned 2 images, but only 1 of them can be shown below: {png.artifacts[0]['name']}." in note["text"]


def test_size_limit_applies_to_the_converted_bmp():
    buffer = io.BytesIO()
    PILImage.new("RGB", (1920, 1080), "red").save(buffer, "BMP")
    b64 = base64.b64encode(buffer.getvalue()).decode()
    assert len(b64) > MAX_TOOL_IMAGE_B64_BYTES

    [image] = extract_llm_ready_images([{"name": "screen.bmp", "b64": b64, "mime": "image/bmp"}])

    assert len(image["b64"]) <= MAX_TOOL_IMAGE_B64_BYTES


@pytest.mark.parametrize("raw, sent", [(_encode("BMP"), ["PNG"]), (b"BM" + bytes(20), [])], ids=["valid", "damaged"])
def test_bmp_is_sent_to_the_model_as_png(raw, sent):
    artifact = {"name": "scan.bmp", "b64": base64.b64encode(raw).decode(), "mime": "image/bmp"}

    images = extract_llm_ready_images([artifact])

    formats = [PILImage.open(io.BytesIO(base64.b64decode(i["b64"]))).format for i in images]
    assert formats == sent
    assert all(i["mime"] == "image/png" for i in images)


class _Session:
    """Stores tool results as a chat turn does, recording the UI events."""

    def __init__(self):
        self.files = FileManager(s3_client=MockS3StorageClient())
        self.context = {"user_email": USER, "files": {}}
        self.canvas = []

    async def _on_event(self, event):
        if event.get("update_type") == "canvas_files":
            self.canvas.append(event["data"])

    async def add(self, result):
        self.context = await process_tool_artifacts(self.context, result, self.files, self._on_event)


@pytest.mark.parametrize("tool, arguments", [
    ("several", {}), ("svg_bytes", {}), ("from_path", {"name": "render.tmp"}),
], ids=["several", "svg", "unknown-extension"])
async def test_images_are_sent_to_the_canvas(run_tool, tool, arguments):
    session = _Session()
    result = await run_tool(tool, **arguments)

    await session.add(result)

    [update] = session.canvas
    assert update["display"]["open_canvas"] is True
    assert [f["filename"] for f in update["files"]] == [a["name"] for a in result.artifacts]
    assert {f["type"] for f in update["files"]} == {"image"}
    assert all(f["download_url"] for f in update["files"])


async def test_later_call_does_not_replace_an_earlier_image(run_tool):
    session = _Session()

    await session.add(await run_tool("from_bytes"))
    await session.add(await run_tool("other_bytes"))
    assert len(session.context["files"]) == 2

    # The same picture again is the same file, not a copy.
    await session.add(await run_tool("from_bytes"))
    assert len(session.context["files"]) == 2


@pytest.mark.parametrize("values", [[0], [0, 0], [1.5] * 52, list(range(1000))], ids=len)
async def test_image_demo_plots_any_number_of_values(values):
    from atlas.mcp.image_demo.main import mcp

    async with Client(mcp) as client:
        result = await client.call_tool("plot_values", {"values": values})

    assert result.structured_content["results"]["count"] == len(values)
    assert [block.type for block in result.content] == ["image"]


@pytest.mark.parametrize("values", [[], [3, -1]], ids=["empty", "negative"])
async def test_image_demo_rejects_values_it_cannot_plot(values):
    from atlas.mcp.image_demo.main import mcp

    async with Client(mcp) as client:
        with pytest.raises(ToolError, match="non-empty list of non-negative numbers"):
            await client.call_tool("plot_values", {"values": values})


async def test_image_demo_server_over_stdio(tmp_path):
    """The bundled example works through discovery and execution as configured."""
    example = ATLAS_ROOT / "config" / "mcp-example-configs" / "mcp-image_demo.json"
    config = json.loads(example.read_text())
    server_config = config["image_demo"]
    server_config["command"] = [sys.executable, str(ATLAS_ROOT / server_config["command"][1])]
    server_config["cwd"] = str(ATLAS_ROOT)
    server_config["env"] = {"PYTHONPATH": str(ATLAS_ROOT.parent)}
    config_path = tmp_path / "mcp.json"
    config_path.write_text(json.dumps(config))

    manager = MCPToolManager(config_path=str(config_path))
    expected = {
        "generate_test_image": 1,
        "generate_multiple_images": 3,
        "load_sample_image": 1,
        "describe_and_show_image": 1,
        "plot_values": 1,
    }
    try:
        await manager.initialize_clients()
        await manager.discover_tools()
        assert {t.name for t in manager.available_tools["image_demo"]["tools"]} == set(expected)

        for name, image_count in expected.items():
            arguments = {"values": [3, 1, 2]} if name == "plot_values" else {}
            result = await manager.execute_tool(
                ToolCall(id=f"call-{name}", name=f"image_demo_{name}", arguments=arguments),
                context={"user_email": USER, "conversation_id": "image-demo"},
            )
            _assert_opens_canvas(result)
            assert len(result.artifacts) == image_count, name
            for artifact in result.artifacts:
                PILImage.open(io.BytesIO(base64.b64decode(artifact["b64"]))).verify()
    finally:
        await manager.cleanup()
