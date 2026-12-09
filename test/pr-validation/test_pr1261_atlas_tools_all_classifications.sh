#!/bin/bash
# Test script for issue #1261: the built-in ATLAS tools are permitted under
# every data classification, and the tools panel says so.
#
# Test plan (each phase starts the real backend with a different environment):
# A. Compliance levels on:
#    - /api/config describes the built-in `atlas` server as permitted for all
#      classifications (all_data_classifications: true), lists every level
#      from /api/compliance-levels as allowed, and no longer pins it to
#      compliance_level "Public"
#    - the server is still listed when the config is fetched at a strict level
# B. Compliance levels off: the flag stays, but there is no level list
# Then the classification-policy and config unit tests, the frontend tests
# for the badge, and the backend unit test suite.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
ATLAS_DIR="$PROJECT_ROOT/atlas"

RED='\033[0;31m'
GREEN='\033[0;32m'
NC='\033[0m'

PASSED=0
FAILED=0

print_header() {
    echo ""
    echo "=========================================="
    echo "$1"
    echo "=========================================="
}

print_result() {
    if [ $1 -eq 0 ]; then
        echo -e "${GREEN}PASSED${NC}: $2"
        PASSED=$((PASSED + 1))
    else
        echo -e "${RED}FAILED${NC}: $2"
        FAILED=$((FAILED + 1))
    fi
}

cd "$PROJECT_ROOT"
if [ -f "$PROJECT_ROOT/.venv/bin/activate" ]; then
    source "$PROJECT_ROOT/.venv/bin/activate"
fi
export PYTHONPATH="$PROJECT_ROOT"

WORK_DIR=$(mktemp -d -t atlas-pr1261-XXXXXX)
CONFIG_DIR="$WORK_DIR/config"
LOG_DIR="$WORK_DIR/logs"
mkdir -p "$CONFIG_DIR" "$LOG_DIR"
echo '{}' > "$CONFIG_DIR/mcp.json"
BACKEND_PID=""
trap 'kill $BACKEND_PID 2>/dev/null || true; rm -rf "$WORK_DIR"' EXIT

PORT=8197
if curl -s "http://127.0.0.1:$PORT/" > /dev/null 2>&1; then
    echo "FAILED: Port $PORT is already in use by another process"
    exit 1
fi
API="http://127.0.0.1:$PORT"
USER_HDR="X-User-Email: test@test.com"

export ATLAS_HOST="127.0.0.1"
export APP_CONFIG_DIR="$CONFIG_DIR"
export APP_LOG_DIR="$LOG_DIR"
export USE_MOCK_S3=true
export DEBUG_MODE=true
export ENVIRONMENT=development
export FEATURE_CHAT_HISTORY_ENABLED=false
export FEATURE_TOOLS_ENABLED=true
export FEATURE_COMPLIANCE_LEVEL_REQUIRED=false
# Self-contained: no .env is read, so local settings cannot change the result.
export PYTHON_DOTENV_DISABLED=1
export MCP_TOKEN_ENCRYPTION_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export CAPABILITY_TOKEN_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export PORT=$PORT

stop_backend() {
    if [ -n "$BACKEND_PID" ]; then
        kill $BACKEND_PID 2>/dev/null || true
        wait $BACKEND_PID 2>/dev/null || true
        BACKEND_PID=""
    fi
}

# start_backend NAME=VALUE ...
start_backend() {
    stop_backend
    for pair in "$@"; do
        export "$pair"
    done
    (cd "$ATLAS_DIR" && exec python main.py) > "$WORK_DIR/backend.log" 2>&1 &
    BACKEND_PID=$!
    for i in $(seq 1 90); do
        if ! kill -0 $BACKEND_PID 2>/dev/null; then
            echo "FAILED: Backend exited unexpectedly; log tail:"
            tail -30 "$WORK_DIR/backend.log"
            exit 1
        fi
        curl -sf "$API/api/health" > /dev/null 2>&1 && return 0
        sleep 1
    done
    echo "FAILED: Backend did not become ready; log tail:"
    tail -30 "$WORK_DIR/backend.log"
    exit 1
}

# --- A. Compliance levels on --------------------------------------------------
print_header "A. Compliance levels on"
start_backend FEATURE_COMPLIANCE_LEVELS_ENABLED=true
curl -s -H "$USER_HDR" "$API/api/compliance-levels" > "$WORK_DIR/levels.json"
curl -s -H "$USER_HDR" "$API/api/config" > "$WORK_DIR/config.json"
python3 - "$WORK_DIR/levels.json" "$WORK_DIR/config.json" <<'PY'
import json, sys
levels = json.load(open(sys.argv[1]))["all_level_names"]
tools = json.load(open(sys.argv[2]))["tools"]
atlas = next(t for t in tools if t["server"] == "atlas")
assert len(levels) > 1, levels
assert atlas["all_data_classifications"] is True, atlas
assert atlas["allowed_data_classifications"] == levels, (atlas, levels)
assert atlas["compliance_level"] is None, atlas
print("atlas allowed_data_classifications:", atlas["allowed_data_classifications"])
PY
print_result $? "atlas server is permitted for every configured classification, not pinned to Public"

LAST_LEVEL=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['all_level_names'][-1])" "$WORK_DIR/levels.json")
curl -s -H "$USER_HDR" "$API/api/config?compliance_level=$LAST_LEVEL" | python3 -c "
import sys, json
tools = json.load(sys.stdin)['tools']
assert any(t['server'] == 'atlas' and 'canvas' in t['tools'] for t in tools), tools
"
print_result $? "atlas server is still listed at level $LAST_LEVEL"

# --- B. Compliance levels off -------------------------------------------------
print_header "B. Compliance levels off"
start_backend FEATURE_COMPLIANCE_LEVELS_ENABLED=false
curl -s -H "$USER_HDR" "$API/api/config" | python3 -c "
import sys, json
atlas = next(t for t in json.load(sys.stdin)['tools'] if t['server'] == 'atlas')
assert atlas['all_data_classifications'] is True, atlas
assert atlas['allowed_data_classifications'] is None, atlas
assert atlas['compliance_level'] is None, atlas
"
print_result $? "Without levels, atlas keeps the flag and lists no levels"
stop_backend

# --- Unit tests ------------------------------------------------------------------
print_header "Classification policy and config unit tests"
(cd "$ATLAS_DIR" && python -m pytest -q tests/test_tool_details_in_config.py \
    tests/test_classification_policy.py tests/test_classification_enforcement_paths.py) > "$WORK_DIR/focused.log" 2>&1
RC=$?
tail -3 "$WORK_DIR/focused.log"
print_result $RC "Focused backend tests"

if [ -d "$PROJECT_ROOT/frontend/node_modules" ]; then
    print_header "Frontend badge tests"
    (cd "$PROJECT_ROOT/frontend" && npx vitest run src/test/compliance-display.test.js src/test/tools-panel.test.jsx src/test/atlas-server-compliance-filter.test.jsx) > "$WORK_DIR/frontend.log" 2>&1
    RC=$?
    grep -E "Tests +[0-9]" "$WORK_DIR/frontend.log" | tail -1
    print_result $RC "Frontend badge tests"
fi

print_header "Backend unit tests"
"$PROJECT_ROOT/test/run_tests.sh" backend > "$WORK_DIR/unit.log" 2>&1
RC=$?
tail -3 "$WORK_DIR/unit.log"
print_result $RC "Backend unit tests"

echo ""
echo "Passed: $PASSED | Failed: $FAILED"
[ $FAILED -eq 0 ] && exit 0 || exit 1
