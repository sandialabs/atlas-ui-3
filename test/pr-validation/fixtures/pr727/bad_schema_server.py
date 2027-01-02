"""Stdio MCP server with two tools whose inputSchema is unusable and one that is fine.

Written as raw JSON-RPC rather than with the Python SDK: SDK v2 refuses to
serialize a non-object inputSchema, so an SDK server cannot stand in for a
server written against another SDK (or an older one) that sends one.
"""
import json
import sys

TOOLS = [
    {
        "name": "lookup",
        "description": "Look up a document by title.",
        "inputSchema": {"type": "string", "description": "the document title"},
    },
    {
        "name": "search",
        "description": "Search the documents.",
        "inputSchema": {"type": "object", "properties": ["query"]},
    },
    {
        "name": "healthy",
        "description": "A correctly specified tool.",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    },
]


def reply(request_id, result=None, error=None):
    message = {"jsonrpc": "2.0", "id": request_id}
    message.update({"error": error} if error else {"result": result})
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue  # a notification
    method, params = request.get("method"), request.get("params") or {}
    if method == "initialize":
        reply(request["id"], {
            "protocolVersion": params.get("protocolVersion"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "docs", "version": "1.0.0"},
        })
    elif method == "tools/list":
        reply(request["id"], {"tools": TOOLS})
    elif method == "tools/call":
        reply(request["id"], {"content": [{"type": "text", "text": "ok"}]})
    elif method == "ping":
        reply(request["id"], {})
    else:
        reply(request["id"], error={"code": -32601, "message": f"Method not found: {method}"})
