#!/bin/bash
# Test script for PR #1356: serve HTTPS on the ATLAS port with a certificate
# renewed without a restart.
#
# Starts real servers (python main.py, atlas-server) and talks to them with curl and openssl:
#   1. With a certificate the port serves HTTPS, verified against its CA, and no plain HTTP.
#   2. A changed certificate is served without a restart.
#   3. A changed certificate that cannot be loaded is logged and the previous one stays.
#   4. Only one of the two settings, a file that is missing, or `uvicorn main:app`, does not start.
#   5. Without the settings the port serves plain HTTP, as before.
#   6. atlas-server serves HTTPS too, also with several workers.
# Needs openssl and curl. Takes about a minute besides the unit tests.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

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

cd "$PROJECT_ROOT" || exit 1
source .venv/bin/activate

WORK="$(mktemp -d)"
SERVER_PID=""
stop_server() {
    [ -n "$SERVER_PID" ] || return 0
    kill "$SERVER_PID" 2>/dev/null
    wait "$SERVER_PID" 2>/dev/null
    SERVER_PID=""
}
trap 'stop_server; rm -rf "$WORK"' EXIT

PORT="$(python -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
export PORT ATLAS_HOST=127.0.0.1 ENVIRONMENT=development DEBUG_MODE=true USE_MOCK_S3=true PYTHONPATH="$PROJECT_ROOT"
export CAPABILITY_TOKEN_SECRET="$(openssl rand -hex 32)"
export MCP_TOKEN_ENCRYPTION_KEY="$(openssl rand -hex 32)"
export APP_LOG_DIR="$WORK/logs" CHAT_HISTORY_DB_URL="duckdb:///$WORK/chat_history.db"
unset ATLAS_TLS_CERT_FILE ATLAS_TLS_KEY_FILE

# certificate <name>: a CA-signed certificate for localhost as $WORK/<name>.crt and .key
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=test ca" \
    -keyout "$WORK/ca.key" -out "$WORK/ca.crt" 2>/dev/null
certificate() {
    openssl req -newkey rsa:2048 -nodes -subj "/CN=$1" \
        -keyout "$WORK/$1.key" -out "$WORK/$1.csr" 2>/dev/null
    printf 'subjectAltName=DNS:localhost,IP:127.0.0.1\n' > "$WORK/san"
    openssl x509 -req -in "$WORK/$1.csr" -CA "$WORK/ca.crt" -CAkey "$WORK/ca.key" -CAcreateserial \
        -days 2 -extfile "$WORK/san" -out "$WORK/$1.crt" 2>/dev/null
}
certificate first
certificate second
cp "$WORK/first.crt" "$WORK/tls.crt"
cp "$WORK/first.key" "$WORK/tls.key"

