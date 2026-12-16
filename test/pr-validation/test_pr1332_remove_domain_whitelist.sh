#!/bin/bash
# Test script for PR #1332: remove the email domain whitelist (issue #1331).
#
# 1. The whitelist code, bundled config and test are gone, and no active code,
#    deployment template or env example still names the feature.
# 2. A real server started with every obsolete flag on
#    (FEATURE_DOMAIN_WHITELIST_ENABLED, FEATURE_DOE_LAB_CHECK_ENABLED) and a
#    domain-whitelist.json in its config dir still admits an authenticated user
#    from an unlisted domain, and still refuses a request without the proxy
#    secret.
# 3. The agent-runs API still requires its bearer key and no longer refuses a
#    target user by domain.
# 4. The multi-replica harness (required for atlas/application/chat/runs/
#    changes; SKIP_MULTIREPLICA=1 to skip when podman is unavailable) and the
#    backend suite pass.
set -uo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$PROJECT_ROOT"
# shellcheck disable=SC1091
[ -f .venv/bin/activate ] && source .venv/bin/activate

PASSED=0
FAILED=0
print_result() {
    if [ "$1" -eq 0 ]; then
        echo -e "\033[0;32mPASSED\033[0m: $2"
        PASSED=$((PASSED + 1))
    else
        echo -e "\033[0;31mFAILED\033[0m: $2"
        FAILED=$((FAILED + 1))
    fi
}

WORK="$(mktemp -d)"
SERVER_PID=""
cleanup() {
    [ -n "$SERVER_PID" ] && kill "$SERVER_PID" 2>/dev/null && wait "$SERVER_PID" 2>/dev/null
    rm -rf "$WORK"
}
trap cleanup EXIT

echo "== 1. the feature is gone"
missing=0
for f in atlas/core/domain_whitelist.py atlas/core/domain_whitelist_middleware.py \
         atlas/config/domain-whitelist.json atlas/tests/test_domain_whitelist.py \
         docs/admin/domain-whitelist.md; do
    [ -e "$f" ] && { echo "  still present: $f"; missing=1; }
done
print_result $missing "whitelist modules, bundled config, tests and admin doc are deleted"

# Active surfaces only: the changelog history, archived docs, the release
# fragment, the removal docs and the regression tests may name it.
leftovers="$(grep -rnIiE "domain_whitelist|domain-whitelist|DOMAIN_WHITELIST|DOE_LAB_CHECK|DomainWhitelist" \
    atlas deploy docker-compose*.yml .env.example Dockerfile* pyproject.toml frontend/src 2>/dev/null \
    | grep -v "^atlas/tests/test_domain_whitelist_removed.py:" \
    | grep -v "^atlas/tests/test_agent_runs_api.py:.*feature_domain_whitelist_enabled=True" || true)"
[ -z "$leftovers" ]
print_result $? "no active code, template or env example references the whitelist"
[ -n "$leftovers" ] && echo "$leftovers"

echo "== 2. a real server ignores the obsolete flags"
PORT="$(python -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
mkdir -p "$WORK/config" "$WORK/logs"
cat > "$WORK/config/domain-whitelist.json" <<'EOF'
{"enabled": true, "domains": [{"domain": "only-this.example", "description": "leftover"}], "subdomain_matching": true}
EOF
env FEATURE_DOMAIN_WHITELIST_ENABLED=true FEATURE_DOE_LAB_CHECK_ENABLED=true \
    FEATURE_HEADER_AUTH_ENABLED=true FEATURE_OIDC_AUTH_ENABLED=false \
    FEATURE_PROXY_SECRET_ENABLED=true PROXY_SECRET=validation-proxy-secret \
    PROXY_SECRET_HEADER=X-Proxy-Secret AUTH_USER_HEADER=X-User-Email \
    AUTH_USER_HEADER_TYPE=email-string DEBUG_MODE=false \
    FEATURE_AGENT_RUNS_API_ENABLED=true \
    AGENT_RUNS_API_KEY=validation-agent-runs-key-0123456789abcdef \
    APP_CONFIG_DIR="$WORK/config" APP_LOG_DIR="$WORK/logs" \
    PYTHONPATH="$PROJECT_ROOT" \
    python -m uvicorn atlas.main:app --host 127.0.0.1 --port "$PORT" > "$WORK/server.log" 2>&1 &
SERVER_PID=$!
up=1
for _ in $(seq 1 120); do
    if curl -sf "http://127.0.0.1:$PORT/api/heartbeat" > /dev/null; then up=0; break; fi
    kill -0 "$SERVER_PID" 2>/dev/null || break
    sleep 1
done
print_result $up "server starts with every obsolete whitelist flag on"
if [ $up -ne 0 ]; then tail -40 "$WORK/server.log"; fi

code() { curl -s -o /dev/null -w '%{http_code}' "$@"; }
BASE="http://127.0.0.1:$PORT"
[ "$(code -H 'X-Proxy-Secret: validation-proxy-secret' -H 'X-User-Email: someone@unlisted-domain.org' "$BASE/api/config")" = "200" ]
print_result $? "user from an unlisted domain is admitted by header auth (200)"
c="$(code -H 'X-User-Email: someone@unlisted-domain.org' "$BASE/api/config")"
[ "$c" != "200" ]
print_result $? "request without the proxy secret is still refused ($c)"
! grep -qi "domain whitelist" "$WORK/server.log"
print_result $? "server log never mentions a domain whitelist"

echo "== 3. agent-runs API keeps its key check, drops the domain check"
c="$(code "$BASE/api/agent-runs/options?user=someone@unlisted-domain.org")"
[ "$c" = "401" ]
print_result $? "agent-runs API without the key is refused ($c)"
body="$(curl -s -H 'Authorization: Bearer validation-agent-runs-key-0123456789abcdef' \
    "$BASE/api/agent-runs/options?user=someone@unlisted-domain.org")"
! grep -q "user_not_allowed" <<< "$body" && ! grep -q '"unauthorized"' <<< "$body"
print_result $? "agent-runs API with the key does not refuse an unlisted-domain user ($body)"

kill "$SERVER_PID" 2>/dev/null; wait "$SERVER_PID" 2>/dev/null; SERVER_PID=""

echo "== 4. tests"
(cd atlas && PYTHONPATH="$PROJECT_ROOT" python -m pytest -q \
    tests/test_domain_whitelist_removed.py tests/test_agent_runs_api.py \
    tests/test_header_auth_disabled.py tests/test_helm_chart_sync.py > "$WORK/unit.log" 2>&1)
rc=$?; tail -1 "$WORK/unit.log"
print_result $rc "regression, agent-runs, auth and Helm sync tests"

if [ "${SKIP_MULTIREPLICA:-0}" = "1" ]; then
    echo "SKIPPED: multi-replica harness (SKIP_MULTIREPLICA=1)"
else
    bash test/multireplica_tests.sh > "$WORK/multireplica.log" 2>&1
    rc=$?; grep -E '^=+ .* in [0-9.]+s' "$WORK/multireplica.log" | tail -1
    print_result $rc "multi-replica harness"
fi

./test/run_tests.sh backend > "$WORK/backend.log" 2>&1
rc=$?; tail -3 "$WORK/backend.log"
print_result $rc "backend test suite"

echo
echo "Summary: $PASSED passed, $FAILED failed"
[ "$FAILED" -eq 0 ]
