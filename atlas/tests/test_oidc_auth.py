"""Unit tests for OIDC login, confidential-client auth, and delegation.

Covers:
- provider metadata discovery and its validation rules
- PKCE / state / nonce generation and the authorize URL
- confidential-client authentication (secret basic/post, private_key_jwt)
- the server-side OIDC session store
- RFC 8693 token exchange and Entra OBO delegation, including caching
- the login/callback/logout/status routes
- AuthMiddleware resolving identity from an OIDC session
"""

import base64
import hashlib
import logging
import time
from unittest.mock import AsyncMock, patch
from urllib.parse import urlparse

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.core.oidc.client_authentication import (
    ClientAuthenticationError,
    build_client_assertion,
    build_client_credentials,
    clear_private_key_cache,
)
from atlas.core.oidc.delegation import (
    DelegatedToken,
    DelegationError,
    DelegationManager,
    DelegationRequest,
    EntraOboProvider,
    TokenExchangeProvider,
    build_provider,
)
from atlas.core.oidc.discovery import (
    OIDCDiscoveryError,
    ProviderMetadata,
    _validate_issuer_url,
    clear_metadata_cache,
    discovery_url,
    get_provider_metadata,
    parse_provider_metadata,
)
from atlas.core.oidc.oidc_client import (
    build_authorize_url,
    extract_user_identifier,
    generate_pkce_pair,
    normalize_scopes,
)
from atlas.core.oidc.session import OIDCSessionStore
from atlas.core.session_middleware import SessionMiddleware

DISCOVERY_DOC = {
    "issuer": "https://idp.example.gov",
    "authorization_endpoint": "https://idp.example.gov/authorize",
    "token_endpoint": "https://idp.example.gov/token",
    "jwks_uri": "https://idp.example.gov/jwks",
    "userinfo_endpoint": "https://idp.example.gov/userinfo",
    "end_session_endpoint": "https://idp.example.gov/logout",
    "code_challenge_methods_supported": ["S256"],
}


