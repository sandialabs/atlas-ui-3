#!/bin/bash
# Test script for PR #1285: built-in memory partitioned by compliance level.
#
# Starts a real backend (compliance levels and memory enabled, DuckDB chat
# history) with a scripted OpenAI-compatible mock model that calls the
# built-in memory tools, then checks end to end:
#   1. "Use memory" on at Internal: every memory tool and the nudge reach the
#      model, and a memory is saved and found again.
#   2. The Internal memory is never found at HIPAA, and REST shows it only at
#      Internal and only to its owner; REST requires a level.
#   3. "Use memory" off (even with memory tool names selected by the client),
#      incognito and "All Levels": no memory tool and no nudge reach the model.
#   4. The memory unit tests and the full backend suite.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
FIXTURES="$SCRIPT_DIR/fixtures/pr1285"

GREEN='\033[0;32m'
RED='\033[0;31m'
NC='\033[0m'
PASSED=0
FAILED=0

print_result() {
    if [ "$1" -eq 0 ]; then
        echo -e "${GREEN}PASSED${NC}: $2"; PASSED=$((PASSED + 1))
    else
        echo -e "${RED}FAILED${NC}: $2"; FAILED=$((FAILED + 1))
    fi
}
print_header() { echo ""; echo "=========================================="; echo "$1"; echo "=========================================="; }

free_port() { python - <<'PY'
import socket
s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()
PY
}

cd "$PROJECT_ROOT" || exit 1
source .venv/bin/activate

WORK="$(mktemp -d)"
export MOCK_LLM_PORT="$(free_port)"
export ATLAS_PORT="$(free_port)"
trap 'kill $MOCK_PID $BACKEND_PID 2>/dev/null; rm -rf "$WORK"' EXIT

print_header "Starting scripted mock model on :$MOCK_LLM_PORT and backend on :$ATLAS_PORT"
python "$FIXTURES/mock_llm.py" > "$WORK/mock.log" 2>&1 &
MOCK_PID=$!
mkdir -p "$WORK/config" "$WORK/data" "$WORK/logs"
cp "$FIXTURES/mcp.json" "$WORK/config/"
# model_url gets no env substitution, so the port is written in here.
sed "s/__MOCK_LLM_PORT__/$MOCK_LLM_PORT/" "$FIXTURES/llmconfig.yml" > "$WORK/config/llmconfig.yml"

(
  cd "$PROJECT_ROOT/atlas" && \
  exec env DEBUG_MODE=true \
  FEATURE_CHAT_HISTORY_ENABLED=true FEATURE_MEMORY_ENABLED=true \
  FEATURE_COMPLIANCE_LEVELS_ENABLED=true FEATURE_COMPLIANCE_LEVEL_REQUIRED=false \
  FEATURE_AGENT_MODE_AVAILABLE=true FEATURE_TOOLS_ENABLED=true \
  FEATURE_RAG_ENABLED=false FEATURE_WORKSPACES_ENABLED=false \
  USE_MOCK_S3=true LLM_MAX_RETRIES=0 \
  CHAT_HISTORY_DB_URL="duckdb:///$WORK/data/chat_history.db" APP_LOG_DIR="$WORK/logs" \
  APP_CONFIG_DIR="$WORK/config" PYTHONPATH="$PROJECT_ROOT" \
  python -m uvicorn main:app --host 127.0.0.1 --port "$ATLAS_PORT" > "$WORK/backend.log" 2>&1
) &
BACKEND_PID=$!

for _ in $(seq 1 60); do
    curl -sf "http://127.0.0.1:$ATLAS_PORT/api/health" > /dev/null 2>&1 && break
    sleep 1
done
curl -sf "http://127.0.0.1:$ATLAS_PORT/api/health" > /dev/null 2>&1
print_result $? "backend is up"
curl -sf "http://127.0.0.1:$MOCK_LLM_PORT/health" > /dev/null 2>&1
print_result $? "scripted mock model is up"

curl -s "http://127.0.0.1:$ATLAS_PORT/api/config/shell" -H "X-User-Email: owner@example.com" \
  | python -c "import json,sys; sys.exit(0 if json.load(sys.stdin)['features']['memory'] is True else 1)"
print_result $? "/api/config/shell reports features.memory"

print_header "Built-in memory, end to end"
SCENARIO_OUT="$(PYTHONPATH="$PROJECT_ROOT" python "$FIXTURES/scenario.py" 2>&1)"
SCENARIO_RC=$?
echo "$SCENARIO_OUT"
if [ $SCENARIO_RC -ne 0 ]; then
    echo "--- backend log tail ---"; tail -40 "$WORK/backend.log"
fi
print_result $SCENARIO_RC "end-to-end scenario"

print_header "Memory unit tests"
(cd "$PROJECT_ROOT/atlas" && PYTHONPATH="$PROJECT_ROOT" python -m pytest -q \
    tests/test_memory_store.py tests/test_memory_turn_gating.py \
    tests/test_memory_orchestrator.py tests/test_memory_routes.py 2>&1 | tail -2)
print_result ${PIPESTATUS[0]} "memory unit tests"

print_header "Backend unit suite"
PYTEST_OUT="$(./test/run_tests.sh backend 2>&1)"
PYTEST_RC=$?
echo "$PYTEST_OUT" | tail -3
print_result $PYTEST_RC "backend unit tests"

print_header "Multi-replica harness"
# The PR changes per-turn handling in atlas/application/chat/service.py and
# atlas/main.py, so the AGENTS.md horizontal-scaling gate applies: two real
# replicas sharing Redis and PostgreSQL (throwaway podman containers).
MR_LOG="$WORK/multireplica.log"
bash "$PROJECT_ROOT/test/multireplica_tests.sh" > "$MR_LOG" 2>&1
MR_RC=$?
grep -E "^=+ .*(passed|failed|error)" "$MR_LOG" | tail -1
if [ $MR_RC -ne 0 ]; then
    echo "--- multi-replica log tail ---"; tail -40 "$MR_LOG"
fi
print_result $MR_RC "multi-replica harness"

print_header "Summary"
echo "Passed: $PASSED  Failed: $FAILED"
[ "$FAILED" -eq 0 ]
