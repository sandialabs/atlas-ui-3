#!/bin/bash
# PR #1292 Validation: OIDC login across multiple replicas
#
# 1. Multi-replica: three real Atlas replicas sharing a podman Redis/Postgres,
#    OIDC-only, behind the harness's mock OpenID provider. Login, callback, API
#    calls and WebSockets are deliberately sent to different replicas; replica
#    restarts, a concurrent-refresh burst, cross-replica logout, the sign-in
#    loop guard and a Redis outage (fail closed) are exercised.
# 2. Single replica (backward compatibility): the PR #892 and #1111 end-to-end
#    OIDC drivers against the real app with the default in-process store.
# 3. Unit tests for the shared store, refresh coordination and fail-closed paths.

set -uo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$PROJECT_ROOT"

echo "=========================================="
echo "PR #1292 Validation: OIDC sessions shared across replicas"
echo "=========================================="

if [ -f ".venv/bin/activate" ]; then
    # shellcheck disable=SC1091
    source .venv/bin/activate
else
    echo "FAILED: Virtual environment not found at $PROJECT_ROOT/.venv"
    exit 1
fi
export PYTHONPATH="$PROJECT_ROOT"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
FAILURES=0

echo
echo "== 1. Multi-replica OIDC (3 replicas, shared Redis)"
bash test/multireplica_tests.sh -k oidc_sessions_across_replicas > "$WORK/mr.log" 2>&1
MR_RC=$?
grep -E "PASSED|FAILED|SKIPPED|ERROR" "$WORK/mr.log" | grep "test_oidc" || true
SUMMARY="$(grep -E '^=+ .* in [0-9.]+s.* =+$' "$WORK/mr.log" | tail -1)"
echo "summary: ${SUMMARY:-<none>} (exit $MR_RC)"
PASSED="$(grep -oE '[0-9]+ passed' <<< "$SUMMARY" | cut -d' ' -f1)"
if [ "$MR_RC" -ne 0 ] || [ "${PASSED:-0}" -lt 6 ] || grep -qE '[0-9]+ (failed|error|skipped)' <<< "$SUMMARY"; then
    echo "FAILED: multi-replica OIDC tests (expected 6 passed, no failures or skips)"
    tail -60 "$WORK/mr.log"
    FAILURES=$((FAILURES + 1))
else
    echo "PASSED: multi-replica OIDC tests"
fi

echo
echo "== 2. Single-replica OIDC end to end (in-process store, unchanged behavior)"
for driver in pr892/oidc_end_to_end.py pr1111/oidc_only_end_to_end.py; do
    if python "$SCRIPT_DIR/fixtures/$driver" > "$WORK/single.log" 2>&1; then
        echo "PASSED: $driver"
    else
        echo "FAILED: $driver"
        tail -30 "$WORK/single.log"
        FAILURES=$((FAILURES + 1))
    fi
done

echo
echo "== 3. Unit tests"
if (cd atlas && python -m pytest -q -p no:cacheprovider \
        tests/test_oidc_shared_session_store.py \
        tests/test_oidc_cross_replica_auth.py \
        tests/test_oidc_session_refresh.py \
        tests/test_oidc_auth.py \
        tests/test_oidc_mcp_delegation.py > "$WORK/unit.log" 2>&1); then
    tail -1 "$WORK/unit.log"
    echo "PASSED: unit tests"
else
    tail -40 "$WORK/unit.log"
    echo "FAILED: unit tests"
    FAILURES=$((FAILURES + 1))
fi

echo
if [ "$FAILURES" -eq 0 ]; then
    echo "PR #1292 validation: ALL CHECKS PASSED"
    exit 0
fi
echo "PR #1292 validation: $FAILURES check group(s) FAILED"
exit 1
