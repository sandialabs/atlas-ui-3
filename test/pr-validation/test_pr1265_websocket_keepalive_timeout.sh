#!/bin/bash
# Validation script for issue #1265: WebSocket keepalive interval and timeout
# are separate settings.
#
# Scenarios, with real interpreters and the real entrypoints (only
# uvicorn.run is replaced, to capture its arguments instead of binding):
#   1. Defaults: AppSettings gives interval 15 and timeout 120.
#   2. `python -m atlas.main` passes WEBSOCKET_KEEPALIVE_INTERVAL_SECONDS as
#      ws_ping_interval and WEBSOCKET_KEEPALIVE_TIMEOUT_SECONDS as
#      ws_ping_timeout, independently.
#   3. `atlas-server` (server_cli.main) does the same.
#   4. Zero or negative values for either variable fail startup.
#   5. The Helm chart and the k8s overlay set both variables.
#   6. The unit tests for the feature pass.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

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
print_header() { echo ""; echo "=============================="; echo "$1"; echo "=============================="; }

cd "$PROJECT_ROOT" || exit 1
# shellcheck disable=SC1091
[ -f .venv/bin/activate ] && source .venv/bin/activate
export PYTHONPATH="$PROJECT_ROOT"
# Keep a developer's .env from changing what is measured.
export PYTHON_DOTENV_DISABLED=1
export DEBUG_MODE=false ATLAS_HOST=127.0.0.1 CAPABILITY_TOKEN_SECRET="$(printf 'x%.0s' {1..32})"
unset WEBSOCKET_KEEPALIVE_INTERVAL_SECONDS WEBSOCKET_KEEPALIVE_TIMEOUT_SECONDS

CAPTURE='import sys, uvicorn
def fake_run(*a, **k):
    print("KW", k.get("ws_ping_interval"), k.get("ws_ping_timeout"))
uvicorn.run = fake_run
'

print_header "1. Defaults"
OUT=$(python -c 'from atlas.modules.config.settings import AppSettings as A; s=A(_env_file=None); print(s.websocket_keepalive_interval_seconds, s.websocket_keepalive_timeout_seconds)' 2>/dev/null)
echo "$OUT"
[ "$OUT" = "15 120" ]; print_result $? "default interval 15s, timeout 120s"

print_header "2. atlas/main.py entrypoint"
OUT=$(WEBSOCKET_KEEPALIVE_INTERVAL_SECONDS=9 WEBSOCKET_KEEPALIVE_TIMEOUT_SECONDS=45 \
    python -c "$CAPTURE
import runpy; runpy.run_module('atlas.main', run_name='__main__')" 2>&1 | grep '^KW')
echo "$OUT"
[ "$OUT" = "KW 9 45" ]; print_result $? "main.py passes ws_ping_interval=9 and ws_ping_timeout=45"

OUT=$(WEBSOCKET_KEEPALIVE_INTERVAL_SECONDS=20 \
    python -c "$CAPTURE
import runpy; runpy.run_module('atlas.main', run_name='__main__')" 2>&1 | grep '^KW')
echo "$OUT"
[ "$OUT" = "KW 20 120" ]; print_result $? "main.py: changing only the interval leaves the 120s timeout"

print_header "3. atlas-server entrypoint"
for EXTRA in "" "--reload"; do
    OUT=$(WEBSOCKET_KEEPALIVE_INTERVAL_SECONDS=12 WEBSOCKET_KEEPALIVE_TIMEOUT_SECONDS=200 \
        python -c "$CAPTURE
sys.argv = ['atlas-server', '--host', '127.0.0.1'] + sys.argv[1:]
from atlas.server_cli import main; main()" $EXTRA 2>&1 | grep '^KW')
    echo "$OUT"
    [ "$OUT" = "KW 12 200" ]; print_result $? "atlas-server ${EXTRA:-(no reload)} passes 12 / 200"
done

print_header "4. Non-positive values are rejected"
for VAR in WEBSOCKET_KEEPALIVE_INTERVAL_SECONDS WEBSOCKET_KEEPALIVE_TIMEOUT_SECONDS; do
    for VAL in 0 -1; do
        OUT=$(env "$VAR=$VAL" python -c 'from atlas.modules.config.settings import AppSettings as A; A(_env_file=None)' 2>&1)
        echo "$OUT" | grep -q "greater than 0"; print_result $? "$VAR=$VAL rejected"
    done
done

print_header "5. Deployment configs"
for F in deploy/helm/values.yaml deploy/kubernetes/base/api.env .env.example; do
    grep -q "WEBSOCKET_KEEPALIVE_INTERVAL_SECONDS" "$F" && grep -q "WEBSOCKET_KEEPALIVE_TIMEOUT_SECONDS" "$F"
    print_result $? "$F lists both variables"
done

print_header "6. Unit tests"
PYTEST_LOG="$(mktemp)"
(cd atlas && python -m pytest -q tests/test_websocket_keepalive_settings.py tests/test_startup_security.py tests/test_helm_chart_sync.py >"$PYTEST_LOG" 2>&1)
RC=$?
tail -3 "$PYTEST_LOG"
rm -f "$PYTEST_LOG"
print_result "$RC" "keepalive, startup and helm sync tests"

echo ""
echo "Passed: $PASSED  Failed: $FAILED"
[ "$FAILED" -eq 0 ]
