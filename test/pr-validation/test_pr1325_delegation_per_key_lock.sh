#!/bin/bash
# Test script for issue #1024: delegated token exchanges are serialised per
# cache key instead of by one process-wide lock.
#
# Test plan (a local RFC 8693 token endpoint that takes 3 s to answer for one
# user; see fixtures/pr1325/slow_idp_exchange.py):
# - Another user's exchange completes without waiting for the slow one.
# - The slow exchange still completes.
# - A repeated request is served from the cache.
# - No per-key lock is left behind.
# - Unit tests: atlas/tests/test_oidc_delegation_locking.py and the existing
#   delegation tests, then the backend suite.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
FIXTURES="$SCRIPT_DIR/fixtures/pr1325"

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

echo "=== Issue #1024 validation: per-key delegation locks ==="

python "$FIXTURES/slow_idp_exchange.py"
print_result $? "two users exchanging against a token endpoint that is slow for one"

python -m pytest atlas/tests/test_oidc_delegation_locking.py atlas/tests/test_oidc_auth.py \
    atlas/tests/test_oidc_session_refresh.py atlas/tests/test_oidc_mcp_delegation.py -q
print_result $? "delegation unit tests"

# Backend suite (test/pr-validation/README.md: final validation step).
./test/run_tests.sh backend
print_result $? "backend test suite (./test/run_tests.sh backend)"

echo ""
echo "=== Summary: $PASSED passed, $FAILED failed ==="
[ "$FAILED" -eq 0 ]
