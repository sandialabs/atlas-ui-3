#!/usr/bin/env bash
# Test script for PR #1336 (issue #1333): show security-level-restricted
# resources as disabled rather than hidden.
#
# What this validates end to end, against a real server with compliance
# levels on, three models, three MCP servers and three RAG servers (one of
# each closed to the test user by its `groups`):
# - /api/config, /api/config/shell and /api/mcp/auth/status list every
#   resource the user is authorized for, at every security level, with the
#   classifications the UI needs to show the incompatible ones disabled.
# - None of those responses carries the name or metadata of a resource the
#   user is not authorized to discover.
# - The server refuses, over the real WebSocket, a turn that names a model,
#   MCP tool or data source the level does not permit, and a model the user
#   is not authorized for -- whatever a client displays.
# - The frontend lists restricted resources disabled with the fixed
#   explanation, blocks selecting them, and announces what a level change
#   deselected (vitest).
#
# Starts its own uvicorn on a free port; it does not use agent_start.sh, so
# other Atlas servers on the machine are left alone.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
FIXTURES="$SCRIPT_DIR/fixtures/pr1336"

PASSED=0
FAILED=0

print_header() { echo ""; echo "=== $1 ==="; }
print_result() {
    if [ "$1" -eq 0 ]; then
        echo "  PASSED: $2"; PASSED=$((PASSED + 1))
    else
        echo "  FAILED: $2"; FAILED=$((FAILED + 1))
    fi
}

echo "=== PR #1336 Validation: security-level-restricted resources are disabled, not hidden ==="

if [ -f "$PROJECT_ROOT/.venv/bin/activate" ]; then
    # shellcheck disable=SC1091
    source "$PROJECT_ROOT/.venv/bin/activate"
fi
export PYTHONPATH="$PROJECT_ROOT"
cd "$PROJECT_ROOT"

free_port() {
    python - <<'PY'
import socket
with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    print(sock.getsockname()[1])
PY
}

WORK="$(mktemp -d)"
BACKEND_PID=""
RAG_PID=""
cleanup() {
    [ -n "$BACKEND_PID" ] && kill "$BACKEND_PID" 2>/dev/null
    [ -n "$RAG_PID" ] && kill "$RAG_PID" 2>/dev/null
    wait 2>/dev/null
    rm -rf "$WORK"
}
trap cleanup EXIT

export ATLAS_PORT="$(free_port)"
export ATLAS_RAG_MOCK_PORT="$(free_port)"
mkdir -p "$WORK/config" "$WORK/data" "$WORK/logs"
cp "$FIXTURES/llmconfig.yml" "$FIXTURES/mcp.json" "$WORK/config/"
sed "s/__RAG_MOCK_PORT__/$ATLAS_RAG_MOCK_PORT/" "$FIXTURES/rag-sources.json" > "$WORK/config/rag-sources.json"

print_header "Starting RAG mock on :$ATLAS_RAG_MOCK_PORT and backend on :$ATLAS_PORT"
(cd "$PROJECT_ROOT/mocks/atlas-rag-api-mock" && python main.py > "$WORK/rag.log" 2>&1) &
RAG_PID=$!
(
  cd "$PROJECT_ROOT/atlas" && \
  DEBUG_MODE=true \
  FEATURE_COMPLIANCE_LEVELS_ENABLED=true FEATURE_COMPLIANCE_LEVEL_REQUIRED=false \
  FEATURE_TOOLS_ENABLED=true FEATURE_RAG_ENABLED=true FEATURE_ATLAS_RAG_TOOLS_ENABLED=false \
  FEATURE_CHAT_HISTORY_ENABLED=false FEATURE_WORKSPACES_ENABLED=false \
  FEATURE_USER_SETTINGS_SYNC_ENABLED=false USE_MOCK_S3=true \
  CHAT_HISTORY_DB_URL="duckdb:///$WORK/data/chat_history.db" APP_LOG_DIR="$WORK/logs" \
  APP_CONFIG_DIR="$WORK/config" PYTHONPATH="$PROJECT_ROOT" \
  exec python -m uvicorn main:app --host 127.0.0.1 --port "$ATLAS_PORT" > "$WORK/backend.log" 2>&1
) &
BACKEND_PID=$!

for _ in $(seq 1 90); do
    curl -sf "http://127.0.0.1:$ATLAS_PORT/api/health" > /dev/null 2>&1 && break
    sleep 1
done
curl -sf "http://127.0.0.1:$ATLAS_PORT/api/health" > /dev/null 2>&1
print_result $? "backend is up"
curl -sf "http://127.0.0.1:$ATLAS_RAG_MOCK_PORT/health" > /dev/null 2>&1
print_result $? "RAG mock is up"

print_header "Discovery and server-side enforcement, end to end"
SCENARIO_OUT="$(python "$FIXTURES/scenario.py" 2>&1)"
SCENARIO_RC=$?
echo "$SCENARIO_OUT"
if [ $SCENARIO_RC -ne 0 ]; then
    echo "--- backend log tail ---"; tail -40 "$WORK/backend.log"
fi
print_result $SCENARIO_RC "end-to-end scenario"

print_header "Backend contract tests"
(cd "$PROJECT_ROOT/atlas" && python -m pytest -q \
    tests/test_security_level_restricted_discovery.py tests/test_classification_policy.py 2>&1 | tail -3)
print_result "${PIPESTATUS[0]}" "restricted resources listed, unauthorized ones absent, crafted turns refused"

print_header "Frontend: disabled rows, fixed explanation, deselection notice"
if [ -d "$PROJECT_ROOT/frontend/node_modules" ]; then
    (cd "$PROJECT_ROOT/frontend" && npx vitest run \
        src/test/compliance-access.test.js \
        src/test/model-selector-compliance.test.jsx \
        src/test/gateway-model-picker.test.jsx \
        src/test/rag-panel-model-compliance.test.jsx \
        src/test/atlas-server-compliance-filter.test.jsx \
        src/test/chat-bar-controls.test.jsx \
        src/test/tools-panel.test.jsx \
        src/test/compliance-filter-selections.test.jsx 2>&1 | tail -6)
    print_result "${PIPESTATUS[0]}" "frontend security-level tests"
else
    echo "  SKIPPED: frontend/node_modules missing (run: cd frontend && npm ci)"
    FAILED=$((FAILED + 1))
fi

print_header "Backend unit suite"
PYTEST_OUT="$(./test/run_tests.sh backend 2>&1)"
PYTEST_RC=$?
echo "$PYTEST_OUT" | tail -3
print_result $PYTEST_RC "backend unit suite"

echo ""
echo "=== Summary: $PASSED passed, $FAILED failed ==="
[ "$FAILED" -eq 0 ]
