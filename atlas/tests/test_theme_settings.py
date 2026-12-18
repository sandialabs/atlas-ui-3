"""Roaming theme settings use the existing versioned, per-user JSON document."""

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from user_data_api_fixtures import api, as_user  # noqa: F401

from atlas.modules.chat_history.user_settings_repository import normalize_settings


@pytest.mark.parametrize("bad", [None, {}, [], True, 7, "", "x" * 1000, " light", "url(https://example.test)"])
def test_invalid_theme_values_normalize_away(bad):
    assert normalize_settings(dict.fromkeys(
        ("theme", "theme_accent", "theme_density", "theme_width", "theme_font"), bad
    )) == {}


def test_allowed_values_match_first_paint_catalog():
    source = (Path(__file__).parents[2] / "frontend/public/theme-bootstrap.js").read_text()
    for theme in json.loads(re.search(r"var modes = (\{[^\n]+\});", source)[1]):
        assert normalize_settings({"theme": theme}) == {"theme": theme}
    defaults = {"accent": "theme", "density": "comfortable", "width": "full", "font": "theme"}
    for key, choices in json.loads(re.search(r"var choices = (\{[^\n]+\});", source)[1]).items():
        for choice in [*choices, defaults[key]]:
            settings = {f"theme_{key}": choice}
            assert normalize_settings(settings) == settings


def test_theme_settings_round_trip_between_clients(api):  # noqa: F811
    initial = {
        "theme": "win95", "theme_accent": "rose", "theme_density": "compact",
        "theme_width": "narrow", "theme_font": "mono",
    }
    path = "/api/user-settings"
    first = api.patch(path, json={"changes": initial, "expected_version": 0})
    assert first.status_code == 200
    with TestClient(api.app) as other:
        assert other.get(path).json() == first.json()
        assert other.get(path, headers=as_user("bob@test.com")).json()["settings"] == {}
        # Explicit reset applies; invalid values are ignored, not stored or cleared.
        changes = {"theme_accent": "theme", "theme_density": {"invalid": True},
                   "theme_font": "unknown", "theme": "x" * 1000}
        second = other.patch(path, json={"changes": changes, "expected_version": 1})
        assert second.status_code == 200
        assert second.json()["settings"] == {**initial, "theme_accent": "theme"}
    assert api.get(path).json() == second.json()
    stale = api.patch(path, json={"changes": {"theme": "light"}, "expected_version": 1})
    assert stale.status_code == 409
    assert stale.json()["detail"]["current"] == second.json()
