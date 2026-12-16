"""Scripted OpenAI-compatible mock LLM for the multi-replica harness.

Copied from test/pr-validation/fixtures/pr1074/mock_llm.py and extended with
the ``tool=`` directive so a run can call the harness's side-effect tool.

Directives in the last user message (whitespace separated, key=value):
  tool=S       call the offered tool whose name ends with S (default "sleep").
               A sleep tool gets {"seconds", "reason"}; any other tool gets
               {"key": <label>, "seconds": <sleep>}.
  sleep=N      seconds per tool call (default 4)
  steps=K      number of tool calls before the final answer (default 1)
  label=X      label echoed in the final answer (default "none")
  stream_ms=M  delay per streamed token in ms (default 60)
  words=W      number of words in the final answer (default 30)
  fail=429     after the tool steps, answer HTTP 429 (a provider rate limit)
  subagent=1   the PARENT calls atlas_discover_subagent_options, then
               atlas_launch_subagent with the first workspace and model it was
               offered, then answers. child=a=1,b=2 is the child's prompt
               (commas stand for spaces, since a directive value has none).
  observe=1    calls atlas_get_subagent_runs, then atlas_get_subagent_result
               for rid=<run id>, then answers (issue #1222).
Without any directive the mock answers immediately with "ECHO: <content>".
"""
import json
import re
import threading
import time
import uuid

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()
LOG = []
LOCK = threading.Lock()

def parse_directives(text):
    # Plain split rather than a regex: the prompt is user input and CodeQL
    # flags adjacent overlapping classes as a polynomial match.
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

def tool_calls_since_last_user(messages):
    n = 0
    for m in reversed(messages):
        if m.get("role") == "user":
            break
        if m.get("role") == "tool":
            n += 1
    return n

def _tool_named(tool_names, suffix):
    return next((n for n in sorted(tool_names) if n and n.endswith(suffix)), None)


def scripted_call(d, tool_names, messages, done_calls):
    """The next call of a ``subagent=1`` or ``observe=1`` script, or None when it is done."""
    if d.get("subagent"):
        disc = _tool_named(tool_names, "atlas_discover_subagent_options")
        launch = _tool_named(tool_names, "atlas_launch_subagent")
        if not (disc and launch) or done_calls >= 2:
            return None
        if done_calls == 0:
            return disc, {}
        options = {}
        for m in reversed(messages):
            if m.get("role") == "tool":
                try:
                    options = json.loads(m.get("content") or "{}")
                except ValueError:
                    options = {}
                break
        workspace = (options.get("workspaces") or [{}])[0].get("name", "")
        model = (options.get("models") or [{}])[0].get("name", "")
        prompt = d.get("child", "label=CHILD").replace(",", " ")
        return launch, {"workspace": workspace, "model": model, "prompt": prompt}
    if d.get("observe"):
        runs = _tool_named(tool_names, "atlas_get_subagent_runs")
        result = _tool_named(tool_names, "atlas_get_subagent_result")
        if not (runs and result) or done_calls >= 2:
            return None
        if done_calls == 0:
            return runs, {}
        return result, {"run_id": d.get("rid", "")}
    return None


def scripted_done(d, done_calls):
    return bool((d.get("subagent") or d.get("observe")) and done_calls >= 2)


