#!/bin/bash
# Test script for PR #1306: workspaces and per-user settings persist without
# chat history.
#
# Workspaces used to require FEATURE_CHAT_HISTORY_ENABLED; with it off the
# switcher was hidden and nothing persisted. They now live in the configured
# database independently of chat history, and a new per-user settings store
# (/api/user-settings, optimistic concurrency) lets the working context follow
# a user across browsers. This script starts a real backend with
#   FEATURE_CHAT_HISTORY_ENABLED=false FEATURE_WORKSPACES_ENABLED=true
# on a temporary DuckDB file and exercises it over HTTP:
#   1. health reports user_data ok / chat_history disabled
#   2. workspace CRUD, user isolation (404), per-user settings, 409 on a stale
#      version, 422 on unknown keys
#   3. /api/conversations still reports that history is disabled
#   4. restart the server on the same database file: data is still there
#   5. with both features off no database file is created
# Databases live under a mktemp dir only. The backend is started directly (not
# agent_start.sh, which kills every uvicorn on the machine).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
FIXTURES="$SCRIPT_DIR/fixtures/pr1306"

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
BACKEND_PID=""
trap '[ -n "$BACKEND_PID" ] && kill $BACKEND_PID 2>/dev/null; rm -rf "$WORK"' EXIT
mkdir -p "$WORK/logs" "$WORK/data"

# start_backend <chat_history> <workspaces> <db_file> -> sets PORT, BACKEND_PID
start_backend() {
    PORT="$(free_port)"
    (
      cd "$PROJECT_ROOT/atlas" && \
      DEBUG_MODE=true ENVIRONMENT=development \
      FEATURE_CHAT_HISTORY_ENABLED="$1" FEATURE_WORKSPACES_ENABLED="$2" \
      FEATURE_USER_SETTINGS_SYNC_ENABLED=true FEATURE_RAG_ENABLED=false \
      USE_MOCK_S3=true CHAT_HISTORY_DB_URL="duckdb:///$3" APP_LOG_DIR="$WORK/logs" \
      PYTHONPATH="$PROJECT_ROOT" PORT="$PORT" \
      exec python -m uvicorn main:app --host 127.0.0.1 --port "$PORT" > "$WORK/backend-$PORT.log" 2>&1
    ) &
    BACKEND_PID=$!
    for _ in $(seq 1 60); do
        curl -sf "http://127.0.0.1:$PORT/api/health" > /dev/null 2>&1 && break
        sleep 1
    done
    curl -sf "http://127.0.0.1:$PORT/api/health" > /dev/null 2>&1
}

stop_backend() {
    # The subshell exec's uvicorn, so this pid is the server itself and its
    # DuckDB file lock is released before the next start.
    kill "$BACKEND_PID" 2>/dev/null
    wait "$BACKEND_PID" 2>/dev/null
    BACKEND_PID=""
}

DB="$WORK/data/user_data.db"

print_header "Workspaces on, chat history off: first boot"
start_backend false true "$DB"
print_result $? "backend is up"
python "$FIXTURES/scenario.py" write "http://127.0.0.1:$PORT" "$WORK/state.json"
print_result $? "CRUD, isolation, settings versioning, conversations disabled"
[ -s "$DB" ]
print_result $? "database file created under the temp dir"
stop_backend

print_header "Restart on the same database file"
start_backend false true "$DB"
print_result $? "backend is up after restart"
python "$FIXTURES/scenario.py" verify "http://127.0.0.1:$PORT" "$WORK/state.json"
print_result $? "workspaces and settings persisted across the restart"
stop_backend

print_header "Both features off: no database is created"
OFF_DB="$WORK/data/never_created.db"
start_backend false false "$OFF_DB"
print_result $? "backend is up with both features off"
OFF_CODE="$(curl -s -o /dev/null -w '%{http_code}' -H 'X-User-Email: alice@example.com' "http://127.0.0.1:$PORT/api/workspaces")"
[ "$OFF_CODE" = "404" ]
print_result $? "GET /api/workspaces -> 404 when disabled (got $OFF_CODE)"
OFF_CODE="$(curl -s -o /dev/null -w '%{http_code}' -H 'X-User-Email: alice@example.com' "http://127.0.0.1:$PORT/api/user-settings")"
[ "$OFF_CODE" = "404" ]
print_result $? "GET /api/user-settings -> 404 when nothing persistent is enabled (got $OFF_CODE)"
[ ! -e "$OFF_DB" ]
print_result $? "no database file was created"
stop_backend

print_header "Backend unit suite"
PYTEST_OUT="$(bash ./test/atlas_tests.sh 2>&1)"
PYTEST_RC=$?
echo "$PYTEST_OUT" | tail -3
print_result $PYTEST_RC "Backend unit tests"

echo ""
echo "Passed: $PASSED | Failed: $FAILED"
[ $FAILED -eq 0 ] && exit 0 || exit 1
