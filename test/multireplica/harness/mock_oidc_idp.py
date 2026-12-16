"""A minimal OpenID provider for the multi-replica OIDC tests (issue #1292).

Runs in the pytest process on a background thread; the replicas reach it over
loopback HTTP like a real IdP. It implements just enough of OIDC for Atlas's
login, refresh and logout paths:

- discovery, JWKS and RS256-signed ID tokens (nonce, audience, issuer)
- ``/authorize`` signs in whichever user the test names with ``test_user=``
  and redirects straight back with a code (no login page)
- the authorization-code grant with S256 PKCE verification
- the refresh-token grant with **rotation and replay detection**: every
  refresh retires the presented refresh token, and presenting a retired one
  again is counted as a replay and refused with ``invalid_grant`` -- the
  behavior that makes concurrent refreshes across replicas dangerous

``stats()`` reports the grants it served and every token it issued, so a test
can assert that no replay happened and that no issued token is readable in
Redis.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlencode, urlparse

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

CLIENT_ID = "atlas-multireplica"
CLIENT_SECRET = "multireplica-client-secret"


def _b64uint(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class MockOIDCProvider:
    def __init__(self) -> None:
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self._lock = threading.Lock()
        self._codes: Dict[str, Dict[str, Any]] = {}
        self._refresh_active: Dict[str, str] = {}   # refresh token -> user
        self._refresh_retired: Dict[str, str] = {}
        self.access_expires_in = 3600
        self.refresh_access_expires_in = 3600
        self.refresh_delay_seconds = 0.0
        self.code_grants = 0
        self.refresh_grants = 0
        self.refresh_replays = 0
        self.issued_tokens: List[str] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    # -- lifecycle -----------------------------------------------------------

    @property
    def issuer(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "code_grants": self.code_grants,
                "refresh_grants": self.refresh_grants,
                "refresh_replays": self.refresh_replays,
                "issued_tokens": list(self.issued_tokens),
            }

    # -- token minting ---------------------------------------------------------

    def _tokens(self, user: str, nonce: Optional[str], expires_in: int) -> Dict[str, Any]:
        access = "mr-access-" + secrets.token_urlsafe(24)
        refresh = "mr-refresh-" + secrets.token_urlsafe(24)
        self._refresh_active[refresh] = user
        self.issued_tokens += [access, refresh]
        body: Dict[str, Any] = {
            "access_token": access, "refresh_token": refresh,
            "token_type": "Bearer", "expires_in": expires_in, "scope": "openid email",
        }
        if nonce is not None:
            now = int(time.time())
            body["id_token"] = jwt.encode(
                {"iss": self.issuer, "aud": CLIENT_ID, "sub": f"sub-{user}", "email": user,
                 "nonce": nonce, "iat": now, "exp": now + 600},
                self._key, algorithm="RS256", headers={"kid": "mr-key"},
            )
        return body

    def _code_grant(self, form: Dict[str, str]):
        with self._lock:
            entry = self._codes.pop(form.get("code", ""), None)
            if entry is None:
                return 400, {"error": "invalid_grant"}
            digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
            challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            if challenge != entry["challenge"] or form.get("redirect_uri") != entry["redirect_uri"]:
                return 400, {"error": "invalid_grant"}
            self.code_grants += 1
            return 200, self._tokens(entry["user"], entry["nonce"], self.access_expires_in)

    def _refresh_grant(self, form: Dict[str, str]):
        if self.refresh_delay_seconds:
            time.sleep(self.refresh_delay_seconds)
        token = form.get("refresh_token", "")
        with self._lock:
            user = self._refresh_active.pop(token, None)
            if user is None:
                if token in self._refresh_retired:
                    self.refresh_replays += 1
                return 400, {"error": "invalid_grant"}
            self._refresh_retired[token] = user
            self.refresh_grants += 1
            return 200, self._tokens(user, None, self.refresh_access_expires_in)

    # -- HTTP ---------------------------------------------------------------

    def _handler(self):
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep pytest output clean
                pass

            def _json(self, status: int, payload: Any) -> None:
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                url = urlparse(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                issuer = provider.issuer
                if url.path == "/.well-known/openid-configuration":
                    return self._json(200, {
                        "issuer": issuer,
                        "authorization_endpoint": f"{issuer}/authorize",
                        "token_endpoint": f"{issuer}/token",
                        "jwks_uri": f"{issuer}/jwks",
                        "end_session_endpoint": f"{issuer}/logout",
                        "code_challenge_methods_supported": ["S256"],
                        "grant_types_supported": ["authorization_code", "refresh_token"],
                        "response_types_supported": ["code"],
                        "id_token_signing_alg_values_supported": ["RS256"],
                        "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
                    })
                if url.path == "/jwks":
                    numbers = provider._key.public_key().public_numbers()
                    return self._json(200, {"keys": [{
                        "kty": "RSA", "kid": "mr-key", "use": "sig", "alg": "RS256",
                        "n": _b64uint(numbers.n), "e": _b64uint(numbers.e),
                    }]})
                if url.path == "/authorize":
                    code = secrets.token_urlsafe(16)
                    with provider._lock:
                        provider._codes[code] = {
                            "user": query.get("test_user", "mr-oidc@example.com"),
                            "nonce": query.get("nonce"),
                            "challenge": query.get("code_challenge"),
                            "redirect_uri": query.get("redirect_uri"),
                        }
                    target = query["redirect_uri"] + "?" + urlencode(
                        {"code": code, "state": query.get("state", "")}
                    )
                    self.send_response(302)
                    self.send_header("Location", target)
                    self.end_headers()
                    return None
                if url.path == "/logout":
                    return self._json(200, {"logged_out": True})
                return self._json(404, {"error": "not_found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
                if urlparse(self.path).path != "/token":
                    return self._json(404, {"error": "not_found"})
                grant = form.get("grant_type")
                if grant == "authorization_code":
                    return self._json(*provider._code_grant(form))
                if grant == "refresh_token":
                    return self._json(*provider._refresh_grant(form))
                return self._json(400, {"error": "unsupported_grant_type"})

        return Handler
