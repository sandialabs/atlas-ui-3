#!/bin/bash
# PR #1354: aiohttp security update and TruffleHog 3.101.0.
# Checks that uv.lock carries a patched aiohttp and matches pyproject.toml, that
# LiteLLM (which brings aiohttp in) still completes plain and streamed requests
# over its aiohttp transport, and that the security workflow pins are consistent.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

PASSED=0
FAILED=0

print_result() {
    if [ "$1" -eq 0 ]; then
        echo -e "\033[0;32mPASSED\033[0m: $2"
        PASSED=$((PASSED + 1))
    else
        echo -e "\033[0;31mFAILED\033[0m: $2"
        FAILED=$((FAILED + 1))
    fi
}

cd "$PROJECT_ROOT" || exit 1
if [ ! -f .venv/bin/activate ]; then
    echo "No .venv in $PROJECT_ROOT. Create it with: uv sync --frozen --all-extras"
    exit 1
fi
source .venv/bin/activate
export PYTHONPATH="$PROJECT_ROOT"

python - <<'PY'
import sys
import tomllib
from importlib.metadata import version

from packaging.version import Version

with open("uv.lock", "rb") as handle:
    locked = [p["version"] for p in tomllib.load(handle)["package"] if p["name"] == "aiohttp"]
print(f"aiohttp: locked {locked}, installed {version('aiohttp')}")
versions = [*locked, version("aiohttp")]
sys.exit(not locked or any(Version(v) < Version("3.14.4") for v in versions))
PY
print_result $? "locked and installed aiohttp are 3.14.4 or later"

uv lock --check
print_result $? "uv.lock matches pyproject.toml"

LITELLM_LOCAL_MODEL_COST_MAP=True timeout 120 python - <<'PY'
import asyncio
import json

import litellm
from aiohttp import web


async def completions(request):
    body = await request.json()
    base = {"id": "1", "created": 1, "model": "demo"}
    if not body.get("stream"):
        return web.json_response({**base, "object": "chat.completion", "choices": [
            {"index": 0, "finish_reason": "stop",
             "message": {"role": "assistant", "content": "hello"}}]})
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await response.prepare(request)
    for delta, reason in (({"role": "assistant", "content": "hel"}, None),
                          ({"content": "lo"}, None), ({}, "stop")):
        chunk = {**base, "object": "chat.completion.chunk",
                 "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
        await response.write(f"data: {json.dumps(chunk)}\n\n".encode())
    await response.write(b"data: [DONE]\n\n")
    return response


async def main():
    # Count requests made by the aiohttp client, so a silent fallback to the
    # httpx transport does not pass as aiohttp coverage.
    import aiohttp
    sent = []
    original = aiohttp.ClientSession._request

    async def counted(self, *args, **kwargs):
        sent.append(args)
        return await original(self, *args, **kwargs)

    aiohttp.ClientSession._request = counted
    app = web.Application()
    app.router.add_post("/v1/chat/completions", completions)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    call = dict(model="openai/demo", api_base=f"http://127.0.0.1:{port}/v1", api_key="unused",
                messages=[{"role": "user", "content": "hi"}])
    plain = await litellm.acompletion(**call)
    assert plain.choices[0].message.content == "hello"
    text = ""
    async for chunk in await litellm.acompletion(stream=True, **call):
        text += chunk.choices[0].delta.content or ""
    assert text == "hello", text
    assert len(sent) == 2, f"expected 2 aiohttp requests, saw {len(sent)}"
    print(f"{len(sent)} requests completed over aiohttp {aiohttp.__version__}")
    await runner.cleanup()


asyncio.run(main())
PY
print_result $? "LiteLLM plain and streamed completions work over aiohttp"

python test/pr-validation/test_pr1178_security_summary.py | tail -1
print_result "${PIPESTATUS[0]}" "security workflow pins are consistent"

echo ""
echo "Results: $PASSED passed, $FAILED failed"
[ "$FAILED" -eq 0 ]