def tool_call_reply(call, stream, cid, model):
    name = call["function"]["name"]
    if stream:
        def gen():
            yield sse({"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
                       "choices": [{"index": 0, "delta": {"role": "assistant", "content": None,
                                    "tool_calls": [{"index": 0, "id": call["id"], "type": "function",
                                                    "function": {"name": name, "arguments": ""}}]}, "finish_reason": None}]})
            yield sse({"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
                       "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": call["function"]["arguments"]}}]}, "finish_reason": None}]})
            yield sse({"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
                       "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
            yield "data: [DONE]\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")
    return JSONResponse({"id": cid, "object": "chat.completion", "created": int(time.time()), "model": model,
                         "choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [call]}, "finish_reason": "tool_calls"}],
                         "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}})


def sse(obj):
    return f"data: {json.dumps(obj)}\n\n"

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
    tools = body.get("tools") or []
    stream = bool(body.get("stream"))
    user_text = last_user(messages)
    d = parse_directives(user_text)
    with LOCK:
        LOG.append({"t": time.time(), "user": user_text[:200], "n_msgs": len(messages),
                    "tools": [t.get("function", {}).get("name") for t in tools], "stream": stream})
    cid = "chatcmpl-" + uuid.uuid4().hex[:12]
    model = body.get("model", "scripted-mock")
    tool_names = {t.get("function", {}).get("name") for t in tools}
    has_directive = bool(d)
    steps = int(d.get("steps", 1))
    done_calls = tool_calls_since_last_user(messages)
    wanted = d.get("tool", "sleep")
    chosen_tool = next((n for n in sorted(tool_names) if n and n.endswith(wanted)), None)
    stream_ms = int(d.get("stream_ms", 60))
    words = int(d.get("words", 30))
    label = d.get("label", "none")

    scripted = scripted_call(d, tool_names, messages, done_calls)
    if scripted is not None:
        name, arguments = scripted
        call = {"id": "call_" + uuid.uuid4().hex[:8], "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)}}
        return tool_call_reply(call, stream, cid, model)
    if scripted_done(d, done_calls):
        steps = 0  # the scripted calls were this turn's tool steps

    if has_directive and chosen_tool and done_calls < steps:
        seconds = float(d.get("sleep", 4))
        if chosen_tool.endswith("sleep"):
            arguments = {"seconds": seconds, "reason": f"{label} step {done_calls+1}"}
        else:
            arguments = {"key": label, "seconds": seconds}
        call = {"id": "call_" + uuid.uuid4().hex[:8], "type": "function",
                "function": {"name": chosen_tool, "arguments": json.dumps(arguments)}}
        if stream:
            def gen():
                yield sse({"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
                           "choices": [{"index": 0, "delta": {"role": "assistant", "content": None,
                                        "tool_calls": [{"index": 0, "id": call["id"], "type": "function",
                                                        "function": {"name": call["function"]["name"], "arguments": ""}}]}, "finish_reason": None}]})
                yield sse({"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
                           "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": call["function"]["arguments"]}}]}, "finish_reason": None}]})
                yield sse({"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
                           "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
                yield "data: [DONE]\n\n"
            return StreamingResponse(gen(), media_type="text/event-stream")
        return JSONResponse({"id": cid, "object": "chat.completion", "created": int(time.time()), "model": model,
                             "choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [call]}, "finish_reason": "tool_calls"}],
                             "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}})

    if d.get("fail") == "429":
        return JSONResponse(status_code=429, content={"error": {"message": f"rate limited ({label})", "type": "rate_limit_error", "code": "rate_limit_exceeded"}})

    if has_directive:
        text = f"FINAL[{label}] " + " ".join(f"{label}-w{i}" for i in range(1, words + 1)) + f" END[{label}]"
    else:
        # Atlas prefixes each user turn with its send time (#1278); echo only
        # what the user typed, so tests can match on it.
        text = "ECHO: " + re.sub(r"^<message_time>.*?</message_time>\s*", "", user_text, flags=re.S)
    if stream:
        def gen2():
            yield sse({"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
                       "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]})
            for tok in re.findall(r"\S+\s*", text):
                yield sse({"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
                           "choices": [{"index": 0, "delta": {"content": tok}, "finish_reason": None}]})
                if has_directive:
                    time.sleep(stream_ms / 1000.0)
            yield sse({"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
                       "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            yield "data: [DONE]\n\n"
        return StreamingResponse(gen2(), media_type="text/event-stream")
    return JSONResponse({"id": cid, "object": "chat.completion", "created": int(time.time()), "model": model,
                         "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}})

@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": "scripted-mock", "object": "model"}]}

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(__import__("os").environ.get("MOCK_LLM_PORT", "8042")), log_level="warning")
