"""The email domain whitelist was removed (issue #1331).

Its settings (``FEATURE_DOMAIN_WHITELIST_ENABLED`` and the legacy alias
``FEATURE_DOE_LAB_CHECK_ENABLED``) and ``domain-whitelist.json`` must no longer
affect access: an authenticated user from any domain is admitted, while the
remaining controls (trusted-header authentication with the proxy secret) still
refuse an unauthenticated request.
"""

import importlib

import pytest

from atlas.modules.config.settings import AppSettings
from atlas.tests.test_header_auth_disabled import PROXY_SECRET, _run_atlas

OBSOLETE_FLAGS = ("FEATURE_DOMAIN_WHITELIST_ENABLED", "FEATURE_DOE_LAB_CHECK_ENABLED")


@pytest.mark.parametrize("module", ["atlas.core.domain_whitelist", "atlas.core.domain_whitelist_middleware"])
def test_the_whitelist_modules_are_gone(module):
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module)


@pytest.mark.parametrize("flag", OBSOLETE_FLAGS)
def test_obsolete_flags_are_not_settings(monkeypatch, flag):
    monkeypatch.setenv(flag, "true")
    settings = AppSettings()
    assert not hasattr(settings, "feature_domain_whitelist_enabled")
    assert "feature_domain_whitelist_enabled" not in AppSettings.model_fields


def test_real_app_ignores_obsolete_whitelist_flags():
    # Every obsolete flag on: a user from an unlisted domain still signs in by
    # header, and a request without the proxy secret is still refused.
    script = (
        "from fastapi.testclient import TestClient\n"
        "from atlas.main import app\n"
        "names = [m.cls.__name__ for m in app.user_middleware]\n"
        "print('DomainWhitelistMiddleware' in names, 'AuthMiddleware' in names)\n"
        "client = TestClient(app)\n"
        "ok = {'X-Proxy-Secret': 'proxy-secret', 'X-User-Email': 'someone@unlisted-domain.org'}\n"
        "print(client.get('/api/config', headers=ok).status_code)\n"
        "bad = {'X-User-Email': 'someone@unlisted-domain.org'}\n"
        "print(client.get('/api/config', headers=bad, follow_redirects=False).status_code)\n"
    )
    result = _run_atlas(script, {
        **{flag: "true" for flag in OBSOLETE_FLAGS},
        "FEATURE_HEADER_AUTH_ENABLED": "true",
        "FEATURE_OIDC_AUTH_ENABLED": "false",
        "FEATURE_PROXY_SECRET_ENABLED": "true",
        "PROXY_SECRET": PROXY_SECRET,
        "PROXY_SECRET_HEADER": "X-Proxy-Secret",
        "AUTH_USER_HEADER": "X-User-Email",
        "AUTH_USER_HEADER_TYPE": "email-string",
        "DEBUG_MODE": "false",
    })
    assert result.returncode == 0, result.stderr
    middleware, allowed, refused = result.stdout.strip().splitlines()[-3:]
    assert middleware == "False True"
    assert allowed == "200"
    assert refused in {"401", "403", "302", "307"}
