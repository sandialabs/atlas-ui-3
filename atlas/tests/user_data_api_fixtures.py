"""Shared fixtures for the workspace / user-settings API tests (issue #1306).

Builds a small FastAPI app around the real routers and real repositories on a
temporary DuckDB file, wired the way a deployment with workspaces enabled and
chat history disabled is: ``app_factory`` is patched with the repositories and
settings the routes read (routes read ``app_factory``'s settings, not the
global config manager's).
"""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from atlas.core.log_sanitizer import get_current_user
from atlas.infrastructure.app_factory import app_factory
from atlas.modules.chat_history import (
    UserSettingsRepository,
    WorkspaceRepository,
    get_session_factory,
    init_database,
)
from atlas.modules.chat_history.database import reset_engine
from atlas.routes import conversation_routes, user_settings_routes, workspace_routes


def make_settings(**overrides):
    settings = app_factory.config_manager.app_settings.model_copy(deep=True)
    values = {
        "feature_workspaces_enabled": True,
        "feature_chat_history_enabled": False,
        "feature_user_settings_sync_enabled": True,
    }
    values.update(overrides)
    for key, value in values.items():
        setattr(settings, key, value)
    return settings


def _current_user(request: Request) -> str:
    return request.headers.get("x-test-user", "alice@test.com")


def build_client(monkeypatch, db_path, **setting_overrides):
    """A TestClient over the routers with real repositories on ``db_path``."""
    reset_engine()
    init_database(f"duckdb:///{db_path}")
    factory = get_session_factory()
    workspaces, user_settings = WorkspaceRepository(factory), UserSettingsRepository(factory)
    config = SimpleNamespace(app_settings=make_settings(**setting_overrides))
    monkeypatch.setattr(app_factory, "get_config_manager", lambda: config)
    monkeypatch.setattr(app_factory, "workspace_repository", workspaces, raising=False)
    monkeypatch.setattr(app_factory, "user_settings_repository", user_settings, raising=False)
    monkeypatch.setattr(app_factory, "conversation_repository", None, raising=False)
    monkeypatch.setattr(
        app_factory, "startup_outcomes", {"chat_history": "disabled", "user_data": "ok"}
    )
    app = FastAPI()
    for module in (workspace_routes, user_settings_routes, conversation_routes):
        app.include_router(module.router)
    app.dependency_overrides[get_current_user] = _current_user
    client = TestClient(app)
    client.workspaces, client.user_settings = workspaces, user_settings
    return client


@pytest.fixture
def api(monkeypatch, tmp_path):
    client = build_client(monkeypatch, tmp_path / "user_data.db")
    yield client
    reset_engine()


def as_user(email):
    return {"x-test-user": email}
