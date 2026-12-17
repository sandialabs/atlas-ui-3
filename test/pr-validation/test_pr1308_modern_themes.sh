#!/bin/bash
# Test script for issue #1308: modern non-retro themes and safe customization.
# Runs against a REAL backend serving the built frontend:
#   1. With retro themes off and a Light/Dark-only allowlist, the served main
#      CSS bundle still carries the modern themes and accent presets, and the
#      served first-paint bootstrap restores modern IDs and validated
#      customization enums.
#   2. ATLAS_ALLOWED_THEMES stays a retro-only policy: listing a modern ID
#      neither errors nor widens features.allowed_themes.
#   3. No modern or customization CSS references remote resources.
#   4. Generated assets match the generator; the modern-theme unit, contrast
#      and compliance-banner tests pass.
#   5. If Chrome/Chromium is installed, the real-component browser contrast
#      check passes for every theme and every (theme, accent) combination.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
PASSED=0
FAILED=0
PORT=8976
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

if [ ! -d frontend/node_modules ]; then
    (cd frontend && npm ci > /dev/null 2>&1) || { echo "FATAL: npm ci failed"; exit 1; }
fi
echo "Building frontend (the served bundle must include this change)..."
(cd frontend && npm run build > /dev/null 2>&1) || { echo "FATAL: frontend build failed"; exit 1; }

SERVER_PID=""
WORKDIR="$(mktemp -d /tmp/pr1308.XXXXXX)"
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

feature() {
    curl -s "$BASE$1" | python -c \
        "import json,sys; print(json.dumps(json.load(sys.stdin)['features']['$2']))"
}

echo "=== 1. Modern themes are served with retro themes off ==="
start_server "false" "light,dark"
curl -s "$BASE/" > "$WORKDIR/index.html"
CSS_PATH="$(grep -o '/assets/index-[^"]*\.css' "$WORKDIR/index.html" | head -1)"
[ -n "$CSS_PATH" ]
print_result $? "served index.html links the main CSS bundle ($CSS_PATH)"
curl -s "$BASE$CSS_PATH" > "$WORKDIR/bundle.css"
MISSING=0
for id in oled-black warm-paper nord catppuccin-mocha catppuccin-latte high-contrast-dark high-contrast-light; do
    grep -Eq "data-atlas-theme=\"?$id\"?\]" "$WORKDIR/bundle.css" || { echo "  missing $id"; MISSING=1; }
done
[ $MISSING -eq 0 ]
print_result $? "served main bundle contains the required modern and accessibility themes"
grep -Eq 'data-atlas-accent="?emerald"?\]' "$WORKDIR/bundle.css" && \
    grep -Eq 'data-atlas-density="?compact"?\]' "$WORKDIR/bundle.css" && \
    grep -Eq 'data-atlas-width="?narrow"?\]' "$WORKDIR/bundle.css" && \
    grep -Eq 'data-atlas-font="?readable"?\]' "$WORKDIR/bundle.css"
print_result $? "served main bundle contains accent, density, width and font rules"

curl -s "$BASE/theme-bootstrap.js" > "$WORKDIR/bootstrap.js"
node - "$WORKDIR/bootstrap.js" <<'EOF'
const fs = require('fs')
const vm = require('vm')
const code = fs.readFileSync(process.argv[2], 'utf8')
function paint(storage) {
  const attrs = {}
  vm.runInNewContext(code, {
    setTimeout() {}, clearTimeout() {},
    localStorage: { getItem: key => storage[key] ?? null },
    document: {
      currentScript: { getAttribute: name => ({ 'data-retro-themes': 'true', 'data-retro-runtime': 'false',
        'data-allowed-themes': 'dark,light' })[name] ?? null },
      documentElement: { style: {}, setAttribute(k, v) { attrs[k] = v } },
      readyState: 'complete',
      createElement() { throw new Error('unexpected stylesheet') },
      head: { appendChild() { throw new Error('unexpected stylesheet') } },
    },
  })
  return attrs
}
const a = paint({ 'atlas-theme': 'warm-paper',
  'atlas-theme-customization': JSON.stringify({ accent: 'rose', density: 'compact', font: 'url(x)' }) })
const ok = a['data-atlas-theme'] === 'warm-paper' && a['data-theme'] === 'light' &&
  a['data-atlas-accent'] === 'rose' && a['data-atlas-density'] === 'compact' && !('data-atlas-font' in a)
const b = paint({ 'atlas-theme': 'win95', 'atlas-theme-customization': '{"accent":"rose"}' })
// A retro choice with retro off falls back to Light, which accepts accents.
process.exit(ok && b['data-atlas-theme'] === 'light' && b['data-atlas-accent'] === 'rose' ? 0 : 1)
EOF
print_result $? "served bootstrap restores a modern theme with retro off and copies only valid enums"

echo ""
echo "=== 2. ATLAS_ALLOWED_THEMES remains a retro-only policy ==="
start_server "true" "light,dark,nord,win95"
[ "$(feature /api/config/shell allowed_themes)" = '["dark", "light", "win95"]' ]
print_result $? "a modern ID in the allowlist is ignored (modern themes are always available)"

kill "$SERVER_PID" 2>/dev/null; SERVER_PID=""

echo ""
echo "=== 3. No remote or executable styling ==="
! sed 's#/\*.*\*/##g' frontend/src/themes/modernThemes.generated.css frontend/src/themes/theme-customization.css \
    | grep -Eiq 'url\(|@import|@font-face|expression\(|javascript:'
print_result $? "modern and customization CSS reference no remote resources"

echo ""
echo "=== 4. Generator and unit tests ==="
python frontend/scripts/build-retro-catalog.py --check > "$WORKDIR/catalog.log" 2>&1
print_result $? "build-retro-catalog.py --check (modern assets included)"
(cd frontend && npx vitest run src/test/modern-themes.test.jsx src/test/modern-theme-contrast.test.js \
    src/test/compliance-banner.test.jsx > "$WORKDIR/vitest.log" 2>&1)
print_result $? "modern theme, contrast and compliance-banner tests"

echo ""
echo "=== 5. Real-component browser contrast check ==="
CHROME="$(command -v google-chrome || command -v chromium || command -v chromium-browser || true)"
if [ -n "$CHROME" ]; then
    python frontend/scripts/check-retro-browser.py --chrome "$CHROME" --timeout 900 > "$WORKDIR/browser.log" 2>&1
    RESULT=$?
    tail -1 "$WORKDIR/browser.log"
    print_result $RESULT "every theme and (theme, accent) combination passes the browser contrast check"
else
    echo "SKIP: no Chrome/Chromium found (the Build Artifacts workflow runs this check in CI)"
fi

echo ""
echo "Passed: $PASSED | Failed: $FAILED"
[ $FAILED -eq 0 ] && exit 0 || exit 1
