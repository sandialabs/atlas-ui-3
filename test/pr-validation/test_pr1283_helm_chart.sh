#!/bin/bash
# Test script for PR #1283: Helm chart in deploy/helm.
#
# Test plan:
# - helm lint --strict + helm template across the supported configurations
#   (test/helm_render_checks.sh), including the render-time guards.
# - Settings/config sync: every AppSettings and .env.example variable is in
#   values.yaml, no credential in `env`, chart config files load with the
#   server's models (atlas/tests/test_helm_chart_sync.py).
# - End to end: boot the real backend with the env the chart renders and the
#   chart's config directory; /api/health is healthy, the proxy secret is
#   enforced, and the chart's example model and persona are served.
# Skips the helm parts (not the pytest part) when helm is not installed.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
SCRATCH_DIR="$(mktemp -d)"
PORT="${ATLAS_PR1283_PORT:-8931}"
SERVER_PID=""
PASSED=0
FAILED=0

cleanup() {
    [ -n "$SERVER_PID" ] && kill "$SERVER_PID" 2>/dev/null
    rm -rf "$SCRATCH_DIR"
}
trap cleanup EXIT

result() {
    if [ "$1" -eq 0 ]; then echo "PASSED: $2"; PASSED=$((PASSED + 1));
    else echo "FAILED: $2"; FAILED=$((FAILED + 1)); fi
}

cd "$PROJECT_ROOT" || exit 1
if [ -f .venv/bin/activate ]; then
    # shellcheck disable=SC1091
    source .venv/bin/activate
fi
export PYTHONPATH="$PROJECT_ROOT"

# 1. Settings/config sync tests
python -m pytest atlas/tests/test_helm_chart_sync.py -q -p no:cacheprovider
result $? "values.yaml covers every setting; chart config files load"

if ! command -v helm >/dev/null 2>&1; then
    echo "SKIPPED: helm not installed (render checks and boot test need it)"
    echo "Summary: $PASSED passed, $FAILED failed"
    [ "$FAILED" -eq 0 ]
    exit $?
fi

# 2. Lint + render matrix + guards
bash test/helm_render_checks.sh
result $? "helm lint --strict and render checks"

# 3. Boot the backend with the chart-rendered settings and config files
helm template rel deploy/helm --set postgresql.enabled=false --set redis.enabled=false \
    --set image.repository=registry.example.com/atlas/atlas-ui-3 --set secrets.generate=true \
    --show-only templates/configmap-env.yaml > "$SCRATCH_DIR/env.yaml"
python - "$SCRATCH_DIR" "$PORT" "$PROJECT_ROOT" > "$SCRATCH_DIR/env.sh" <<'PY'
import shlex, sys, yaml
scratch, port, root = sys.argv[1:4]
data = yaml.safe_load(open(f"{scratch}/env.yaml"))["data"]
data.update({
    "ATLAS_HOST": "127.0.0.1", "PORT": port,
    "APP_CONFIG_DIR": f"{root}/deploy/helm/files/config",
    "MCP_TOKEN_STORAGE_DIR": f"{scratch}/tokens", "APP_LOG_DIR": f"{scratch}/logs",
    "RUNTIME_FEEDBACK_DIR": f"{scratch}/feedback", "HOME": scratch,
    "CHAT_HISTORY_DB_URL": f"duckdb:///{scratch}/chat_history.db",
})
for key, value in sorted(data.items()):
    print(f"export {key}={shlex.quote(value)}")
PY
if curl -s -o /dev/null "http://127.0.0.1:$PORT/"; then
    echo "Port $PORT is already in use; set ATLAS_PR1283_PORT to a free port." >&2
    exit 1
fi
SECRET="pr1283-proxy-secret-$(python -c 'import secrets; print(secrets.token_hex(16))')"
(
    cd atlas || exit 1
    # exec: SERVER_PID is then the server itself, so cleanup really stops it.
    exec env -i PATH="$PATH" PYTHONPATH="$PYTHONPATH" bash -c "
        source '$SCRATCH_DIR/env.sh'
        export PYTHON_DOTENV_DISABLED=1 ATLAS_ENV_FILE=/dev/null
        export MCP_TOKEN_ENCRYPTION_KEY=\$(python -c 'import secrets; print(secrets.token_hex(32))')
        export CAPABILITY_TOKEN_SECRET=\$(python -c 'import secrets; print(secrets.token_hex(32))')
        export PROXY_SECRET='$SECRET' OPENAI_API_KEY=unused
        exec python main.py" > "$SCRATCH_DIR/server.log" 2>&1
) &
SERVER_PID=$!
for _ in $(seq 1 60); do
    curl -sf "http://127.0.0.1:$PORT/api/heartbeat" >/dev/null && break
    sleep 2
done
BASE="http://127.0.0.1:$PORT"
curl -s "$BASE/api/health" | grep -q '"status":"healthy"'
result $? "/api/health is healthy with the chart settings"
code=$(curl -s -o /dev/null -w '%{http_code}' -H 'X-User-Email: a@example.com' "$BASE/api/config")
[ "$code" = "401" ]
result $? "requests without the proxy secret are rejected ($code)"
curl -s -H 'X-User-Email: a@example.com' -H "X-Proxy-Secret: $SECRET" "$BASE/api/config" \
    | grep -q 'example-openai-compatible'
result $? "chart llmconfig.yml model is served"
curl -s -H 'X-User-Email: a@example.com' -H "X-Proxy-Secret: $SECRET" "$BASE/api/personas" \
    | grep -q 'general-assistant'
result $? "chart persona is served"

# 4. Full backend suite
bash test/atlas_tests.sh > "$SCRATCH_DIR/backend.log" 2>&1
result $? "backend test suite"

echo "Summary: $PASSED passed, $FAILED failed"
[ "$FAILED" -eq 0 ]