# start <log> <command...>: in atlas/, in the background; waits until the port answers
start() {
    local log="$WORK/$1"
    shift
    (cd atlas && exec "$@") > "$log" 2>&1 &
    SERVER_PID=$!
    for _ in $(seq 90); do
        kill -0 "$SERVER_PID" 2>/dev/null || return 1
        (exec 3<>"/dev/tcp/127.0.0.1/$PORT") 2>/dev/null && return 0
        sleep 1
    done
    return 1
}
status() { curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$@"; }
served() {
    openssl s_client -connect "127.0.0.1:$PORT" -servername localhost </dev/null 2>/dev/null \
        | openssl x509 -noout -subject 2>/dev/null
}
# refuses <text> <command...>: the command ends by itself, not successfully, and says <text>
refuses() {
    local text="$1"
    shift
    (cd atlas && exec "$@") > "$WORK/refused.log" 2>&1 &
    local pid=$!
    for _ in $(seq 60); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 1
    done
    if kill "$pid" 2>/dev/null; then
        wait "$pid" 2>/dev/null
        return 1
    fi
    ! wait "$pid" 2>/dev/null && grep -q "$text" "$WORK/refused.log"
}

echo "--- HTTPS with python main.py"
export ATLAS_TLS_CERT_FILE="$WORK/tls.crt" ATLAS_TLS_KEY_FILE="$WORK/tls.key"
start https.log python main.py
print_result $? "The server starts with a certificate"
[ "$(status --cacert "$WORK/ca.crt" "https://localhost:$PORT/api/heartbeat")" = 200 ]
print_result $? "HTTPS answers, with the certificate verified against its CA"
[ "$(status "http://localhost:$PORT/api/heartbeat")" = 000 ]
print_result $? "The port does not serve plain HTTP"
served | grep -q "first"
print_result $? "The configured certificate is served"

echo "--- A renewed certificate"
cp "$WORK/second.key" "$WORK/tls.key"
cp "$WORK/second.crt" "$WORK/tls.crt"
sleep 11
served | grep -q "second"
print_result $? "The changed certificate is served"
kill -0 "$SERVER_PID" 2>/dev/null && [ "$(grep -c 'Started server process' "$WORK/https.log")" = 1 ]
print_result $? "... by the same process, without a restart"

echo "--- A certificate that cannot be loaded"
echo "not a certificate" > "$WORK/tls.crt"
sleep 11
[ "$(status --cacert "$WORK/ca.crt" "https://localhost:$PORT/api/heartbeat")" = 200 ] && served | grep -q "second"
print_result $? "The previous certificate stays in use"
grep -rq "Cannot load the changed TLS certificate" "$WORK/https.log" "$WORK/logs" 2>/dev/null
print_result $? "The problem is logged"
stop_server

echo "--- Configurations that must not start"
cp "$WORK/second.crt" "$WORK/tls.crt"
refuses "or neither" env -u ATLAS_TLS_KEY_FILE python main.py
print_result $? "A certificate without its key is refused"
refuses "Cannot load the certificate in ATLAS_TLS_CERT_FILE" env ATLAS_TLS_CERT_FILE="$WORK/absent.crt" python main.py
print_result $? "A missing certificate file is refused, naming the settings"
refuses "would serve plain HTTP" python -m uvicorn main:app --port "$PORT"
print_result $? "uvicorn main:app is refused instead of serving plain HTTP"

echo "--- atlas-server"
start cli.log python -m atlas.server_cli --port "$PORT"
[ "$(status --cacert "$WORK/ca.crt" "https://localhost:$PORT/api/heartbeat")" = 200 ]
print_result $? "atlas-server serves HTTPS"
stop_server
start workers.log python -m atlas.server_cli --port "$PORT" --workers 2
for _ in $(seq 60); do  # the port is open before the workers are ready
    [ "$(status --cacert "$WORK/ca.crt" "https://localhost:$PORT/api/heartbeat")" = 200 ] && break
    sleep 1
done
[ "$(status --cacert "$WORK/ca.crt" "https://localhost:$PORT/api/heartbeat")" = 200 ] \
    && [ "$(grep -c 'Started server process' "$WORK/workers.log")" -ge 2 ]
print_result $? "atlas-server --workers 2 serves HTTPS"
stop_server

echo "--- Without the settings"
unset ATLAS_TLS_CERT_FILE ATLAS_TLS_KEY_FILE
start http.log python main.py
[ "$(status "http://localhost:$PORT/api/heartbeat")" = 200 ]
print_result $? "The port serves plain HTTP, as before"
stop_server

echo "--- Helm chart"
if command -v helm >/dev/null; then
    bash test/helm_render_checks.sh > "$WORK/helm.log" 2>&1
    print_result $? "Helm render checks, tls.enabled among them"
else
    echo "SKIPPED: helm is not installed (CI runs test/helm_render_checks.sh)"
fi

if [ -z "$SKIP_UNIT_TESTS" ]; then
    echo "--- Backend unit tests"
    unset PORT ATLAS_HOST ENVIRONMENT DEBUG_MODE USE_MOCK_S3 CAPABILITY_TOKEN_SECRET MCP_TOKEN_ENCRYPTION_KEY \
        APP_LOG_DIR CHAT_HISTORY_DB_URL PYTHONPATH
    ./test/run_tests.sh backend > "$WORK/unit.log" 2>&1
    print_result $? "Backend unit tests"
    grep -E "^(FAILED|ERROR) |passed|failed" "$WORK/unit.log" | tail -5
fi

echo ""
echo "Passed: $PASSED | Failed: $FAILED"
if [ "$FAILED" -ne 0 ]; then
    for log in https refused cli workers http; do
        [ -f "$WORK/$log.log" ] && { echo "--- end of $log.log"; tail -15 "$WORK/$log.log"; }
    done
    exit 1
fi
exit 0
