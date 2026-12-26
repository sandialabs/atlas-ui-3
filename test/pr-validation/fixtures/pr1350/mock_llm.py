"""OpenAI-compatible mock vision model for PR #1350.

It calls the image_demo tools named in the user message one step at a time,
then answers "DONE". ``/test/log`` reports, per request, the tool result
texts and the MIME types of the images the model was shown.
"""
import json
import os
import time
import uuid

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

ARGUMENTS = {"image_demo_plot_values": {"values": [3, 1, 2]}}
app = FastAPI()
LOG = []


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/test/log")
async def get_log():
    return LOG


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    turn, wanted = [], []
    for message in body.get("messages", []):
        content = message.get("content")
        # Atlas also adds user messages of its own (tool images, or a note when
        # one was trimmed); only the prompt names tools.
        named = [
            word for word in content.split() if word.startswith("image_demo_")
        ] if message.get("role") == "user" and isinstance(content, str) else []
        if named:
            wanted, turn = named, []
        else:
            turn.append(message)

    images = [
        block["image_url"]["url"].split(";")[0].removeprefix("data:")
        for m in turn if isinstance(m.get("content"), list)
        for block in m["content"] if block.get("type") == "image_url"
    ]
    results = [m["content"] for m in turn if m.get("role") == "tool"]
    LOG.append({"tool_results": results, "images": images})

    if len(results) < len(wanted):
        name = wanted[len(results)]
        delta = {"role": "assistant", "tool_calls": [{
            "index": 0, "id": "call_" + uuid.uuid4().hex[:8], "type": "function",
            "function": {"name": name, "arguments": json.dumps(ARGUMENTS.get(name, {}))},
        }]}
        finish = "tool_calls"
    else:
        delta, finish = {"role": "assistant", "content": "DONE"}, "stop"

    base = {"id": "chatcmpl-" + uuid.uuid4().hex[:12], "created": int(time.time()), "model": "image-mock"}
    if not body.get("stream"):
        return JSONResponse({**base, "object": "chat.completion",
                             "choices": [{"index": 0, "message": delta, "finish_reason": finish}],
                             "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

    def events():
        for part, reason in ((delta, None), ({}, finish)):
            data = {**base, "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": part, "finish_reason": reason}]}
            yield f"data: {json.dumps(data)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ["MOCK_LLM_PORT"]), log_level="warning")
