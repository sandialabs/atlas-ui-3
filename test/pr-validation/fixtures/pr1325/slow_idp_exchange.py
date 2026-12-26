"""Exchange tokens for two users against a local token endpoint that is slow for one of them.

The endpoint takes SLOW_SECONDS to answer the exchange for slow@example.gov and
answers everyone else at once. Each user's exchange should take as long as its
own IdP response, not the other user's.
"""
import asyncio
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from atlas.core.oidc.client_authentication import ClientCredentials
from atlas.core.oidc.delegation import DelegationManager, DelegationRequest, build_provider

SLOW_SECONDS = 3.0


class TokenEndpoint(BaseHTTPRequestHandler):
    def do_POST(self):
        form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        subject = form["subject_token"][0]
        if subject == "slow-user-token":
            time.sleep(SLOW_SECONDS)
        body = json.dumps({"access_token": f"downstream-for-{subject}", "expires_in": 300}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def check(passed: bool, what: str) -> bool:
    print(f"{'PASSED' if passed else 'FAILED'}: {what}")
    return passed


async def timed(manager: DelegationManager, user: str, subject: str, started: float):
    token = await manager.get_token(DelegationRequest(user_id=user, subject_token=subject, audience="api://tools"))
    return token, time.monotonic() - started


async def main(endpoint: str) -> int:
    provider = build_provider("token_exchange", endpoint, lambda: ClientCredentials(basic_auth=("atlas", "secret")))
    manager = DelegationManager(provider)
    started = time.monotonic()
    slow = asyncio.create_task(timed(manager, "slow@example.gov", "slow-user-token", started))
    await asyncio.sleep(0.2)
    fast_token, fast_elapsed = await timed(manager, "fast@example.gov", "fast-user-token", time.monotonic())
    slow_token, slow_elapsed = await slow
    again = await timed(manager, "fast@example.gov", "fast-user-token", time.monotonic())

    print(f"IdP delay for slow@example.gov: {SLOW_SECONDS:.1f}s")
    print(f"fast@example.gov got {fast_token.access_token} after {fast_elapsed:.2f}s")
    print(f"slow@example.gov got {slow_token.access_token} after {slow_elapsed:.2f}s")
    checks = [
        check(fast_elapsed < SLOW_SECONDS / 2, "another user's exchange does not wait for the slow one"),
        check(slow_elapsed >= SLOW_SECONDS, "the slow exchange still completes"),
        check(again[0] is fast_token, "a repeated request is served from the cache"),
        check(getattr(manager, "_locks", None) == {}, "no per-key lock is left behind"),
    ]
    return 0 if all(checks) else 1


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 0), TokenEndpoint)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        sys.exit(asyncio.run(main(f"http://127.0.0.1:{server.server_port}/token")))
    finally:
        server.shutdown()
