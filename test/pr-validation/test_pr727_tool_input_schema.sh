#!/bin/bash
# Test script for issue #727: an MCP tool whose inputSchema is not an object
# schema is left out of the inventory instead of failing every request.
#
# Test plan (a raw JSON-RPC stdio MCP server discovered through MCPToolManager;
# see fixtures/pr727/bad_schema_server.py). The server advertises `lookup`
# ({"type": "string"}), `search` (properties is a list) and `healthy`.
# MCP Python SDK 2.x refuses the whole tools/list result when one tool is
# invalid (modelcontextprotocol/python-sdk#4149), so until that changes the
# script checks the known gap:
# - No tool from the refused listing is sent to the provider or runs.
# - The failure is logged with the server, each refused tool's position and
#   field, and the SDK issue.
# Once the SDK keeps valid tools, the driver fails on purpose until its
# known-gap branch is removed (with the xfail marker in
# atlas/tests/test_mcp_tool_input_schema.py), and then checks that only
# `healthy` is in the inventory, is sent, and runs.
# - Unit tests: atlas/tests/test_mcp_tool_input_schema.py and
#   atlas/tests/test_mcp_user_discovery.py, then the backend suite.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
FIXTURES="$SCRIPT_DIR/fixtures/pr727"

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

echo "=== Issue #727 validation: tools with an unusable input schema ==="

python "$FIXTURES/bad_schema_tools.py"
print_result $? "discovery of a stdio MCP server with two unusable tool schemas"

python -m pytest atlas/tests/test_mcp_tool_input_schema.py \
    atlas/tests/test_mcp_user_discovery.py -q
print_result $? "tool discovery unit tests"

# Backend suite (test/pr-validation/README.md: final validation step).
./test/run_tests.sh backend
print_result $? "backend test suite (./test/run_tests.sh backend)"

echo ""
echo "=== Summary: $PASSED passed, $FAILED failed ==="
[ "$FAILED" -eq 0 ]
