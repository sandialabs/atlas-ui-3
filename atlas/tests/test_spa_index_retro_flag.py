"""index.html carries the live FEATURE_RETRO_THEMES_ENABLED for first paint (PR #1175)."""

import logging

from atlas.core import spa_index
from atlas.core.spa_index import BOOTSTRAP_TAG, render_spa_index

INDEX = (
    '<!doctype html><html><head>'
    '<script src="/theme-bootstrap.js" data-retro-themes="true"></script>'
    '<script type="module" src="/assets/index.js"></script></head></html>'
)


def test_stamps_disabled_flag(tmp_path):
    path = tmp_path / "index.html"
    path.write_text(INDEX)
    html = render_spa_index(path, False)
    assert '<script src="/theme-bootstrap.js" data-retro-runtime="false" data-allowed-themes="dark,light" data-retro-themes="true">' in html
    assert html.count("data-retro-runtime") == 1


def test_stamps_enabled_flag(tmp_path):
    path = tmp_path / "index.html"
    path.write_text(INDEX)
    assert 'data-retro-runtime="true"' in render_spa_index(path, True)


def test_page_without_bootstrap_tag_is_unchanged(tmp_path):
    path = tmp_path / "index.html"
    path.write_text("<html><body>custom</body></html>")
    assert render_spa_index(path, False) == "<html><body>custom</body></html>"
    assert BOOTSTRAP_TAG not in path.read_text()


def test_missing_bootstrap_tag_is_logged_once(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(spa_index, "_missing_tag_reported", set())
    path = tmp_path / "index.html"
    path.write_text("<html><body>custom</body></html>")
    with caplog.at_level(logging.WARNING, logger="atlas.core.spa_index"):
        render_spa_index(path, True)
        render_spa_index(path, True)
    warnings = [r for r in caplog.records if "no theme bootstrap tag" in r.getMessage()]
    assert len(warnings) == 1


def test_stamped_index_logs_nothing(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(spa_index, "_missing_tag_reported", set())
    path = tmp_path / "index.html"
    path.write_text(INDEX)
    with caplog.at_level(logging.WARNING, logger="atlas.core.spa_index"):
        render_spa_index(path, False)
    assert not [r for r in caplog.records if r.name == "atlas.core.spa_index"]


def test_spa_routes_serve_stamped_index(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    import atlas.main as main

    if not main.static_dir.exists():
        import pytest

        pytest.skip("no frontend build to serve")
    settings = main.app_factory.get_config_manager().app_settings
    monkeypatch.setattr(settings, "feature_retro_themes_enabled", False)
    client = TestClient(main.app)
    for route in ("/", "/admin/logview"):
        response = client.get(route, headers={"X-User-Email": "test@test.com"})
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        if BOOTSTRAP_TAG in response.text:
            assert 'data-retro-runtime="false"' in response.text


def test_theme_bootstrap_script_is_served():
    from fastapi.testclient import TestClient

    import atlas.main as main

    if not (main.static_dir / "theme-bootstrap.js").is_file():
        import pytest

        pytest.skip("no frontend build to serve")
    # Like index.html and /assets, the script sits behind AuthMiddleware in
    # production mode (the auth proxy injects the header on every request).
    response = TestClient(main.app).get("/theme-bootstrap.js", headers={"X-User-Email": "test@test.com"})
    assert response.status_code == 200
    assert "javascript" in response.headers["content-type"]
    assert "data-retro-runtime" in response.text



def test_first_paint_stamps_allowlist_instead_of_cached_browser_policy(tmp_path):
    path = tmp_path / "index.html"
    path.write_text(INDEX)
    html = render_spa_index(path, True, ["light", "dark", "win95", "javascript:bad", "win95"])
    assert 'data-allowed-themes="dark,light,win95"' in html
    assert "javascript:bad" not in html
    assert html.count("data-allowed-themes") == 1


def test_revoked_theme_is_not_stamped_even_if_request_lists_unknown_ids(tmp_path):
    path = tmp_path / "index.html"
    path.write_text(INDEX)
    html = render_spa_index(path, False, ["win95", "unknown"])
    assert 'data-retro-runtime="false"' in html
    assert 'data-allowed-themes="dark,light,win95"' in html



def test_compose_passes_runtime_theme_settings_through_with_safe_defaults():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    compose = (root / "docker-compose.yml").read_text()
    env = (root / ".env.example").read_text()
    assert "- ATLAS_ALLOWED_THEMES=${ATLAS_ALLOWED_THEMES:-light,dark}" in compose
    assert "- FEATURE_RETRO_THEMES_ENABLED=${FEATURE_RETRO_THEMES_ENABLED:-false}" in compose
    assert "\nATLAS_ALLOWED_THEMES=light,dark\n" in env
    assert "\nFEATURE_RETRO_THEMES_ENABLED=false\n" in env
