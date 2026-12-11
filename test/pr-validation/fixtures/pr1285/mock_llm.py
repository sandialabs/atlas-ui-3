"""Scripted OpenAI-compatible mock LLM that exercises the built-in memory tools.

Directives in the last user message (whitespace separated, key=value):
  memtest=save   word=W   create two topics, save "The staging codeword is W.", answer
  memtest=recall word=W   search memory for W and answer with the tool result
Every request is logged with the tool names offered and whether the system
prompt carried the memory nudge, so the scenario can assert what the model saw.
If no memory tool is offered the mock answers "NOTOOLS" immediately.
"""
import json
import os
import threading
import time
import uuid

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()
LOG = []
LOCK = threading.Lock()

TOPICS = [
    ("ops-notes", "Operational notes about environments and services.", "Scenario fixture: nothing else exists yet in this level."),
    ("codeword-facts", "Codewords and identifiers used for verification.", "Scenario fixture: ops-notes covers operations, this covers codewords."),
]


def directives(text):
    d = {}
    for token in (text or "").split():
        key, sep, value = token.partition("=")
        if sep and key.isidentifier() and value:
            d[key] = value
    return d


def last_user(messages):
    for m in reversed(messages):
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, list):
                c = " ".join(p.get("text", "") for p in c if isinstance(p, dict))
            return c or ""
    return ""


def since_user(messages):
    out = []
    for m in reversed(messages):
        if m.get("role") == "user":
            break
        if m.get("role") == "tool":
            out.append(m.get("content") or "")
    return list(reversed(out))


def sse(obj):
    return f"data: {json.dumps(obj)}\n\n"


def respond(model, stream, *, text=None, call=None):
    cid = "chatcmpl-" + uuid.uuid4().hex[:12]
    created = int(time.time())
    if call is not None:
        tc = {"id": "call_" + uuid.uuid4().hex[:8], "type": "function",
              "function": {"name": call[0], "arguments": json.dumps(call[1])}}
        if not stream:
            return JSONResponse({"id": cid, "object": "chat.completion", "created": created, "model": model,
                                 "choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [tc]},
                                              "finish_reason": "tool_calls"}],
                                 "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

        def gen():
            yield sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                       "choices": [{"index": 0, "delta": {"role": "assistant", "content": None, "tool_calls": [
                           {"index": 0, "id": tc["id"], "type": "function", "function": {"name": tc["function"]["name"], "arguments": ""}}]},
                           "finish_reason": None}]})
            yield sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                       "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": tc["function"]["arguments"]}}]},
                                    "finish_reason": None}]})
            yield sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                       "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
            yield "data: [DONE]\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")
    if not stream:
        return JSONResponse({"id": cid, "object": "chat.completion", "created": created, "model": model,
                             "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                             "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

    def gen2():
        yield sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                   "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]})
        yield sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                   "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        yield "data: [DONE]\n\n"
    return StreamingResponse(gen2(), media_type="text/event-stream")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/test/log")
async def get_log():
    return LOG


@app.post("/test/reset")
async def reset():
    LOG.clear()
    return {"ok": True}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    messages = body.get("messages", [])
    stream = bool(body.get("stream"))
    model = body.get("model", "scripted-mock")
    tools = {t.get("function", {}).get("name") for t in body.get("tools") or []}
    system = " ".join(m.get("content") or "" for m in messages if m.get("role") == "system"
                      and isinstance(m.get("content"), str))
    text = last_user(messages)
    d = directives(text)
    results = since_user(messages)
    with LOCK:
        LOG.append({"user": text[:200], "tools": sorted(t for t in tools if t),
                    "nudge": "durable memory" in system, "step": len(results)})
    mode, word = d.get("memtest"), d.get("word", "none")
    if not mode:
        return respond(model, stream, text="ECHO")
    if "atlas_memory_search" not in tools:
        return respond(model, stream, text="NOTOOLS")
    step = len(results)
    if mode == "save":
        if step < len(TOPICS):
            name, desc, just = TOPICS[step]
            return respond(model, stream, call=("atlas_memory_create_topic",
                                                {"name": name, "description": desc, "justification": just}))
        if step == len(TOPICS):
            return respond(model, stream, call=("atlas_memory_write", {
                "summary": f"The staging codeword is {word}.",
                "body": "Given by the user during the validation scenario.",
                "topics": [t[0] for t in TOPICS]}))
        return respond(model, stream, text="DONE " + (results[-1] if results else ""))
    if mode == "recall":
        if step == 0:
            return respond(model, stream, call=("atlas_memory_search", {"query": word}))
        return respond(model, stream, text="FOUND " + results[-1])
    return respond(model, stream, text="UNKNOWN")


@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": "scripted-mock", "object": "model"}]}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("MOCK_LLM_PORT", "8043")), log_level="warning")
