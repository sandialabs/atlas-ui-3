"""Issue #1333, end to end against a running server.

Discovery: the config API lists every resource the user is authorized for,
whatever the security level, with the classifications a client needs to show
the incompatible ones disabled -- and nothing about a resource the user is
not authorized for.

Enforcement: a turn that names a level-restricted or unauthorized resource is
refused by the server, whatever a client displays.
"""

import asyncio
import json
import os
import sys
import urllib.request

import websockets

PORT = os.environ["ATLAS_PORT"]
BASE = f"http://127.0.0.1:{PORT}"
HEADERS = {"X-User-Email": "test@test.com"}
HIDDEN = "HIDDEN-FROM-UNAUTHORIZED-USERS"
CLOSED = ("closed-model", "closed_calc", "closed_rag")

failures = []


def check(ok, label):
    print(f"  {'PASSED' if ok else 'FAILED'}: {label}")
    if not ok:
        failures.append(label)


def get(path):
    request = urllib.request.Request(BASE + path, headers=HEADERS)
    with urllib.request.urlopen(request, timeout=60) as response:
        text = response.read().decode()
    return json.loads(text), text


def discovery():
    listings = {}
    for query in ("", "?compliance_level=Public", "?compliance_level=Internal"):
        body, text = get("/api/config" + query)
        models = {m["name"]: m.get("allowed_data_classifications") for m in body["models"]}
        tools = {
            t["server"]: t.get("allowed_data_classifications")
            for t in body["tools"] if t["server"] != "atlas"
        }
        label = query or "(no level)"
        check(
            models == {
                "public-model": ["Public"],
                "internal-model": ["Internal"],
                "both-model": ["Public", "Internal"],
            },
            f"/api/config{label}: every authorized model listed with its classifications",
        )
        check(
            tools == {"public_calc": ["Public"], "internal_calc": ["Internal"]},
            f"/api/config{label}: every authorized MCP server listed with its classifications",
        )
        check(
            not any(name in text for name in CLOSED) and HIDDEN not in text,
            f"/api/config{label}: no name or metadata of an unauthorized resource",
        )
        listings[query] = (models, tools)

    body, text = get("/api/config")
    sources = {
        f"{server['server']}:{source['id']}": source.get("allowedDataClassifications")
        for server in body["rag_servers"] for source in server["sources"]
    }
    by_level = {tuple(v) for v in sources.values()}
    check(
        {"mixed_rag", "internal_rag"} == {key.split(":")[0] for key in sources},
        "/api/config: both authorized RAG servers discoverable, the closed one absent",
    )
    check(
        ("Public",) in by_level and ("Internal",) in by_level,
        "/api/config: data sources of both levels listed with their classifications",
    )

    shell, shell_text = get("/api/config/shell")
    check(
        [m["name"] for m in shell["models"]] == ["public-model", "internal-model", "both-model"]
        and not any(name in shell_text for name in CLOSED) and HIDDEN not in shell_text,
        "/api/config/shell: same model list, nothing about the unauthorized model",
    )

    status, status_text = get("/api/mcp/auth/status")
    check(
        not any(name in status_text for name in CLOSED) and HIDDEN not in status_text,
        "/api/mcp/auth/status: nothing about the unauthorized server",
    )
    return sources


async def turn(ws, **fields):
    """Send one chat turn; return the frame that settles it."""
    await ws.send(json.dumps({"type": "chat", "content": "hello", "save_mode": "none", **fields}))
    async with asyncio.timeout(60):
        while True:
            frame = json.loads(await ws.recv())
            if frame.get("type") in ("error", "chat_response", "response_complete"):
                return frame


async def enforcement(sources):
    internal_source = next(k for k, v in sources.items() if v == ["Internal"])
    cases = [
        ("a model the level does not permit",
         {"model": "internal-model", "compliance_level_filter": "Public"}),
        ("an MCP tool whose server the level does not permit",
         {"model": "public-model", "compliance_level_filter": "Public",
          "selected_tools": ["internal_calc_evaluate"]}),
        ("a data source the level does not permit",
         {"model": "public-model", "compliance_level_filter": "Public",
          "selected_data_sources": [internal_source]}),
        ("a model the user is not authorized for",
         {"model": "closed-model", "compliance_level_filter": "Public"}),
    ]
    for label, fields in cases:
        async with websockets.connect(f"ws://127.0.0.1:{PORT}/ws", additional_headers=HEADERS) as ws:
            frame = await turn(ws, **fields)
        refused = frame.get("type") == "error"
        message = str(frame.get("message") or frame.get("error") or frame)
        check(refused, f"server refuses a turn naming {label}: {message[:110]}")
        check(HIDDEN not in json.dumps(frame), f"the refusal for {label} leaks no hidden metadata")


def main():
    print("Discovery")
    sources = discovery()
    print("Enforcement")
    asyncio.run(enforcement(sources))
    if failures:
        print(f"{len(failures)} check(s) failed")
        sys.exit(1)


main()
