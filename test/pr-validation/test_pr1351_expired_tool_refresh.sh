#!/bin/bash
# Test script for PR #1351: refresh expired per-user MCP tools at turn start and
# warn when selected tools stay unavailable.
#
# Runs a real Atlas server against an MCP server that gates tools/list, with the
# catalogue TTL shortened to 2 seconds. Chat turns (tools and agent mode) and a
# sub-agent launch run over the WebSocket, before and after the token is revoked.

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$PROJECT_ROOT" || exit 1
source .venv/bin/activate

FAILED=0

python test/pr-validation/fixtures/pr1351/drive.py || FAILED=1

if ./test/run_tests.sh backend > /dev/null 2>&1; then
    echo "PASSED: Backend unit tests"
else
    echo "FAILED: Backend unit tests"
    FAILED=1
fi

exit $FAILED