@pytest.fixture
def rsa_key_file(tmp_path):
    """A PEM private key on disk, for private_key_jwt tests."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path = tmp_path / "client.pem"
    path.write_bytes(pem)
    clear_private_key_cache()
    yield path, key.public_key()
    clear_private_key_cache()


# -- Discovery -------------------------------------------------------------


class TestDiscovery:
    def test_discovery_url_strips_trailing_slash(self):
        assert discovery_url("https://idp.example.gov/") == (
            "https://idp.example.gov/.well-known/openid-configuration"
        )

    def test_parse_returns_metadata(self):
        metadata = parse_provider_metadata("https://idp.example.gov", DISCOVERY_DOC)
        assert metadata.token_endpoint == "https://idp.example.gov/token"
        assert metadata.end_session_endpoint == "https://idp.example.gov/logout"
        assert metadata.supports_pkce_s256()

    def test_issuer_mismatch_is_rejected(self):
        document = {**DISCOVERY_DOC, "issuer": "https://evil.example"}
        with pytest.raises(OIDCDiscoveryError):
            parse_provider_metadata("https://idp.example.gov", document)

    def test_missing_endpoint_is_rejected(self):
        document = {k: v for k, v in DISCOVERY_DOC.items() if k != "token_endpoint"}
        with pytest.raises(OIDCDiscoveryError):
            parse_provider_metadata("https://idp.example.gov", document)

    def test_pkce_unsupported_when_only_plain_advertised(self):
        document = {**DISCOVERY_DOC, "code_challenge_methods_supported": ["plain"]}
        metadata = parse_provider_metadata("https://idp.example.gov", document)
        assert not metadata.supports_pkce_s256()

    @pytest.mark.parametrize("issuer", [
        "http://localhost:8080/realms/atlas",
        "http://127.0.0.1:8080/realms/atlas",
        "http://[::1]:8080/realms/atlas",
        "http://127.0.0.2:8080/realms/atlas",
        "http://keycloak.localhost/realms/atlas",
        "http://KEYCLOAK.LOCALHOST./realms/atlas",
        "http://localhost./realms/atlas",
        "http://a.b.localhost/realms/atlas",
    ])
    def test_http_issuer_allowed_on_loopback(self, issuer):
        _validate_issuer_url(issuer)

    def test_http_issuer_on_loopback_logs_warning(self, caplog):
        with caplog.at_level(logging.WARNING, logger="atlas.core.oidc.discovery"):
            _validate_issuer_url("http://keycloak.localhost/realms/atlas")
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert "OIDC issuer uses http:// on loopback host 'keycloak.localhost'" in message
        assert "local development only" in message

    def test_testserver_issuer_is_not_loopback(self):
        with pytest.raises(OIDCDiscoveryError, match="on host 'testserver'"):
            _validate_issuer_url("http://testserver/realms/atlas")

    def test_https_issuer_logs_no_warning(self, caplog):
        with caplog.at_level(logging.WARNING, logger="atlas.core.oidc.discovery"):
            _validate_issuer_url("https://idp.example.gov/realms/atlas")
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.parametrize("issuer", [
        "http://idp.example.gov/realms/atlas",
        "http://localhost.example.gov/realms/atlas",
        "http://evil-localhost/realms/atlas",
        "http://localhost.evil.example/realms/atlas",
        "http://.localhost/realms/atlas",
        "http://localhost../realms/atlas",
        "http://a..localhost/realms/atlas",
        "http://127.example.gov/realms/atlas",
    ])
    def test_http_issuer_rejected_off_loopback(self, issuer):
        with pytest.raises(OIDCDiscoveryError) as excinfo:
            _validate_issuer_url(issuer)
        message = str(excinfo.value)
        # Names the host and says why it was refused.
        assert f"on host {urlparse(issuer).hostname!r}" in message
        assert "*.localhost" in message

    @pytest.mark.parametrize("issuer", [
        "keycloak.localhost:8080/realms/atlas",
        "idp.example.gov/realms/atlas",
        "https:///realms/atlas",
        "http://:8080/realms/atlas",
        "ftp://idp.example.gov/realms/atlas",
        "",
    ])
    def test_issuer_without_scheme_or_host_rejected(self, issuer):
        with pytest.raises(OIDCDiscoveryError, match="must be an absolute https:// URL") as excinfo:
            _validate_issuer_url(issuer)
        assert repr(issuer) in str(excinfo.value)

    @pytest.mark.parametrize("issuer", ["http://[::1", "https://[::1/realms/atlas",
                                        "https://idp.example.gov:notaport/realms"])
    def test_malformed_issuer_raises_discovery_error(self, issuer):
        with pytest.raises(OIDCDiscoveryError, match="OIDC issuer is not a valid URL"):
            _validate_issuer_url(issuer)

    def test_error_message_escapes_control_characters(self):
        with pytest.raises(OIDCDiscoveryError) as excinfo:
            _validate_issuer_url("keycloak.localhost/realms\nFORGED LOG LINE")
        assert "\n" not in str(excinfo.value)
        assert "\\nFORGED" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_malformed_issuer_surfaces_as_discovery_error(self):
        clear_metadata_cache()
        with pytest.raises(OIDCDiscoveryError, match="not a valid URL"):
            await get_provider_metadata("http://[::1")

    @pytest.mark.parametrize("key", [
        "authorization_endpoint", "token_endpoint", "jwks_uri",
        "userinfo_endpoint", "end_session_endpoint",
    ])
    def test_http_endpoint_rejected_for_https_issuer(self, key):
        document = dict(DISCOVERY_DOC, **{key: "http://idp.example.gov/" + key})
        with pytest.raises(OIDCDiscoveryError, match=key) as excinfo:
            parse_provider_metadata("https://idp.example.gov", document)
        assert "because the issuer is https://" in str(excinfo.value)
        assert "'idp.example.gov'" in str(excinfo.value)

    @pytest.mark.parametrize("key", ["token_endpoint", "jwks_uri"])
    def test_http_loopback_endpoint_rejected_for_https_issuer(self, key):
        document = dict(DISCOVERY_DOC, **{key: "http://keycloak.localhost/" + key})
        with pytest.raises(OIDCDiscoveryError, match="because the issuer is https://"):
            parse_provider_metadata("https://idp.example.gov", document)

    @staticmethod
    def _loopback_document(issuer):
        return {k: (v.replace("https://idp.example.gov", issuer) if isinstance(v, str) else v)
                for k, v in DISCOVERY_DOC.items()}

    @pytest.mark.parametrize("key", [
        "authorization_endpoint", "token_endpoint", "jwks_uri",
        "userinfo_endpoint", "end_session_endpoint",
    ])
    def test_off_loopback_http_endpoint_rejected_for_http_issuer(self, key):
        issuer = "http://keycloak.localhost/realms/atlas"
        document = self._loopback_document(issuer)
        document[key] = "http://idp.example.gov/" + key
        with pytest.raises(OIDCDiscoveryError, match=key) as excinfo:
            parse_provider_metadata(issuer, document)
        assert "'idp.example.gov'" in str(excinfo.value)

    def test_http_endpoints_allowed_on_loopback_for_http_issuer(self):
        issuer = "http://keycloak.localhost/realms/atlas"
        metadata = parse_provider_metadata(issuer, self._loopback_document(issuer))
        assert metadata.token_endpoint == f"{issuer}/token"

    def test_https_endpoints_allowed_for_http_issuer(self):
        document = self._loopback_document("http://localhost:8080")
        document["token_endpoint"] = "https://idp.example.gov/token"
        metadata = parse_provider_metadata("http://localhost:8080", document)
        assert metadata.token_endpoint == "https://idp.example.gov/token"

    @pytest.mark.parametrize("key", ["userinfo_endpoint", "end_session_endpoint"])
    @pytest.mark.parametrize("value", [0, [], False, {}])
    def test_falsy_malformed_optional_endpoint_rejected(self, key, value):
        document = dict(DISCOVERY_DOC, **{key: value})
        with pytest.raises(OIDCDiscoveryError, match=f"{key} must be a URL string"):
            parse_provider_metadata("https://idp.example.gov", document)

    @pytest.mark.parametrize("value", [None, ""])
    def test_absent_optional_endpoint_is_allowed(self, value):
        document = dict(DISCOVERY_DOC, userinfo_endpoint=value)
        assert parse_provider_metadata("https://idp.example.gov", document)

    @pytest.mark.parametrize("value", ["/token", "https://[::1/token", 42])
    def test_malformed_endpoint_rejected(self, value):
        document = dict(DISCOVERY_DOC, token_endpoint=value)
        with pytest.raises(OIDCDiscoveryError, match="token_endpoint"):
            parse_provider_metadata("https://idp.example.gov", document)

    def test_issuer_mismatch_names_both_issuers(self):
        document = dict(DISCOVERY_DOC, issuer="https://evil.example")
        with pytest.raises(OIDCDiscoveryError) as excinfo:
            parse_provider_metadata("https://idp.example.gov", document)
        assert "'https://evil.example'" in str(excinfo.value)
        assert "'https://idp.example.gov'" in str(excinfo.value)

    def test_pkce_assumed_when_not_advertised(self):
        document = {k: v for k, v in DISCOVERY_DOC.items()
                    if k != "code_challenge_methods_supported"}
        metadata = parse_provider_metadata("https://idp.example.gov", document)
        assert metadata.supports_pkce_s256()


# -- PKCE and the authorization request ------------------------------------


class TestAuthorizationRequest:
    def test_pkce_challenge_is_s256_of_verifier(self):
        verifier, challenge = generate_pkce_pair()
        expected = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii")).digest()
        ).decode("ascii").rstrip("=")
        assert challenge == expected
        assert "=" not in challenge
        assert 43 <= len(verifier) <= 128

    def test_pkce_pairs_are_unique(self):
        assert generate_pkce_pair()[0] != generate_pkce_pair()[0]

    def test_authorize_url_carries_pkce_and_nonce(self):
        url = build_authorize_url(
            authorization_endpoint="https://idp.example.gov/authorize",
            client_id="atlas",
            redirect_uri="https://atlas.example.gov/auth/oidc/callback",
            scope="openid email",
            state="state-value",
            code_challenge="challenge-value",
            nonce="nonce-value",
        )
        assert url.startswith("https://idp.example.gov/authorize?")
        assert "code_challenge=challenge-value" in url
        assert "code_challenge_method=S256" in url
        assert "response_type=code" in url
        assert "nonce=nonce-value" in url

    def test_authorize_url_appends_to_existing_query(self):
        url = build_authorize_url(
            authorization_endpoint="https://idp.example.gov/authorize?tenant=a",
            client_id="atlas",
            redirect_uri="https://atlas.example.gov/cb",
            scope="openid",
            state="s",
            code_challenge="c",
            nonce="n",
        )
        assert "?tenant=a&" in url

    def test_normalize_scopes_inserts_openid_and_dedupes(self):
        assert normalize_scopes("email email profile") == "openid email profile"
        assert normalize_scopes(None) == "openid"

    def test_extract_user_identifier_falls_back(self):
        assert extract_user_identifier({"email": "a@b.gov"}) == "a@b.gov"
        assert extract_user_identifier({"preferred_username": "abc"}) == "abc"
        assert extract_user_identifier({"sub": "xyz"}) == "xyz"
        assert extract_user_identifier({}) is None


# -- Confidential client authentication ------------------------------------


class TestClientAuthentication:
    def test_client_secret_basic_uses_http_basic(self):
        credentials = build_client_credentials(
            client_id="atlas",
            token_endpoint="https://idp.example.gov/token",
            auth_method="client_secret_basic",
            client_secret="shhh",
        )
        assert credentials.basic_auth == ("atlas", "shhh")
        assert credentials.form_fields == {}

    def test_client_secret_post_uses_form_body(self):
        credentials = build_client_credentials(
            client_id="atlas",
            token_endpoint="https://idp.example.gov/token",
            auth_method="client_secret_post",
            client_secret="shhh",
        )
        assert credentials.basic_auth is None
        assert credentials.form_fields["client_secret"] == "shhh"

    def test_missing_secret_is_rejected(self):
        with pytest.raises(ClientAuthenticationError):
            build_client_credentials(
                client_id="atlas",
                token_endpoint="https://idp.example.gov/token",
                auth_method="client_secret_basic",
            )

    def test_unknown_method_is_rejected(self):
        with pytest.raises(ClientAuthenticationError):
            build_client_credentials(
                client_id="atlas",
                token_endpoint="https://idp.example.gov/token",
                auth_method="magic",
            )

    def test_private_key_jwt_produces_verifiable_assertion(self, rsa_key_file):
        path, public_key = rsa_key_file
        credentials = build_client_credentials(
            client_id="atlas",
            token_endpoint="https://idp.example.gov/token",
            auth_method="private_key_jwt",
            private_key_path=str(path),
            private_key_id="key-1",
        )
        assertion = credentials.form_fields["client_assertion"]
        assert credentials.basic_auth is None
        assert credentials.form_fields["client_assertion_type"] == (
            "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
        )
        assert jwt.get_unverified_header(assertion)["kid"] == "key-1"

        claims = jwt.decode(
            assertion,
            public_key,
            algorithms=["RS256"],
            audience="https://idp.example.gov/token",
        )
        assert claims["iss"] == "atlas"
        assert claims["sub"] == "atlas"
        assert claims["exp"] > claims["iat"]

    def test_private_key_jwt_requires_a_key_path(self):
        with pytest.raises(ClientAuthenticationError):
            build_client_credentials(
                client_id="atlas",
                token_endpoint="https://idp.example.gov/token",
                auth_method="private_key_jwt",
            )

    def test_assertions_have_unique_jti(self, rsa_key_file):
        path, _ = rsa_key_file
        first = build_client_assertion(
            client_id="atlas",
            token_endpoint="https://idp.example.gov/token",
            private_key_path=str(path),
        )
        second = build_client_assertion(
            client_id="atlas",
            token_endpoint="https://idp.example.gov/token",
            private_key_path=str(path),
        )
        decode = lambda token: jwt.decode(token, options={"verify_signature": False})  # noqa: E731
        assert decode(first)["jti"] != decode(second)["jti"]

    def test_unsupported_algorithm_is_rejected(self, rsa_key_file):
        path, _ = rsa_key_file
        with pytest.raises(ClientAuthenticationError):
            build_client_assertion(
                client_id="atlas",
                token_endpoint="https://idp.example.gov/token",
                private_key_path=str(path),
                algorithm="HS256",
            )


# -- Session store ---------------------------------------------------------


class TestSessionStore:
    def test_create_and_get(self):
        store = OIDCSessionStore()
        session = store.create(user_id="a@b.gov", access_token="at")
        assert store.get(session.session_id).user_id == "a@b.gov"

    def test_expired_session_is_dropped(self):
        store = OIDCSessionStore()
        session = store.create(user_id="a@b.gov", max_age_seconds=60)
        session.expires_at = time.time() - 1
        assert store.get(session.session_id) is None
        assert store.count() == 0

    def test_remove(self):
        store = OIDCSessionStore()
        session = store.create(user_id="a@b.gov")
        first_removal = store.remove(session.session_id)
        second_removal = store.remove(session.session_id)
        assert first_removal is True
        assert second_removal is False

    def test_capacity_evicts_oldest(self):
        store = OIDCSessionStore(max_sessions=2)
        first = store.create(user_id="one@b.gov")
        first.created_at = 0
        store.create(user_id="two@b.gov")
        store.create(user_id="three@b.gov")
        assert store.get(first.session_id) is None
        assert store.count() <= 2

    def test_refresh_token_is_kept_when_response_omits_it(self):
        store = OIDCSessionStore()
        session = store.create(user_id="a@b.gov", refresh_token="rt")
        store.update_tokens(session.session_id, access_token="new", refresh_token=None)
        assert store.get(session.session_id).refresh_token == "rt"

    def test_public_dict_hides_token_material(self):
        store = OIDCSessionStore()
        session = store.create(
            user_id="a@b.gov",
            access_token="SECRET-ACCESS-TOKEN",
            refresh_token="SECRET-REFRESH-TOKEN",
        )
        public = session.to_public_dict()
        assert "SECRET-ACCESS-TOKEN" not in str(public)
        assert "SECRET-REFRESH-TOKEN" not in str(public)
        assert public["has_refresh_token"] is True

    def test_iter_sessions_skips_expired(self):
        store = OIDCSessionStore()
        live = store.create(user_id="live@b.gov")
        dead = store.create(user_id="dead@b.gov")
        dead.expires_at = time.time() - 1
        assert [s.session_id for s in store.iter_sessions()] == [live.session_id]


# -- Delegation ------------------------------------------------------------


def _credentials_factory():
    from atlas.core.oidc.client_authentication import ClientCredentials

    return lambda: ClientCredentials(basic_auth=("atlas", "shhh"))


class TestDelegation:
    @pytest.mark.asyncio
    async def test_token_exchange_sends_rfc8693_grant(self):
        provider = TokenExchangeProvider("https://idp.example.gov/token", _credentials_factory())
        captured = {}

        async def fake_post(endpoint, data, credentials):
            captured.update(data)
            return {"access_token": "downstream", "expires_in": 300, "scope": "read"}

        with patch("atlas.core.oidc.delegation._post_delegation_request", side_effect=fake_post):
            token = await provider.exchange(
                DelegationRequest(
                    user_id="a@b.gov",
                    subject_token="user-token",
                    audience="api://downstream",
                    scope="read",
                )
            )

        assert captured["grant_type"] == "urn:ietf:params:oauth:grant-type:token-exchange"
        assert captured["subject_token"] == "user-token"
        assert captured["audience"] == "api://downstream"
        assert token.access_token == "downstream"
        assert token.expires_at is not None

    @pytest.mark.asyncio
    async def test_token_exchange_requires_an_audience(self):
        provider = TokenExchangeProvider("https://idp.example.gov/token", _credentials_factory())
        with pytest.raises(DelegationError):
            await provider.exchange(
                DelegationRequest(user_id="a@b.gov", subject_token="user-token")
            )

    @pytest.mark.asyncio
    async def test_entra_obo_derives_default_scope_from_audience(self):
        provider = EntraOboProvider("https://login.microsoftonline.com/t/token", _credentials_factory())
        captured = {}

        async def fake_post(endpoint, data, credentials):
            captured.update(data)
            return {"access_token": "downstream", "expires_in": 300}

        with patch("atlas.core.oidc.delegation._post_delegation_request", side_effect=fake_post):
            await provider.exchange(
                DelegationRequest(
                    user_id="a@b.gov", subject_token="user-token", audience="api://downstream"
                )
            )

        assert captured["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
        assert captured["requested_token_use"] == "on_behalf_of"
        assert captured["scope"] == "api://downstream/.default"
        assert captured["assertion"] == "user-token"

    def test_build_provider_rejects_unknown_name(self):
        with pytest.raises(DelegationError):
            build_provider("nope", "https://idp.example.gov/token", _credentials_factory())

    @pytest.mark.asyncio
    async def test_manager_caches_and_invalidates(self):
        calls = []

        class CountingProvider(TokenExchangeProvider):
            async def exchange(self, request):
                calls.append(request)
                return DelegatedToken(
                    access_token=f"token-{len(calls)}", expires_at=time.time() + 600
                )

        manager = DelegationManager(
            CountingProvider("https://idp.example.gov/token", _credentials_factory())
        )
        request = DelegationRequest(
            user_id="a@b.gov", subject_token="user-token", audience="api://downstream"
        )
        first = await manager.get_token(request)
        second = await manager.get_token(request)
        assert first.access_token == second.access_token == "token-1"
        assert len(calls) == 1

        # Case-insensitive: the cache key normalises the user id.
        invalidated = manager.invalidate_user("A@B.GOV")
        assert invalidated == 1
        third = await manager.get_token(request)
        assert third.access_token == "token-2"

    @pytest.mark.asyncio
    async def test_manager_does_not_cache_tokens_without_expiry(self):
        class NoExpiryProvider(TokenExchangeProvider):
            async def exchange(self, request):
                return DelegatedToken(access_token="token", expires_at=None)

        manager = DelegationManager(
            NoExpiryProvider("https://idp.example.gov/token", _credentials_factory())
        )
        request = DelegationRequest(
            user_id="a@b.gov", subject_token="t", audience="api://downstream"
        )
        token = await manager.get_token(request)
        assert token.access_token == "token"
        assert manager._cache == {}

    def test_different_audiences_get_different_cache_keys(self):
        base = dict(user_id="a@b.gov", subject_token="t")
        one = DelegationRequest(audience="api://one", **base).cache_key()
        two = DelegationRequest(audience="api://two", **base).cache_key()
        assert one != two


# -- Routes ----------------------------------------------------------------


class _Settings:
    """Minimal stand-in for AppSettings covering the OIDC fields."""

    def __init__(self, **overrides):
        self.feature_oidc_auth_enabled = True
        self.oidc_issuer = "https://idp.example.gov"
        self.oidc_client_id = "atlas"
        self.oidc_client_secret = "shhh"
        self.oidc_client_auth_method = "client_secret_basic"
        self.oidc_private_key_path = None
        self.oidc_private_key_id = None
        self.oidc_private_key_algorithm = "RS256"
        self.oidc_redirect_uri = "https://atlas.example.gov/auth/oidc/callback"
        self.oidc_scopes = "openid profile email"
        self.oidc_session_secret = "test-session-secret"
        self.oidc_username_claim = "email"
        self.oidc_session_max_age_seconds = 3600
        self.oidc_post_logout_redirect_uri = None
        self.feature_oidc_delegation_enabled = False
        self.oidc_delegation_provider = "token_exchange"
        self.oidc_delegation_token_endpoint = None
        self.oidc_delegation_min_ttl_seconds = 60
        for key, value in overrides.items():
            setattr(self, key, value)


@pytest.fixture
def discovery_stub(monkeypatch):
    """Serve ``document`` as the IdP's discovery document, scoped to discovery.py.

    Only ``atlas.core.oidc.discovery`` sees the stub (its ``httpx`` name is
    replaced, not the httpx module), the only URL it answers is the issuer's
    discovery URL, and the metadata cache is cleared before and after.
    """
    from types import SimpleNamespace

    import httpx as real_httpx

    requested = []

    def install(document, issuer="https://idp.example.gov"):
        expected = f"{issuer}/.well-known/openid-configuration"

        class _Response:
            def raise_for_status(self):
                pass

            def json(self):
                return document

        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url, **kwargs):
                requested.append(url)
                assert url == expected, f"unexpected discovery fetch: {url}"
                return _Response()

        monkeypatch.setattr(
            "atlas.core.oidc.discovery.httpx",
            SimpleNamespace(AsyncClient=_Client, HTTPError=real_httpx.HTTPError),
        )
        return requested

    clear_metadata_cache()
    try:
        yield install
    finally:
        clear_metadata_cache()


@pytest.fixture
def oidc_app():
    """A tiny app carrying only the OIDC routers plus session middleware."""
    from atlas.routes import oidc_auth_routes

    app = FastAPI()
    app.include_router(oidc_auth_routes.browser_router)
    app.include_router(oidc_auth_routes.api_router)
    app.add_middleware(SessionMiddleware, secret_key="test-session-secret")
    return app


@pytest.fixture
def metadata():
    return ProviderMetadata(
        issuer="https://idp.example.gov",
        authorization_endpoint="https://idp.example.gov/authorize",
        token_endpoint="https://idp.example.gov/token",
        jwks_uri="https://idp.example.gov/jwks",
        end_session_endpoint="https://idp.example.gov/logout",
        code_challenge_methods_supported=["S256"],
    )


def _patch_settings(settings):
    return patch(
        "atlas.routes.oidc_auth_routes.app_factory.get_config_manager",
        return_value=type("CM", (), {"app_settings": settings})(),
    )


class TestOIDCRoutes:
    def test_login_works_when_sha1_is_unavailable(self, oidc_app, metadata, monkeypatch):
        def reject_sha1(*args, **kwargs):
            raise ValueError("SHA-1 is unavailable")

        monkeypatch.setattr(hashlib, "sha1", reject_sha1)
        with _patch_settings(_Settings()), patch(
            "atlas.routes.oidc_auth_routes.get_provider_metadata",
            AsyncMock(return_value=metadata),
        ):
            response = TestClient(oidc_app).get("/auth/oidc/login", follow_redirects=False)

        assert response.status_code == 302
        assert "session" in response.cookies

    def test_login_redirects_to_the_idp_with_pkce(self, oidc_app, metadata):
        with _patch_settings(_Settings()), patch(
            "atlas.routes.oidc_auth_routes.get_provider_metadata",
            AsyncMock(return_value=metadata),
        ):
            client = TestClient(oidc_app)
            response = client.get("/auth/oidc/login", follow_redirects=False)

        assert response.status_code == 302
        location = response.headers["location"]
        assert location.startswith("https://idp.example.gov/authorize?")
        assert "code_challenge_method=S256" in location
        assert "client_id=atlas" in location

    def test_repeated_logins_stop_redirecting_until_the_user_retries(self, oidc_app, metadata):
        """A sign-in that keeps failing after the IdP must not loop forever (#1292)."""
        from atlas.routes.oidc_login_guard import MAX_LOGIN_ATTEMPTS

        with _patch_settings(_Settings()), patch(
            "atlas.routes.oidc_auth_routes.get_provider_metadata",
            AsyncMock(return_value=metadata),
        ):
            client = TestClient(oidc_app)
            for _ in range(MAX_LOGIN_ATTEMPTS):
                assert client.get("/auth/oidc/login", follow_redirects=False).status_code == 302
            paused = client.get("/auth/oidc/login?next=/c/1", follow_redirects=False)
            assert paused.status_code == 429
            assert "location" not in paused.headers
            assert "retry=1" in paused.text and "%2Fc%2F1" in paused.text
            retried = client.get("/auth/oidc/login?retry=1", follow_redirects=False)
            assert retried.status_code == 302
            assert retried.headers["location"].startswith("https://idp.example.gov/authorize?")

    def test_status_is_503_when_the_session_store_is_unavailable(self, oidc_app, monkeypatch):
        from atlas.core.oidc.session_repository import OIDCSessionStoreUnavailable

        class _Down:
            backend = "redis"
            shared = True

            async def get(self, session_id):
                raise OIDCSessionStoreUnavailable("down")

        monkeypatch.setattr("atlas.core.oidc.session_repository._repository", _Down())
        with _patch_settings(_Settings()):
            response = TestClient(oidc_app).get("/api/auth/oidc/status")
        assert response.status_code == 503
        assert response.headers["retry-after"]

    def test_logout_keeps_the_cookie_when_the_store_cannot_revoke(self, oidc_app, monkeypatch):
        """A logout other replicas never saw must not be reported as done (#1292)."""
        from fastapi import Request

        from atlas.core.oidc.session import SESSION_COOKIE_KEY
        from atlas.core.oidc.session_repository import OIDCSessionStoreUnavailable

        class _Down:
            backend = "redis"
            shared = True

            async def get(self, session_id):
                raise OIDCSessionStoreUnavailable("down")

            async def remove(self, session_id):
                raise OIDCSessionStoreUnavailable("down")

        captured = {}
        app = oidc_app

        @app.get("/auth/oidc/test-establish")
        async def establish(request: Request):
            request.session[SESSION_COOKIE_KEY] = "sid-1"
            return {}

        @app.get("/auth/oidc/test-read")
        async def read(request: Request):
            captured["sid"] = request.session.get(SESSION_COOKIE_KEY)
            return {}

        monkeypatch.setattr("atlas.core.oidc.session_repository._repository", _Down())
        with _patch_settings(_Settings()):
            client = TestClient(app)
            client.get("/auth/oidc/test-establish")
            response = _post_logout(client)
            assert response.status_code == 503
            assert "location" not in response.headers
            # The retry is another same-origin POST form, never a GET link.
            assert 'method="post" action="/auth/oidc/logout"' in response.text
            client.get("/auth/oidc/test-read")
        assert captured["sid"] == "sid-1"

    def _signed_in(self, oidc_app, monkeypatch):
        import asyncio

        from fastapi import Request

        from atlas.core.oidc.session import SESSION_COOKIE_KEY, OIDCSessionStore
        from atlas.core.oidc.session_repository import InMemoryOIDCSessionRepository

        repo = InMemoryOIDCSessionRepository(OIDCSessionStore())
        monkeypatch.setattr("atlas.core.oidc.session_repository._repository", repo)
        session = asyncio.run(repo.create(user_id="alice@example.gov", access_token="t"))

        @oidc_app.get("/auth/oidc/test-establish-real")
        async def establish(request: Request):
            request.session[SESSION_COOKIE_KEY] = session.session_id
            return {}

        client = TestClient(oidc_app)
        client.get("/auth/oidc/test-establish-real")
        return client, repo, session

    def test_get_logout_only_shows_a_confirmation_form(self, oidc_app, monkeypatch):
        """A GET (any site's link or image) never signs anyone out."""
        with _patch_settings(_Settings()):
            client, repo, session = self._signed_in(oidc_app, monkeypatch)
            for headers in ({}, {"Sec-Fetch-Site": "same-site"}, {"Sec-Fetch-Site": "cross-site"}):
                page = client.get("/auth/oidc/logout", headers=headers, follow_redirects=False)
                assert page.status_code == 200
                assert 'method="post" action="/auth/oidc/logout"' in page.text
                assert 'name="csrf_token"' in page.text
        import asyncio
        assert asyncio.run(repo.get(session.session_id)) is not None

    @pytest.mark.parametrize("data,headers", [
        (None, {}),                                    # no token at all (no Fetch Metadata either)
        ({"csrf_token": "forged"}, {}),               # wrong token in the form
        (None, {"X-CSRF-Token": "forged"}),           # wrong token in the header
    ])
    def test_post_logout_without_the_session_token_is_refused(
        self, oidc_app, monkeypatch, data, headers
    ):
        with _patch_settings(_Settings()):
            client, repo, session = self._signed_in(oidc_app, monkeypatch)
            client.get("/auth/oidc/logout")  # mints the real token
            response = client.post(
                "/auth/oidc/logout", data=data, headers=headers, follow_redirects=False,
            )
        assert response.status_code == 403
        assert "location" not in response.headers
        import asyncio
        assert asyncio.run(repo.get(session.session_id)) is not None

    def test_a_token_from_another_browser_session_is_refused(self, oidc_app, monkeypatch):
        with _patch_settings(_Settings()):
            client, repo, session = self._signed_in(oidc_app, monkeypatch)
            other = TestClient(oidc_app)
            foreign = _csrf_token(other)
            response = client.post(
                "/auth/oidc/logout", data={"csrf_token": foreign}, follow_redirects=False,
            )
        assert response.status_code == 403
        import asyncio
        assert asyncio.run(repo.get(session.session_id)) is not None

    def test_post_logout_with_the_form_token_signs_out(self, oidc_app, monkeypatch):
        with _patch_settings(_Settings(oidc_issuer=None)):
            client, repo, session = self._signed_in(oidc_app, monkeypatch)
            response = _post_logout(client)
        assert response.status_code == 303
        assert response.headers["location"] == "/?oidc_auth=logged_out"
        import asyncio
        assert asyncio.run(repo.get(session.session_id)) is None

    def test_a_script_posts_logout_with_the_status_token(self, oidc_app, monkeypatch):
        with _patch_settings(_Settings(oidc_issuer=None)):
            client, repo, session = self._signed_in(oidc_app, monkeypatch)
            token = client.get("/api/auth/oidc/status").json()["logout_csrf_token"]
            assert token
            response = client.post(
                "/auth/oidc/logout", headers={"X-CSRF-Token": token}, follow_redirects=False,
            )
        assert response.status_code == 303
        import asyncio
        assert asyncio.run(repo.get(session.session_id)) is None

    def test_status_offers_no_logout_token_when_signed_out(self, oidc_app):
        with _patch_settings(_Settings()):
            body = TestClient(oidc_app).get("/api/auth/oidc/status").json()
        assert body["authenticated"] is False
        assert body["logout_csrf_token"] is None

    def test_login_with_malformed_issuer_redirects_instead_of_500(self, oidc_app):
        clear_metadata_cache()
        with _patch_settings(_Settings(oidc_issuer="http://[::1")):
            response = TestClient(oidc_app).get("/auth/oidc/login", follow_redirects=False)

        assert response.status_code == 302
        assert response.headers["location"] == "/?oidc_error=discovery_failed"

    @pytest.mark.parametrize("key", ["token_endpoint", "end_session_endpoint"])
    def test_login_refuses_http_endpoint_under_https_issuer(
        self, oidc_app, discovery_stub, caplog, key
    ):
        """Real discovery (only the HTTP fetch is stubbed) through the login route."""
        requested = discovery_stub(dict(DISCOVERY_DOC, **{key: f"http://idp.example.gov/{key}"}))
        with _patch_settings(_Settings()), caplog.at_level(logging.ERROR):
            response = TestClient(oidc_app).get("/auth/oidc/login", follow_redirects=False)

        assert requested == ["https://idp.example.gov/.well-known/openid-configuration"]
        assert response.status_code == 302
        assert response.headers["location"] == "/?oidc_error=discovery_failed"
        assert any(key in r.getMessage() and "because the issuer is https://" in r.getMessage()
                   for r in caplog.records)

    @pytest.mark.asyncio
    async def test_refresh_under_http_token_endpoint_fails_cleanly(self, discovery_stub, caplog, monkeypatch):
        """Refresh hits the same rule: no exception, no token, a logged reason,
        and the token endpoint is never called with the client secret."""
        from atlas.core.oidc import session_refresh
        requested = discovery_stub(dict(DISCOVERY_DOC, token_endpoint="http://idp.example.gov/token"))
        refresh = AsyncMock()
        from atlas.core.oidc.session_repository import InMemoryOIDCSessionRepository
        store = OIDCSessionStore()
        monkeypatch.setattr(
            "atlas.core.oidc.session_repository._repository", InMemoryOIDCSessionRepository(store)
        )
        session = store.create(
            user_id="user@example.gov", access_token="old",
            refresh_token="r1", access_token_expires_at=time.time() - 1,
        )
        with patch.object(session_refresh, "refresh_access_token", refresh), \
                caplog.at_level(logging.WARNING, logger="atlas.core.oidc.session_refresh"):
            token = await session_refresh.ensure_fresh_access_token(session, settings=_Settings())

        assert requested == ["https://idp.example.gov/.well-known/openid-configuration"]
        assert token is None
        refresh.assert_not_called()
        assert any("token_endpoint" in r.getMessage() and "because the issuer is https://"
                   in r.getMessage() for r in caplog.records)

    def test_login_is_404_when_disabled(self, oidc_app):
        with _patch_settings(_Settings(feature_oidc_auth_enabled=False)):
            client = TestClient(oidc_app)
            assert client.get("/auth/oidc/login", follow_redirects=False).status_code == 404

    def test_callback_rejects_state_mismatch(self, oidc_app):
        with _patch_settings(_Settings()):
            client = TestClient(oidc_app)
            response = client.get(
                "/auth/oidc/callback?code=abc&state=not-the-one", follow_redirects=False
            )
        assert response.status_code == 302
        assert response.headers["location"] == "/?oidc_error=invalid_state"

    def test_callback_maps_unknown_idp_error_to_a_fixed_code(self, oidc_app):
        with _patch_settings(_Settings()):
            client = TestClient(oidc_app)
            response = client.get(
                "/auth/oidc/callback?error=%3Cscript%3E", follow_redirects=False
            )
        assert response.headers["location"] == "/?oidc_error=unknown_error"

    def test_callback_passes_through_known_error(self, oidc_app):
        with _patch_settings(_Settings()):
            client = TestClient(oidc_app)
            response = client.get(
                "/auth/oidc/callback?error=access_denied", follow_redirects=False
            )
        assert response.headers["location"] == "/?oidc_error=access_denied"

    def test_full_login_establishes_a_session(self, oidc_app, metadata):
        settings = _Settings()
        claims = {"email": "user@example.gov", "sub": "subject-1"}

        with _patch_settings(settings), patch(
            "atlas.routes.oidc_auth_routes.get_provider_metadata",
            AsyncMock(return_value=metadata),
        ), patch(
            "atlas.routes.oidc_auth_routes.exchange_code_for_tokens",
            AsyncMock(return_value={
                "access_token": "user-access-token",
                "refresh_token": "user-refresh-token",
                "id_token": "id-token",
                "expires_in": 3600,
                "scope": "openid email",
            }),
        ), patch(
            "atlas.routes.oidc_auth_routes.validate_id_token",
            AsyncMock(return_value=claims),
        ):
            client = TestClient(oidc_app)
            login = client.get("/auth/oidc/login", follow_redirects=False)
            state = login.headers["location"].split("state=")[1].split("&")[0]

            callback = client.get(
                f"/auth/oidc/callback?code=abc&state={state}", follow_redirects=False
            )
            assert callback.status_code == 302
            assert callback.headers["location"] == "/"

            status = client.get("/api/auth/oidc/status").json()

        assert status["enabled"] is True
        assert status["authenticated"] is True
        assert status["session"]["user"] == "user@example.gov"
        # Token material must never reach the browser.
        assert "user-refresh-token" not in str(status)
        assert "user-access-token" not in str(status)

    def test_login_next_parameter_cannot_be_an_open_redirect(self, oidc_app, metadata):
        settings = _Settings()
        with _patch_settings(settings), patch(
            "atlas.routes.oidc_auth_routes.get_provider_metadata",
            AsyncMock(return_value=metadata),
        ), patch(
            "atlas.routes.oidc_auth_routes.exchange_code_for_tokens",
            AsyncMock(return_value={"id_token": "id-token", "access_token": "at"}),
        ), patch(
            "atlas.routes.oidc_auth_routes.validate_id_token",
            AsyncMock(return_value={"email": "user@example.gov"}),
        ):
            client = TestClient(oidc_app)
            login = client.get(
                "/auth/oidc/login?next=https://evil.example/steal", follow_redirects=False
            )
            state = login.headers["location"].split("state=")[1].split("&")[0]
            callback = client.get(
                f"/auth/oidc/callback?code=abc&state={state}", follow_redirects=False
            )
        assert callback.headers["location"] == "/"

    def test_login_next_parameter_keeps_a_relative_path(self, oidc_app, metadata):
        with _patch_settings(_Settings()), patch(
            "atlas.routes.oidc_auth_routes.get_provider_metadata",
            AsyncMock(return_value=metadata),
        ), patch(
            "atlas.routes.oidc_auth_routes.exchange_code_for_tokens",
            AsyncMock(return_value={"id_token": "id-token", "access_token": "at"}),
        ), patch(
            "atlas.routes.oidc_auth_routes.validate_id_token",
            AsyncMock(return_value={"email": "user@example.gov"}),
        ):
            client = TestClient(oidc_app)
            login = client.get("/auth/oidc/login?next=/workspace", follow_redirects=False)
            state = login.headers["location"].split("state=")[1].split("&")[0]
            callback = client.get(
                f"/auth/oidc/callback?code=abc&state={state}", follow_redirects=False
            )
        assert callback.headers["location"] == "/workspace"

    def test_status_reports_disabled_without_touching_the_session(self, oidc_app):
        with _patch_settings(_Settings(feature_oidc_auth_enabled=False)):
            client = TestClient(oidc_app)
            body = client.get("/api/auth/oidc/status").json()
        assert body == {"enabled": False, "authenticated": False, "session": None}

    def test_logout_uses_the_provider_end_session_endpoint(self, oidc_app, metadata):
        with _patch_settings(_Settings()), patch(
            "atlas.routes.oidc_auth_routes.get_provider_metadata",
            AsyncMock(return_value=metadata),
        ):
            client = TestClient(oidc_app)
            response = _post_logout(client)
        assert response.status_code == 303
        assert response.headers["location"].startswith("https://idp.example.gov/logout?")

    def test_logout_warns_when_discovery_fails(self, oidc_app, caplog):
        with _patch_settings(_Settings()), patch(
            "atlas.routes.oidc_auth_routes.get_provider_metadata",
            AsyncMock(side_effect=OIDCDiscoveryError("OIDC issuer is not a valid URL")),
        ), caplog.at_level(logging.WARNING, logger="atlas.routes.oidc_auth_routes"):
            response = _post_logout(TestClient(oidc_app))
        assert response.headers["location"] == "/?oidc_auth=logged_out"
        assert any("skipping IdP sign-out" in r.getMessage() and "not a valid URL" in r.getMessage()
                   for r in caplog.records if r.levelno == logging.WARNING)


def _csrf_token(client) -> str:
    """The logout CSRF token, read the way a browser gets it: from the form."""
    import re as _re

    page = client.get("/auth/oidc/logout")
    match = _re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match, page.text
    return match.group(1)


def _post_logout(client):
    return client.post(
        "/auth/oidc/logout", data={"csrf_token": _csrf_token(client)}, follow_redirects=False,
    )


# -- Middleware integration -------------------------------------------------


class TestSafeReturnTo:
    """The post-login destination must never leave the site."""

    @pytest.mark.parametrize("raw", [
        None,
        "",
        "https://evil.example/steal",
        "//evil.example",
        "/\\evil.example",
        "\\evil.example",
        "javascript:alert(1)",
        "relative/path",
        "/" + "a" * 600,
    ])
    def test_unsafe_destinations_fall_back_to_root(self, raw):
        from atlas.routes.oidc_auth_routes import _safe_return_to

        assert _safe_return_to(raw) == "/"

    @pytest.mark.parametrize("raw", ["/", "/workspace", "/chat?id=abc#top", "/a/b/c"])
    def test_same_site_paths_are_preserved(self, raw):
        from atlas.routes.oidc_auth_routes import _safe_return_to

        assert _safe_return_to(raw) == raw


class TestMiddlewareOIDCSession:
    """AuthMiddleware must accept an OIDC session as a first-class auth source."""

    def _build_app(self, *, oidc_enabled=True, proxy_secret_enabled=True):
        from fastapi import Request as FastAPIRequest

        from atlas.core.middleware import AuthMiddleware
        from atlas.core.oidc.session import SESSION_COOKIE_KEY

        app = FastAPI()

        @app.get("/api/whoami")
        async def whoami(request: FastAPIRequest):
            return {"user": request.state.user_email}

        # Lives under /auth/oidc/, which AuthMiddleware skips, so the test can
        # plant a session cookie the same way the real callback route does.
        @app.get("/auth/oidc/test-establish")
        async def establish(request: FastAPIRequest, sid: str):
            request.session[SESSION_COOKIE_KEY] = sid
            return {"ok": True}

        app.add_middleware(
            AuthMiddleware,
            debug_mode=False,
            proxy_secret_enabled=proxy_secret_enabled,
            proxy_secret="proxy-secret",
            oidc_enabled=oidc_enabled,
        )
        app.add_middleware(SessionMiddleware, secret_key="test-session-secret")
        return app

    def test_oidc_session_authenticates_without_a_header_or_proxy_secret(self):
        from atlas.core.oidc.session import get_session_store

        store = get_session_store()
        store.clear()
        session = store.create(user_id="user@example.gov")
        try:
            client = TestClient(self._build_app())
            client.get(f"/auth/oidc/test-establish?sid={session.session_id}")
            response = client.get("/api/whoami")
            assert response.status_code == 200
            assert response.json() == {"user": "user@example.gov"}
        finally:
            store.clear()

    def test_session_is_ignored_when_oidc_is_disabled(self):
        from atlas.core.oidc.session import get_session_store

        store = get_session_store()
        store.clear()
        session = store.create(user_id="user@example.gov")
        try:
            client = TestClient(
                self._build_app(oidc_enabled=False, proxy_secret_enabled=False)
            )
            client.get(f"/auth/oidc/test-establish?sid={session.session_id}")
            assert client.get("/api/whoami").status_code == 401
        finally:
            store.clear()

    def test_without_a_session_the_header_path_still_applies(self):
        from atlas.core.oidc.session import get_session_store

        get_session_store().clear()
        client = TestClient(self._build_app(proxy_secret_enabled=False))
        response = client.get("/api/whoami", headers={"X-User-Email": "header@example.gov"})
        assert response.json() == {"user": "header@example.gov"}

    def test_browser_redirect_preserves_the_requested_path(self):
        from fastapi import Request as FastAPIRequest

        from atlas.core.middleware import AuthMiddleware
        from atlas.core.oidc.session import get_session_store

        get_session_store().clear()
        app = FastAPI()

        @app.get("/workspace/abc")
        async def page(request: FastAPIRequest):
            return {"user": request.state.user_email}

        app.add_middleware(
            AuthMiddleware, debug_mode=False, proxy_secret_enabled=False, oidc_enabled=True
        )
        app.add_middleware(SessionMiddleware, secret_key="test-session-secret")

        response = TestClient(app).get("/workspace/abc?tab=1", follow_redirects=False)
        assert response.status_code == 302
        location = response.headers["location"]
        assert location.startswith("/auth/oidc/login?next=")
        assert "workspace" in location

    def test_missing_everything_is_still_rejected(self):
        from atlas.core.oidc.session import get_session_store

        get_session_store().clear()
        client = TestClient(self._build_app(proxy_secret_enabled=False))
        assert client.get("/api/whoami").status_code == 401

    def test_expired_session_does_not_authenticate(self):
        from atlas.core.oidc.session import get_session_store

        store = get_session_store()
        store.clear()
        session = store.create(user_id="user@example.gov", max_age_seconds=60)
        try:
            client = TestClient(self._build_app(proxy_secret_enabled=False))
            client.get(f"/auth/oidc/test-establish?sid={session.session_id}")
            session.expires_at = time.time() - 1
            assert client.get("/api/whoami").status_code == 401
        finally:
            store.clear()
