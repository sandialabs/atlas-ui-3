"""End-to-end scenario for built-in memory against a running backend.

Compliance levels are enabled. Over a real WebSocket, a scripted model saves a
memory at Internal and then tries to recall it at Internal and at HIPAA, and
the scenario checks what the model was offered on every turn:

* "Use memory" on, Internal: memory tools offered, nudge in the system prompt,
  the memory is saved and found again.
* "Use memory" on, HIPAA: the Internal memory is never found.
* "Use memory" off (even with memory tool names selected by the client),
  incognito, and "All Levels": no memory tool and no nudge reaches the model.
* REST: the Internal memory is visible only at Internal and only to its owner.
"""
import asyncio
import json
import os
import sys
import urllib.request

import websockets

PORT = os.environ["ATLAS_PORT"]
MOCK = os.environ["MOCK_LLM_PORT"]
USER = "owner@example.com"
FAILED = 0


def check(ok, label):
    global FAILED
    print(("PASSED: " if ok else "FAILED: ") + label, flush=True)
    if not ok:
        FAILED += 1


def http(method, url, user=USER):
    req = urllib.request.Request(url, method=method, headers={"X-User-Email": user})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode() or "null")
    except urllib.error.HTTPError as e:
        return e.code, None


def mock_log():
    return http("GET", f"http://127.0.0.1:{MOCK}/test/log")[1]


def mock_reset():
    http("POST", f"http://127.0.0.1:{MOCK}/test/reset")


async def turn(content, *, level, use_memory, save_mode="server", selected_tools=None):
    """Send one chat turn; return every frame's JSON text until the turn ends."""
    frame = {
        "type": "chat", "content": content, "model": "scripted-mock", "save_mode": save_mode,
        "agent_mode": True, "agent_max_steps": 6, "selected_tools": selected_tools or [],
        "compliance_level_filter": level, "use_memory": use_memory,
    }
    texts = []
    run_id = None
    async with websockets.connect(f"ws://127.0.0.1:{PORT}/ws",
                                  additional_headers={"X-User-Email": USER}) as ws:
        await ws.send(json.dumps(frame))
        while True:
            try:
                m = json.loads(await asyncio.wait_for(ws.recv(), 60))
            except asyncio.TimeoutError:
                types = [json.loads(t).get("type") for t in texts]
                print(f"timed out waiting for the turn to end; frames so far: {types}", flush=True)
                print("\n".join(t[:300] for t in texts[-5:]), flush=True)
                raise
            texts.append(json.dumps(m))
            req = m.get("frame") if m.get("type") == "background_activity" else m
            if req and req.get("type") == "tool_approval_request":
                await ws.send(json.dumps({
                    "type": "tool_approval_response", "tool_call_id": req["tool_call_id"],
                    "approved": True, "arguments": req.get("arguments"),
                    "run_id": req.get("run_id"), "conversation_id": req.get("conversation_id"),
                }))
            # A fresh socket also hears about the user's earlier runs: only
            # this turn's run (the first run_started after the send) ends it.
            if m.get("type") == "run_started" and run_id is None:
                run_id = m.get("run_id") or (m.get("run") or {}).get("run_id")
            run = m.get("run") or {}
            terminal_run = (m.get("type") == "run_status" and run.get("run_id") == run_id
                            and run.get("status") in ("completed", "failed", "cancelled", "interrupted"))
            if terminal_run or m.get("type") in ("response_complete", "error"):
                return "\n".join(texts)


def offered(entries):
    return {t for e in entries for t in e["tools"] if t.startswith("atlas_memory_")}


async def main():
    mock_reset()
    out = await turn("memtest=save word=falcon", level="Internal", use_memory=True)
    log = mock_log()
    check(len(offered(log)) == 9, f"Internal + Use memory: all 9 memory tools offered ({sorted(offered(log))})")
    check(all(e["nudge"] for e in log), "Internal + Use memory: memory nudge in the system prompt")
    done = out.split("DONE", 1)[1][:400] if "DONE" in out else out[-600:]
    check("The staging codeword is falcon." in out and '\\"status\\": \\"active\\"' in done,
          f"the model saved the memory through atlas_memory_write ({done})")

    status, body = http("GET", f"http://127.0.0.1:{PORT}/api/memory?classification=Internal")
    check(status == 200 and [r["summary"] for r in body["results"]] == ["The staging codeword is falcon."],
          f"REST: the memory is listed at Internal ({status} {body})")
    status, body = http("GET", f"http://127.0.0.1:{PORT}/api/memory?classification=HIPAA")
    check(status == 200 and body["results"] == [], "REST: nothing at HIPAA")
    status, body = http("GET", f"http://127.0.0.1:{PORT}/api/memory?classification=Internal", user="other@example.com")
    check(status == 200 and body["results"] == [], "REST: another user sees nothing")
    status, _ = http("GET", f"http://127.0.0.1:{PORT}/api/memory")
    check(status == 409, "REST: a level is required while levels are enforced")

    mock_reset()
    out = await turn("memtest=recall word=falcon", level="Internal", use_memory=True)
    check("FOUND" in out and "staging codeword is falcon" in out.split("FOUND", 1)[1],
          "Internal: the memory is found again")

    mock_reset()
    out = await turn("memtest=recall word=falcon", level="HIPAA", use_memory=True)
    tail = out.split("FOUND", 1)[1] if "FOUND" in out else ""
    # The search result echoes the query, so look for the memory itself.
    check("FOUND" in out and "staging codeword" not in tail and '\\"results\\": []' in tail,
          "HIPAA: the Internal memory is never found")

    mock_reset()
    out = await turn("memtest=recall word=falcon", level="Internal", use_memory=False,
                     selected_tools=["atlas_memory_search", "atlas_memory_write"])
    log = mock_log()
    check(not offered(log) and not any(e["nudge"] for e in log),
          "Use memory off: client-named memory tools are stripped and no nudge is sent")

    mock_reset()
    out = await turn("memtest=recall word=falcon", level="Internal", use_memory=True, save_mode="none")
    log = mock_log()
    check(not offered(log) and not any(e["nudge"] for e in log), "incognito: no memory tools and no nudge")
    check("Memory is off in incognito." in out,
          "incognito: the user is told why (" + ",".join(json.loads(t).get("type") for t in out.splitlines()) + ")")

    mock_reset()
    out = await turn("memtest=recall word=falcon", level=None, use_memory=True)
    log = mock_log()
    check(not offered(log), "All Levels: no memory tools")

    print(f"\n{FAILED} failure(s)")
    return FAILED


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(main()) else 0)
