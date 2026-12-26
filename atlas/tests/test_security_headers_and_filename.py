import pytest
from main import app
from starlette.testclient import TestClient

from atlas.modules.config.config_manager import config_manager


def test_security_headers_present_by_default():
    client = TestClient(app)
    r = client.get("/api/files/healthz", headers={"X-User-Email": config_manager.app_settings.test_user})
    assert r.status_code == 200
    # HSTS intentionally omitted
    assert r.headers.get("X-Content-Type-Options") == "nosniff"
    assert r.headers.get("X-Frame-Options") in ("SAMEORIGIN", "DENY")
    assert r.headers.get("Referrer-Policy") is not None
    # CSP may be present per default value
    assert "Content-Security-Policy" in r.headers


def test_csp_includes_websocket_origins_for_configured_port():
    """CSP connect-src should include ws:// and wss:// for the configured port."""
    client = TestClient(app)
    r = client.get("/api/files/healthz", headers={"X-User-Email": config_manager.app_settings.test_user})
    csp = r.headers.get("Content-Security-Policy", "")
    port = config_manager.app_settings.port
    assert f"ws://localhost:{port}" in csp, f"CSP missing ws://localhost:{port}: {csp}"
    assert f"wss://localhost:{port}" in csp, f"CSP missing wss://localhost:{port}: {csp}"


def test_csp_includes_websocket_origins_for_non_default_port():
    """When port is set to a non-default value, CSP should include that port's WS origins."""
    original_port = config_manager.app_settings.port
    try:
        config_manager.app_settings.port = 9999
        client = TestClient(app)
        r = client.get("/api/files/healthz", headers={"X-User-Email": config_manager.app_settings.test_user})
        csp = r.headers.get("Content-Security-Policy", "")
        assert "ws://localhost:9999" in csp, f"CSP missing ws://localhost:9999: {csp}"
        assert "wss://localhost:9999" in csp, f"CSP missing wss://localhost:9999: {csp}"
        # Should NOT contain the old port
        if original_port != 9999:
            assert f"ws://localhost:{original_port}" not in csp
    finally:
        config_manager.app_settings.port = original_port


def test_download_filename_sanitized(monkeypatch):
    # Insert a file into mock S3 listing by calling upload
    from atlas.infrastructure.app_factory import app_factory
    app_factory.get_file_manager()

    # Prepare malicious filename
    bad_name = 'evil\r\nInjected.txt'
    content = "SGVsbG8="  # base64(Hello)

    async def upload_stub(user_email, filename, content_base64, content_type, tags, source_type):
        return {
            "key": "k_mal",
            "filename": filename,
            "size": 5,
            "content_type": "text/plain",
            "last_modified": "now",
            "etag": "etag",
            "tags": tags or {},
            "user_email": user_email,
        }

    async def get_stub(user_email, key):
        return {
            "key": key,
            "filename": bad_name,
            "size": 5,
            "content_base64": content,
            "content_type": "text/plain",
            "last_modified": "now",
            "etag": "etag",
            "tags": {},
        }

    # Patch storage client
    s3 = app_factory.get_file_storage()
    monkeypatch.setattr(s3, "upload_file", upload_stub)
    monkeypatch.setattr(s3, "get_file", get_stub)

    client = TestClient(app)

    # Trigger download endpoint directly (no need to actually upload first)
    r = client.get("/api/files/download/k_mal", headers={"X-User-Email": config_manager.app_settings.test_user})
    assert r.status_code == 200
    cd = r.headers.get("Content-Disposition", "")
    assert "\r" not in cd and "\n" not in cd
    assert cd.startswith("attachment;") or cd.startswith("inline;")
    assert r.headers.get("X-Content-Type-Options") == "nosniff"


@pytest.mark.parametrize("content_type, disposition", [
    ("image/svg+xml", "attachment"),  # can carry script
    ("image/svg+xml; charset=utf-8", "attachment"),
    ("image/SVG+xml", "attachment"),
    ("image/png", "inline"),
])
def test_download_opens_only_safe_images_inline(monkeypatch, content_type, disposition):
    from atlas.infrastructure.app_factory import app_factory

    async def get_stub(user_email, key):
        return {"key": key, "filename": "picture", "content_base64": "SGVsbG8=", "content_type": content_type}

    monkeypatch.setattr(app_factory.get_file_storage(), "get_file", get_stub)

    r = TestClient(app).get(
        "/api/files/download/k_img", headers={"X-User-Email": config_manager.app_settings.test_user}
    )

    assert r.status_code == 200
    assert r.headers["Content-Disposition"].startswith(f"{disposition};")
