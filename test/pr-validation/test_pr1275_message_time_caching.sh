#!/bin/bash
# Test script for issue #1275: the system prompt no longer carries a per-turn
# timestamp; the time rides on the user messages so prompt caching works.
#
# Test plan (real chat turns through AtlasClient -> LiteLLM -> mocks/llm-mock):
# - The system prompt that reaches the model is byte-identical across turns and
#   carries no timestamp.
# - The latest user message starts with a <message_time> tag; after a 40-minute
#   gap the tag includes the elapsed-time note; earlier user messages keep tags.
# - The whole previous request is a byte-identical prefix of the next request.
# - TIME_INJECTION_ENABLED=false sends no time tag at all.
# - Unit tests: atlas/tests/test_message_time.py and the prompt-layout suites,
#   then the full backend suite.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
FIXTURES="$SCRIPT_DIR/fixtures/pr1275"
SCRATCH_DIR="$(mktemp -d)"

RED='\033[0;31m'
GREEN='\033[0;32m'
NC='\033[0m'
PASSED=0
FAILED=0
MOCK_PID=""

print_result() {
    if [ "$1" -eq 0 ]; then
        echo -e "${GREEN}PASSED${NC}: $2"
        PASSED=$((PASSED + 1))
    else
        echo -e "${RED}FAILED${NC}: $2"
        FAILED=$((FAILED + 1))
    fi
}

cleanup() {
    [ -n "$MOCK_PID" ] && kill "$MOCK_PID" 2>/dev/null
    rm -rf "$SCRATCH_DIR"
}
trap cleanup EXIT

cd "$PROJECT_ROOT"
if [ -f "$PROJECT_ROOT/.venv/bin/activate" ]; then
    # shellcheck disable=SC1091
    source "$PROJECT_ROOT/.venv/bin/activate"
fi
export PYTHONPATH="$PROJECT_ROOT"

echo "=== Issue #1275 validation: time on user messages, cacheable system prompt ==="

MOCK_PORT="${MOCK_LLM_PORT:-8275}"
MOCK_URL="http://127.0.0.1:${MOCK_PORT}"
if curl -s "$MOCK_URL/health" >/dev/null 2>&1; then
    echo -e "${RED}FAILED${NC}: port $MOCK_PORT already in use (set MOCK_LLM_PORT)"
    exit 1
fi

mkdir -p "$SCRATCH_DIR/config" "$SCRATCH_DIR/logs"
cat > "$SCRATCH_DIR/config/llmconfig.yml" <<YAML
models:
  mock-model:
    model_url: "${MOCK_URL}/v1"
    model_name: "openai/mock-model"
    api_key: "mock-key"
YAML
echo '{}' > "$SCRATCH_DIR/config/mcp.json"
echo '{}' > "$SCRATCH_DIR/config/rag-sources.json"

MOCK_LLM_PORT="$MOCK_PORT" python "$PROJECT_ROOT/mocks/llm-mock/main.py" > "$SCRATCH_DIR/mock.log" 2>&1 &
MOCK_PID=$!
for _ in $(seq 1 30); do
    curl -sf "$MOCK_URL/health" >/dev/null 2>&1 && break
    sleep 0.5
done
curl -sf "$MOCK_URL/health" >/dev/null 2>&1
print_result $? "mock LLM is up on port $MOCK_PORT"

run_turns() {
    # $1 = TIME_INJECTION_ENABLED value, $2 = expectation (on|off)
    env APP_CONFIG_DIR="$SCRATCH_DIR/config" APP_LOG_DIR="$SCRATCH_DIR/logs" \
        USE_MOCK_S3=true FEATURE_TOOLS_ENABLED=false FEATURE_RAG_ENABLED=false \
        FEATURE_CHAT_HISTORY_ENABLED=false SESSION_REPOSITORY_TYPE=memory \
        SYSTEM_PROMPT_TIMEZONE=UTC SYSTEM_PROMPT_TIME_REFRESH_MINUTES=5 \
        TIME_INJECTION_ENABLED="$1" \
        python "$FIXTURES/two_turns.py" "$MOCK_URL" "$2" 2>"$SCRATCH_DIR/turns-$2.err"
}

echo "--- TIME_INJECTION_ENABLED=true (default) ---"
rc=0
run_turns true on || rc=$?
[ $rc -ne 0 ] && tail -20 "$SCRATCH_DIR/turns-on.err"
print_result $rc "real chat turns with time injection on"

echo "--- TIME_INJECTION_ENABLED=false ---"
rc=0
run_turns false off || rc=$?
[ $rc -ne 0 ] && tail -20 "$SCRATCH_DIR/turns-off.err"
print_result $rc "real chat turns with time injection off"

rc=0
python -m pytest atlas/tests/test_message_time.py atlas/tests/test_system_prompt_loading.py \
    atlas/tests/test_team_prompt_precedence.py -q -p no:cacheprovider >"$SCRATCH_DIR/pytest.log" 2>&1 || rc=$?
[ $rc -ne 0 ] && tail -20 "$SCRATCH_DIR/pytest.log"
print_result $rc "unit tests: message time, system prompt loading, team prompt layout"

# Backend suite (test/pr-validation/README.md: final validation step).
rc=0
./test/run_tests.sh backend >"$SCRATCH_DIR/backend.log" 2>&1 || rc=$?
[ $rc -ne 0 ] && tail -30 "$SCRATCH_DIR/backend.log"
print_result $rc "backend test suite (./test/run_tests.sh backend)"

echo ""
echo "=========================================="
echo "Issue #1275 validation: $PASSED passed, $FAILED failed"
echo "=========================================="
exit $FAILED
