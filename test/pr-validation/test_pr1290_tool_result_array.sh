#!/bin/bash
# Test script for issue #1290: an MCP tool result that is a JSON array reaches
# the model as that array, not as the printed form of the result object.
#
# Test plan (a stdio MCP server called through MCPToolManager; see
# fixtures/pr1290/array_result.py):
# - A tool returning `[1, 2, 3]` as text next to an image: the model is sent
#   {"results": [1, 2, 3]}.
# - The image is still returned as an artifact, and its base64 is not in the
#   text sent to the model.
# - A tool returning `[]` as text: the model is sent {"results": []}.
# - Unit tests: atlas/tests/test_mcp_tool_result_parsing.py and
#   atlas/tests/test_mcp_image_content.py, then the backend suite.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
FIXTURES="$SCRIPT_DIR/fixtures/pr1290"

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

echo "=== Issue #1290 validation: JSON array tool results ==="

python "$FIXTURES/array_result.py"
print_result $? "array results from a stdio MCP server through MCPToolManager"

python -m pytest atlas/tests/test_mcp_tool_result_parsing.py \
    atlas/tests/test_mcp_image_content.py -q
print_result $? "tool result unit tests"

# Backend suite (test/pr-validation/README.md: final validation step).
./test/run_tests.sh backend
print_result $? "backend test suite (./test/run_tests.sh backend)"

echo ""
echo "=== Summary: $PASSED passed, $FAILED failed ==="
[ "$FAILED" -eq 0 ]
