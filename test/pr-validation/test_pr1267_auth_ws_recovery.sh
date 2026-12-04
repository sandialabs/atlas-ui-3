#!/bin/bash
# Test script for PR #1267 (issue #1266): recovery from expired sign-ins and persistent
# WebSocket disconnections.
#
# Against a real backend (header auth, DEBUG_MODE=false, so nothing falls back
# to a test user), this checks the server half of the fix end to end:
#   1. GET /api/auth/session answers 200 + the user when signed in, and 401
#      (never a redirect, never cacheable) when not.
#   2. An unauthenticated stylesheet/script request gets a 401, not a redirect
#      to sign in; a page navigation is still redirected.
#   3. A socket answers connection_ping with connection_pong.
#   4. Backend restart: a socket survives a kill + restart of the backend by
#      reconnecting with resume_session, and the probe tells the restart
#      (connection refused) apart from an expired login (401).
#   5. Auth failures are logged as [AUTH], socket closes as [CONN].
# Then it runs the frontend recovery tests (session expiry, dormant tab,
# backend restart, reconnection) and the backend unit tests.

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
print_header() { echo ""; echo "=========================================="; echo "$1"; echo "=========================================="; }

free_port() { python - <<'PY'
import socket
s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()
PY
}

cd "$PROJECT_ROOT" || exit 1
source .venv/bin/activate

WORK="$(mktemp -d)"
export ATLAS_PORT="$(free_port)"
BASE="http://127.0.0.1:$ATLAS_PORT"
USER_HDR="X-User-Email: alice@example.com"
trap 'kill $BACKEND_PID 2>/dev/null; rm -rf "$WORK"' EXIT

mkdir -p "$WORK/config" "$WORK/logs"
echo '{}' > "$WORK/config/mcp.json"
echo '{}' > "$WORK/config/rag-sources.json"

start_backend() {
    (
      cd "$PROJECT_ROOT/atlas" && \
      exec env DEBUG_MODE=false FEATURE_PROXY_SECRET_ENABLED=false \
      FEATURE_OIDC_AUTH_ENABLED=false FEATURE_HEADER_AUTH_ENABLED=true \
      FEATURE_WEBSOCKET_ORIGIN_CHECK_ENABLED=false \
      FEATURE_TOOLS_ENABLED=false FEATURE_RAG_ENABLED=false FEATURE_CHAT_HISTORY_ENABLED=false \
      USE_MOCK_S3=true APP_LOG_DIR="$WORK/logs" APP_CONFIG_DIR="$WORK/config" \
      PYTHONPATH="$PROJECT_ROOT" \
      python -m uvicorn main:app --host 127.0.0.1 --port "$ATLAS_PORT" >> "$WORK/backend.log" 2>&1
    ) &
    BACKEND_PID=$!
    for _ in $(seq 1 60); do
        curl -sf "$BASE/api/heartbeat" > /dev/null 2>&1 && return 0
        sleep 1
    done
    return 1
}

print_header "Starting backend on :$ATLAS_PORT"
start_backend
print_result $? "backend is up"

print_header "1. Session probe"
BODY=$(curl -s -H "$USER_HDR" "$BASE/api/auth/session")
echo "$BODY" | grep -q '"user":"alice@example.com"'
print_result $? "signed-in probe answers 200 with the user ($BODY)"
curl -s -D - -o /dev/null -H "$USER_HDR" "$BASE/api/auth/session" | grep -qi '^cache-control: no-store'
print_result $? "probe answer is never cached"
CODE=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/api/auth/session")
[ "$CODE" = "401" ]
print_result $? "signed-out probe answers 401 (got $CODE)"

print_header "2. Sub-resources get 401, page loads are redirected"
CODE=$(curl -s -o /dev/null -w '%{http_code}' -H 'Sec-Fetch-Mode: no-cors' -H 'Sec-Fetch-Dest: style' "$BASE/assets/index.css")
[ "$CODE" = "401" ]
print_result $? "unauthenticated stylesheet gets 401, not a redirect (got $CODE)"
CODE=$(curl -s -o /dev/null -w '%{http_code}' -H 'Sec-Fetch-Mode: cors' -H 'Sec-Fetch-Dest: script' "$BASE/assets/index.js")
[ "$CODE" = "401" ]
print_result $? "unauthenticated script gets 401 (got $CODE)"
CODE=$(curl -s -o /dev/null -w '%{http_code}' -H 'Sec-Fetch-Mode: navigate' -H 'Sec-Fetch-Dest: document' "$BASE/")
[ "$CODE" = "302" ]
print_result $? "unauthenticated page navigation is still redirected (got $CODE)"

print_header "3 + 4. Liveness ping, backend restart and reconnect"
cat > "$WORK/ws_client.py" <<'PY'
import asyncio, json, os, sys
import websockets

URL = f"ws://127.0.0.1:{os.environ['ATLAS_PORT']}/ws"
HDR = {"X-User-Email": "alice@example.com"}

