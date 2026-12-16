#!/bin/bash
# Test script for issue #1249 (finding 2): the conversation-store lookup a
# reconnect makes runs on its own bounded thread pool.
#
# Test plan (24 clients reconnect to one running server while the conversation
# store's owner lookup hangs; see fixtures/pr1249/reconnect_burst.py):
# - Every reconnect resumes its session; the first frame arrives within 6
#   seconds (the script shortens the lookup wait to 1 second).
# - Every resumed session is moved to a new conversation id (fail closed).
# - Other asyncio.to_thread work on the server still runs.
# - Exactly 4 lookups reach the hung store.
# - Once the store answers, reconnects keep their unsaved conversation.
# - Unit tests: atlas/tests/test_resume_store_lookup_pool.py and the resume
#   suites, then the backend suite.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
FIXTURES="$SCRIPT_DIR/fixtures/pr1249"

RED='\033[0;31m'
GREEN='\033[0;32m'
NC='\033[0m'
PASSED=0
FAILED=0

print_result() {
    if [ "$1" -eq 0 ]; then
        echo -e "${GREEN}PASSED${NC}: $2"
        PASSED=$((PASSED + 1))
    else
        echo -e "${RED}FAILED${NC}: $2"
        FAILED=$((FAILED + 1))
    fi
}

cd "$PROJECT_ROOT"
if [ -f "$PROJECT_ROOT/.venv/bin/activate" ]; then
    # shellcheck disable=SC1091
    source "$PROJECT_ROOT/.venv/bin/activate"
fi
export PYTHONPATH="$PROJECT_ROOT:$PROJECT_ROOT/atlas"

echo "=== Issue #1249 validation: resume store lookup on its own thread pool ==="

python "$FIXTURES/reconnect_burst.py"
print_result $? "reconnect burst on one server against a hung conversation store"

python -m pytest atlas/tests/test_resume_store_lookup_pool.py \
    atlas/tests/test_resumed_session_fresh_history.py \
    atlas/tests/test_resumed_session_new_chat.py \
    atlas/tests/test_websocket_session_resume.py -q
print_result $? "resume unit tests"

# Backend suite (test/pr-validation/README.md: final validation step).
./test/run_tests.sh backend
print_result $? "backend test suite (./test/run_tests.sh backend)"

echo ""
echo "=== Summary: $PASSED passed, $FAILED failed ==="
[ "$FAILED" -eq 0 ]
