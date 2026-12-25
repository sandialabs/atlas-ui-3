"""Drive the image_demo tools through a running backend's WebSocket (PR #1350).

One agent turn calls every image_demo tool. Checks the canvas events, that each
image downloads with the right type, and what the model was shown.
"""
import asyncio
import json
import os
import sys
import urllib.request
from urllib.parse import urljoin

import websockets

API = f"http://127.0.0.1:{os.environ['ATLAS_PORT']}"
MOCK = f"http://127.0.0.1:{os.environ['MOCK_LLM_PORT']}"
EXPECTED = {
    "image_demo_generate_test_image": 1,
    "image_demo_generate_multiple_images": 3,
    "image_demo_load_sample_image": 1,
    "image_demo_describe_and_show_image": 1,
    "image_demo_plot_values": 1,
}
failures = 0


def check(ok, label):
    global failures
    print(("PASSED: " if ok else "FAILED: ") + label, flush=True)
    failures += not ok


async def run_turn():
    headers = {"X-User-Email": "test@test.com"}
    events = []
    async with websockets.connect(API.replace("http", "ws") + "/ws", additional_headers=headers, max_size=None) as ws:
        await ws.send(json.dumps({
            "type": "chat", "content": "call " + " ".join(EXPECTED), "model": "image-mock",
            "selected_tools": list(EXPECTED), "agent_mode": True, "save_mode": "none",
        }))
        while True:
            event = json.loads(await asyncio.wait_for(ws.recv(), 30))
            events.append(event)
            if event.get("type") == "tool_approval_request":
                await ws.send(json.dumps({
                    "type": "tool_approval_response", "tool_call_id": event["tool_call_id"],
                    "approved": True, "arguments": event["arguments"], "run_id": event.get("run_id"),
                }))
            status = (event.get("run") or {}).get("status")
            if event.get("type") == "error" or status in ("completed", "failed", "cancelled"):
                return events


def main():
    events = asyncio.run(run_turn())
    check((events[-1].get("run") or {}).get("status") == "completed", "agent turn completes")

    canvas = [e["data"] for e in events if e.get("update_type") == "canvas_files"]
    check([len(c["files"]) for c in canvas] == list(EXPECTED.values()), "each tool sends its images to the canvas")
    check(bool(canvas) and all(c["display"]["open_canvas"] is True for c in canvas), "every result opens the canvas")

    files = [f for c in canvas for f in c["files"]]
    check(len({f["filename"] for f in files}) == sum(EXPECTED.values()), "every image keeps its own name")
    types = []
    for f in files:
        with urllib.request.urlopen(urljoin(API, f["download_url"]), timeout=10) as response:
            types.append((f["type"], response.headers["Content-Type"], len(response.read()) > 0))
    check(bool(types) and all(t[0] == "image" and t[1].startswith("image/") and t[2] for t in types),
          "every image downloads as an image")

    with urllib.request.urlopen(MOCK + "/test/log", timeout=10) as response:
        last = json.loads(response.read())[-1]
    check("image/jpeg" in last["images"] and "image/png" in last["images"], f"model is shown the images {last['images']}")
    results = [json.loads(r)["results"] for r in last["tool_results"]]
    check(len(results) == 5 and results[0].startswith("Returned 1 image: ")
          and results[1].startswith("Returned 3 images: ")
          and results[3] == "An orange triangle on a white background."
          and results[4] == {"count": 3, "max": 3, "mean": 2}, f"model reads a useful text result {results}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