async def first_session(resume=""):
    ws = await websockets.connect(f"{URL}?resume_session={resume}", additional_headers=HDR)
    frame = json.loads(await asyncio.wait_for(ws.recv(), 10))
    assert frame["type"] == "connection_session", frame
    return ws, frame

async def main(step):
    if step == "ping":
        ws, frame = await first_session()
        await ws.send(json.dumps({"type": "connection_ping"}))
        reply = json.loads(await asyncio.wait_for(ws.recv(), 10))
        assert reply == {"type": "connection_pong"}, reply
        await ws.close()
        print(frame["session_id"])
    elif step == "hold":
        # Open a socket, report its session, then wait for the backend to die.
        ws, frame = await first_session()
        print(frame["session_id"], flush=True)
        try:
            await asyncio.wait_for(ws.recv(), 60)
        except websockets.ConnectionClosed as exc:
            print(f"closed {exc.rcvd.code if exc.rcvd else 1006}", flush=True)
    elif step == "resume":
        ws, frame = await first_session(sys.argv[2])
        await ws.send(json.dumps({"type": "connection_ping"}))
        reply = json.loads(await asyncio.wait_for(ws.recv(), 10))
        assert reply == {"type": "connection_pong"}, reply
        await ws.close()
        print(frame["session_id"], frame["resumed"])
    elif step == "unauth":
        try:
            await websockets.connect(URL)
        except Exception as exc:  # refused before accept: an HTTP 403
            print(type(exc).__name__)
            return
        raise SystemExit("unauthenticated upgrade was accepted")

asyncio.run(main(sys.argv[1]))
PY

SID=$(python "$WORK/ws_client.py" ping)
[ -n "$SID" ]
print_result $? "socket answers connection_ping with connection_pong"

python "$WORK/ws_client.py" hold > "$WORK/hold.out" 2>&1 &
HOLD_PID=$!
for _ in $(seq 1 20); do [ -s "$WORK/hold.out" ] && break; sleep 0.5; done
HELD_SID=$(head -1 "$WORK/hold.out")

# Backend restart: the open socket drops; while it is down the probe fails as
# a connection error (connectivity), not a 401 (auth).
kill "$BACKEND_PID"; wait "$BACKEND_PID" 2>/dev/null
wait "$HOLD_PID" 2>/dev/null
grep -q '^closed' "$WORK/hold.out"
print_result $? "open socket is closed by the backend restart ($(tail -1 "$WORK/hold.out"))"
CODE=$(curl -s -o /dev/null -w '%{http_code}' -H "$USER_HDR" "$BASE/api/auth/session")
[ "$CODE" = "000" ]
print_result $? "probe during the outage is a connection failure, not a 401 (got $CODE)"

start_backend
print_result $? "backend restarted"
CODE=$(curl -s -o /dev/null -w '%{http_code}' -H "$USER_HDR" "$BASE/api/auth/session")
[ "$CODE" = "200" ]
print_result $? "probe after the restart answers 200, so the page reconnects (got $CODE)"
RESUMED=$(python "$WORK/ws_client.py" resume "$HELD_SID")
[ -n "$RESUMED" ]
print_result $? "reconnect with resume_session after the restart works ($RESUMED)"

print_header "5. Log tags"
UNAUTH=$(python "$WORK/ws_client.py" unauth)
print_result $? "unauthenticated upgrade is refused ($UNAUTH)"
sleep 1
grep -q '\[AUTH\] WebSocket authentication failed' "$WORK/backend.log" "$WORK"/logs/* 2>/dev/null
print_result $? "refused upgrade is logged as [AUTH]"
grep -q '\[AUTH\] Missing authentication for API endpoint' "$WORK/backend.log" "$WORK"/logs/* 2>/dev/null
print_result $? "API 401 is logged as [AUTH]"
grep -q '\[CONN\] WebSocket closed' "$WORK/backend.log" "$WORK"/logs/* 2>/dev/null
print_result $? "socket close is logged as [CONN]"

print_header "Frontend recovery tests"
(cd frontend && npx vitest run src/test/auth-recovery.test.js src/test/ws-auth-connectivity-recovery.test.jsx src/test/ws-session-ended-signin.test.jsx > "$WORK/vitest.log" 2>&1)
RC=$?
tail -5 "$WORK/vitest.log"
print_result $RC "frontend: session expiry, dormant tab, backend restart, reconnection"

print_header "Backend tests"
(cd atlas && PYTHONPATH="$PROJECT_ROOT" python -m pytest -q tests/test_auth_connectivity_recovery.py tests/test_middleware_auth.py tests/test_header_auth_disabled.py > "$WORK/pytest.log" 2>&1)
RC=$?
tail -2 "$WORK/pytest.log"
print_result $RC "backend auth/recovery unit tests"

./test/run_tests.sh backend > /dev/null 2>&1
print_result $? "Backend unit tests"

echo ""
echo "Passed: $PASSED | Failed: $FAILED"
[ $FAILED -eq 0 ] && exit 0 || exit 1
