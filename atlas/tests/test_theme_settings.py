"""Roaming theme settings use the existing versioned, per-user JSON document."""

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from user_data_api_fixtures import api, as_user  # noqa: F401

from atlas.core.theme_policy import KNOWN_THEME_IDS
from atlas.modules.chat_history.user_settings_repository import _ENUM_KEYS, normalize_settings


@pytest.mark.parametrize("bad", [None, {}, [], True, 7, "", "x" * 1000, " light", "url(https://example.test)"])
def test_invalid_theme_values_normalize_away(bad):
    assert normalize_settings(dict.fromkeys(
        ("theme", "theme_accent", "theme_density", "theme_width", "theme_font"), bad
    )) == {}


def _bootstrap_literal(name):
    source = (Path(__file__).parents[2] / "frontend/public/theme-bootstrap.js").read_text()
    match = re.search(rf"var {name} = (\{{[^\n]+\}});", source)
    assert match, f"theme-bootstrap.js no longer declares `var {name}` on one line"
    return json.loads(match[1])


def test_allowed_values_match_first_paint_catalog():
    """The server accepts exactly what the first-paint bootstrap can show."""
    themes = set(_bootstrap_literal("modes"))
    assert themes, "the bootstrap theme catalog is empty"
    for theme in themes:
        assert normalize_settings({"theme": theme}) == {"theme": theme}
    # Both directions: a theme the server would store must exist in the build.
    assert set(KNOWN_THEME_IDS) == themes
    assert set(_ENUM_KEYS["theme"]) == themes

    defaults = {"accent": "theme", "density": "comfortable", "width": "full", "font": "theme"}
    choices = _bootstrap_literal("choices")
    assert set(choices) == set(defaults)
    for key, values in choices.items():
        for choice in [*values, defaults[key]]:
            settings = {f"theme_{key}": choice}
            assert normalize_settings(settings) == settings
        assert set(_ENUM_KEYS[f"theme_{key}"]) == {*values, defaults[key]}


@pytest.mark.parametrize("key,value", [
    ("theme", "no-such-theme"), ("theme", "Dark"), ("theme_accent", "red"),
    ("theme_density", "cozy"), ("theme_width", "wide"), ("theme_font", "comic-sans"),
])
def test_unknown_theme_values_are_not_stored(key, value):
    assert normalize_settings({key: value}) == {}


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
