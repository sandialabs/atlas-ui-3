#!/bin/bash
# Test script for PR #1350: tools return FastMCP's Image type and the pictures
# reach the canvas and the model.
#
# Starts a real backend with the image_demo example config and a mock vision
# model, runs one agent turn that calls every image_demo tool, and checks
# (fixtures/pr1350/scenario.py) the canvas events, the image downloads and what
# the model received. Then runs the unit tests and the backend suite.
#
# PYTEST_ARGS="-n 6" runs the backend suite in parallel.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
FIXTURES="$SCRIPT_DIR/fixtures/pr1350"

PASSED=0
FAILED=0
print_result() {
    if [ "$1" -eq 0 ]; then
        echo "PASSED: $2"; PASSED=$((PASSED + 1))
    else
        echo "FAILED: $2"; FAILED=$((FAILED + 1))
    fi
}

free_port() { python - <<'PY'
import socket
s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()
PY
}

cd "$PROJECT_ROOT" || exit 1
# shellcheck disable=SC1091
source .venv/bin/activate
export PYTHONPATH="$PROJECT_ROOT"

WORK="$(mktemp -d)"
MOCK_PID=""
BACKEND_PID=""
trap 'kill $MOCK_PID $BACKEND_PID 2>/dev/null; rm -rf "$WORK"' EXIT

MOCK_LLM_PORT="${MOCK_LLM_PORT:-$(free_port)}"
ATLAS_PORT="${ATLAS_PORT:-$(free_port)}"
export MOCK_LLM_PORT ATLAS_PORT
mkdir -p "$WORK/config" "$WORK/logs"
cp atlas/config/mcp-example-configs/mcp-image_demo.json "$WORK/config/mcp.json"
echo '{}' > "$WORK/config/rag-sources.json"
sed "s/__MOCK_LLM_PORT__/$MOCK_LLM_PORT/" "$FIXTURES/llmconfig.yml" > "$WORK/config/llmconfig.yml"

python "$FIXTURES/mock_llm.py" > "$WORK/mock.log" 2>&1 &
MOCK_PID=$!
cd "$PROJECT_ROOT/atlas" || exit 1
DEBUG_MODE=true USE_MOCK_S3=true BACKEND_PUBLIC_URL="http://127.0.0.1:$ATLAS_PORT" APP_CONFIG_DIR="$WORK/config" APP_LOG_DIR="$WORK/logs" \
    FEATURE_TOOLS_ENABLED=true FEATURE_AGENT_MODE_AVAILABLE=true FEATURE_RAG_ENABLED=false \
    FEATURE_CHAT_HISTORY_ENABLED=false FEATURE_WORKSPACES_ENABLED=false \
    FEATURE_COMPLIANCE_LEVELS_ENABLED=false \
    REQUIRE_TOOL_APPROVAL_BY_DEFAULT=false FORCE_TOOL_APPROVAL_GLOBALLY=false \
    python -m uvicorn main:app --host 127.0.0.1 --port "$ATLAS_PORT" > "$WORK/backend.log" 2>&1 &
BACKEND_PID=$!
cd "$PROJECT_ROOT" || exit 1

for _ in $(seq 1 60); do
    curl -sf "http://127.0.0.1:$ATLAS_PORT/api/health" > /dev/null 2>&1 \
        && curl -sf "http://127.0.0.1:$MOCK_LLM_PORT/health" > /dev/null 2>&1 && break
    sleep 1
done
curl -sf "http://127.0.0.1:$ATLAS_PORT/api/health" > /dev/null 2>&1
print_result $? "backend is up"

python "$FIXTURES/scenario.py"
SCENARIO_RC=$?
[ $SCENARIO_RC -eq 0 ] || tail -40 "$WORK/backend.log"
print_result $SCENARIO_RC "every image_demo tool, end to end"

# Keeps the servers up for a look in the browser: HOLD=1 ATLAS_PORT=8123 bash <this script>
if [ -n "${HOLD:-}" ]; then
    echo "Backend on http://127.0.0.1:$ATLAS_PORT (Ctrl-C to stop)"
    wait "$BACKEND_PID"
    exit 0
fi

python -m pytest atlas/tests/test_mcp_fastmcp_image_return.py atlas/tests/test_mcp_image_content.py -q -p no:cacheprovider
print_result $? "image unit and integration tests"

./test/run_tests.sh backend > "$WORK/suite.log" 2>&1
SUITE_RC=$?
grep -E "^(FAILED|ERROR) " "$WORK/suite.log"
tail -3 "$WORK/suite.log"
print_result $SUITE_RC "backend test suite"

echo ""
echo "Passed: $PASSED  Failed: $FAILED"
[ "$FAILED" -eq 0 ]
