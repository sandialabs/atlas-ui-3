#!/bin/bash
# Test script for PR #1175: Retro Design System theme catalog (#1119) and the
# administrator theme policy. Runs against a REAL backend:
#   1. Defaults: the gallery flag is off and only Light/Dark are allowed, in
#      both config endpoints and in the stamp on the served index.html.
#   2. FEATURE_RETRO_THEMES_ENABLED=true with ATLAS_ALLOWED_THEMES lists the
#      known retro IDs that were asked for; unknown IDs are dropped.
#   3. The stamped SPA index (root and SPA routes such as /marketplace) is Cache-Control:
#      no-store, so a revoked theme is not replayed from a cache.
#   4. /theme-bootstrap.js is served as JavaScript.
#   5. The allowlist is presentation policy, not access control: a retro
#      stylesheet outside the allowlist is still served (documented).
#   6. The generated catalog, chrome CSS and bootstrap match the generator.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
PASSED=0
FAILED=0
PORT=8975
BASE="http://127.0.0.1:$PORT"

print_result() {
    if [ "$1" -eq 0 ]; then
        echo -e "\033[0;32mPASSED\033[0m: $2"
        PASSED=$((PASSED + 1))
    else
        echo -e "\033[0;31mFAILED\033[0m: $2"
        FAILED=$((FAILED + 1))
    fi
}

cd "$PROJECT_ROOT"
if [ -f .venv/bin/activate ]; then
    source .venv/bin/activate
else
    echo "FATAL: .venv not found; run uv venv && uv pip install -e '.[dev]'"
    exit 1
fi

if [ ! -f frontend/dist/index.html ] && [ ! -f atlas/static/index.html ]; then
    echo "Building frontend (needed for the served index.html)..."
    (cd frontend && npm ci > /dev/null 2>&1 && npm run build > /dev/null 2>&1) || {
        echo "FATAL: frontend build failed"; exit 1; }
fi

SERVER_PID=""
WORKDIR="$(mktemp -d /tmp/pr1175.XXXXXX)"
cleanup() {
    [ -n "$SERVER_PID" ] && kill "$SERVER_PID" 2>/dev/null
    rm -rf "$WORKDIR"
}
trap cleanup EXIT

start_server() {
    # $1 = FEATURE_RETRO_THEMES_ENABLED, $2 = ATLAS_ALLOWED_THEMES
    [ -n "$SERVER_PID" ] && kill "$SERVER_PID" 2>/dev/null && sleep 2
    FEATURE_RETRO_THEMES_ENABLED="$1" ATLAS_ALLOWED_THEMES="$2" \
        APP_LOG_DIR="$WORKDIR/logs" PYTHONPATH="$PROJECT_ROOT" \
        python -m uvicorn atlas.main:app --host 127.0.0.1 --port "$PORT" \
        > "$WORKDIR/server.log" 2>&1 &
    SERVER_PID=$!
    for _ in $(seq 1 60); do
        if curl -sf "$BASE/api/health" > /dev/null 2>&1; then return 0; fi
        sleep 1
    done
    echo "FATAL: backend did not become healthy on port $PORT"
    tail -20 "$WORKDIR/server.log"
    exit 1
}

# features.<retro_themes|allowed_themes> from a config endpoint, as JSON.
feature() {
    curl -s "$BASE$1" | python -c \
        "import json,sys; print(json.dumps(json.load(sys.stdin)['features']['$2']))"
}

# The attribute value stamped on the bootstrap <script> of a served page.
stamp() {
    curl -s "$BASE$1" | python -c "
import re, sys
m = re.search(r'<script src=\"/theme-bootstrap.js\"[^>]*\b$2=\"([^\"]*)\"', sys.stdin.read())
print(m.group(1) if m else 'MISSING')"
}

cache_control() {
    curl -s -D - -o /dev/null "$BASE$1" | tr -d '\r' | awk -F': ' 'tolower($1)=="cache-control"{print $2}'
}

echo "=== 1. Defaults: gallery off, Light/Dark only ==="
start_server "false" "light,dark"
[ "$(feature /api/config/shell retro_themes)" = "false" ]
print_result $? "/api/config/shell features.retro_themes is false"
[ "$(feature /api/config/shell allowed_themes)" = '["dark", "light"]' ]
print_result $? "/api/config/shell features.allowed_themes is Light/Dark only"
[ "$(feature /api/config allowed_themes)" = '["dark", "light"]' ]
print_result $? "/api/config features.allowed_themes is Light/Dark only"
[ "$(stamp / data-retro-runtime)" = "false" ]
print_result $? "index.html stamps data-retro-runtime=\"false\""
[ "$(stamp / data-allowed-themes)" = "dark,light" ]
print_result $? "index.html stamps data-allowed-themes=\"dark,light\""

echo ""
echo "=== 2. Gallery on with an allowlist (unknown IDs dropped) ==="
start_server "true" "light,dark,windows-xp-luna,DOS-CGA,not-a-theme,<script>"
[ "$(feature /api/config/shell retro_themes)" = "true" ]
print_result $? "/api/config/shell features.retro_themes is true"
[ "$(feature /api/config/shell allowed_themes)" = '["dark", "light", "windows-xp-luna", "dos-cga"]' ]
print_result $? "allowed_themes keeps known IDs (case-insensitive) and drops unknown ones"
[ "$(stamp / data-allowed-themes)" = "dark,light,windows-xp-luna,dos-cga" ]
print_result $? "index.html stamps the same vetted allowlist"
[ "$(stamp /marketplace data-retro-runtime)" = "true" ]
print_result $? "client-side routes serve the stamped index too"
! curl -s "$BASE/" | grep -q 'not-a-theme\|&lt;script&gt;\|<script>"'
print_result $? "raw administrator input never reaches the HTML"

echo ""
echo "=== 3. Stamped index is never cached ==="
[ "$(cache_control /)" = "no-store" ]
print_result $? "GET / is Cache-Control: no-store"
[ "$(cache_control /marketplace)" = "no-store" ]
print_result $? "client-side route is Cache-Control: no-store"

echo ""
echo "=== 4. First-paint bootstrap script ==="
CT="$(curl -s -D - -o /dev/null "$BASE/theme-bootstrap.js" | tr -d '\r' | awk -F': ' 'tolower($1)=="content-type"{print $2}')"
[[ "$CT" == text/javascript* ]]
print_result $? "/theme-bootstrap.js is served as text/javascript ($CT)"

echo ""
echo "=== 5. Allowlist is presentation policy, not access control ==="
VERSION="$(stamp / data-retro-css)"
CODE="$(curl -s -o /dev/null -w '%{http_code}' "$BASE/assets/retro/vaporwave.css?v=$VERSION")"
[ "$CODE" = "200" ]
print_result $? "a retro sheet outside the allowlist is still served (documented in docs/admin/configuration.md)"
grep -q "presentation policy, not an authorization" docs/admin/configuration.md
print_result $? "docs/admin/configuration.md states the allowlist is not an authorization boundary"

echo ""
echo "=== 6. Generated assets match the generator ==="
python frontend/scripts/build-retro-catalog.py --check > "$WORKDIR/catalog.log" 2>&1
print_result $? "build-retro-catalog.py --check"

kill "$SERVER_PID" 2>/dev/null; SERVER_PID=""

echo ""
echo "=== Backend unit tests ==="
./test/run_tests.sh backend > /dev/null 2>&1
print_result $? "Backend unit tests"

echo ""
echo "Passed: $PASSED | Failed: $FAILED"
[ $FAILED -eq 0 ] && exit 0 || exit 1
