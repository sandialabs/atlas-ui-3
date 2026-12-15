#!/bin/bash
# Test script for issue #1323: tools an MCP server no longer has are dropped
# when the server is reconnected.
#
# Test plan (a stdio MCP server driven through MCPToolManager; see
# fixtures/pr1324/reconnect_after_tool_removed.py). The server's working
# directory is removed, an admin refresh fails, and the server is back without
# its `legacy_export` tool by the time it is reconnected.
# - Both tools are offered before the redeploy.
# - The refresh fails and the reconnect succeeds.
# - A turn that selects both tools is sent only the one the server still has.
# - The removed tool is no longer routable.
# - Unit tests: atlas/tests/test_mcp_hot_reload.py, then the backend suite.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
FIXTURES="$SCRIPT_DIR/fixtures/pr1324"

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

echo "=== Issue #1323 validation: stale tools after an MCP server reconnects ==="

python "$FIXTURES/reconnect_after_tool_removed.py"
print_result $? "reconnect of a stdio MCP server that dropped a tool"

python -m pytest atlas/tests/test_mcp_hot_reload.py -q
print_result $? "MCP hot reload and reconnect unit tests"

# Backend suite (test/pr-validation/README.md: final validation step).
./test/run_tests.sh backend
print_result $? "backend test suite (./test/run_tests.sh backend)"

echo ""
echo "=== Summary: $PASSED passed, $FAILED failed ==="
[ "$FAILED" -eq 0 ]
