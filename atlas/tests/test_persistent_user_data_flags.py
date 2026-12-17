"""Settings flags and startup wiring for persistent user data (issue #1306).

Workspaces and user-settings sync persist in the configured database
independently of chat history. These tests pin the flag matrix and that the
app factory builds only the repositories a deployment opted into.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from atlas.infrastructure.app_factory import AppFactory, app_factory
from atlas.modules.chat_history.database import reset_engine
from atlas.modules.config.settings import AppSettings


@pytest.fixture(autouse=True)
def _clean_engine():
    reset_engine()
    yield
    reset_engine()


def _settings(monkeypatch, **flags):
    for key in ("FEATURE_WORKSPACES_ENABLED", "FEATURE_CHAT_HISTORY_ENABLED",
                "FEATURE_USER_SETTINGS_SYNC_ENABLED"):
        monkeypatch.delenv(key, raising=False)
    for key, value in flags.items():
        monkeypatch.setenv(key, value)
    # _env_file=None so a developer's local .env cannot flip the result.
    return AppSettings(_env_file=None)


@pytest.mark.parametrize(
    "workspaces,history,sync,sync_effective,persistent",
    [
        ("false", "false", "true", False, False),  # nothing opted in: no database
        ("true", "false", "true", True, True),
        ("false", "true", "true", True, True),
        ("true", "true", "true", True, True),
        ("true", "false", "false", False, True),  # sync off, workspaces still persist
        ("false", "true", "false", False, True),
        ("false", "false", "false", False, False),
    ],
)
def test_flag_matrix(monkeypatch, workspaces, history, sync, sync_effective, persistent):
    s = _settings(
        monkeypatch,
        FEATURE_WORKSPACES_ENABLED=workspaces,
        FEATURE_CHAT_HISTORY_ENABLED=history,
        FEATURE_USER_SETTINGS_SYNC_ENABLED=sync,
    )
    assert s.workspaces_effective is (workspaces == "true")
    assert s.user_settings_sync_effective is sync_effective
    assert s.persistent_user_data_enabled is persistent


def test_sync_is_opt_in_and_never_creates_a_database(monkeypatch):
    s = _settings(monkeypatch)
    assert s.feature_user_settings_sync_enabled is False
    assert s.persistent_user_data_enabled is False
    # Workspaces or chat history alone do not turn roaming settings on.
    for flag in ("FEATURE_WORKSPACES_ENABLED", "FEATURE_CHAT_HISTORY_ENABLED"):
        s = _settings(monkeypatch, **{flag: "true"})
        assert s.user_settings_sync_effective is False
        assert s.persistent_user_data_enabled is True


def test_prompt_features_still_need_chat_history(monkeypatch):
    s = _settings(monkeypatch, FEATURE_WORKSPACES_ENABLED="true",
                  FEATURE_CHAT_HISTORY_ENABLED="false",
                  FEATURE_CUSTOM_PROMPTS_ENABLED="true",
                  FEATURE_PROMPT_LIBRARY_ENABLED="true")
    assert s.custom_prompts_effective is False
    assert s.prompt_library_effective is False


def _bare_factory(**overrides):
    settings = app_factory.config_manager.app_settings.model_copy(deep=True)
    for key, value in overrides.items():
        setattr(settings, key, value)
    factory = AppFactory.__new__(AppFactory)
    factory.config_manager = SimpleNamespace(app_settings=settings)
    factory.startup_outcomes = {}
    factory.startup_errors = {}
    factory.conversation_repository = None
    factory.user_prompt_repository = None
    factory.workspace_repository = None
    factory.user_settings_repository = None
    factory.prompt_library_service = None
    return factory


def test_workspaces_without_chat_history_builds_only_user_data_repositories(tmp_path):
    factory = _bare_factory(
        feature_workspaces_enabled=True,
        feature_chat_history_enabled=False,
        chat_history_db_url=f"duckdb:///{tmp_path / 'ws_only.db'}",
    )
    factory._init_persistent_storage()
    assert factory.workspace_repository is not None
    assert factory.user_settings_repository is not None
    # Conversations must never be persisted merely because workspaces are on.
    assert factory.conversation_repository is None
    assert factory.user_prompt_repository is None
    assert factory.prompt_library_service is None
    assert factory.startup_outcomes == {"chat_history": "disabled", "user_data": "ok"}
    assert factory.startup_errors == {}


def test_both_off_does_not_initialize_the_database(tmp_path):
    db = tmp_path / "never.db"
    factory = _bare_factory(
        feature_workspaces_enabled=False,
        feature_chat_history_enabled=False,
        chat_history_db_url=f"duckdb:///{db}",
    )
    with patch("atlas.modules.chat_history.init_database") as init:
        factory._init_persistent_storage()
    init.assert_not_called()
    assert not db.exists()
    assert factory.workspace_repository is None
    assert factory.user_settings_repository is None
    assert factory.startup_outcomes == {"chat_history": "disabled", "user_data": "disabled"}


def test_chat_history_on_builds_everything(tmp_path):
    factory = _bare_factory(
        feature_workspaces_enabled=False,
        feature_chat_history_enabled=True,
        chat_history_db_url=f"duckdb:///{tmp_path / 'hist.db'}",
    )
    factory._init_persistent_storage()
    assert factory.conversation_repository is not None
    assert factory.user_prompt_repository is not None
    assert factory.workspace_repository is not None
    assert factory.user_settings_repository is not None
    assert factory.startup_outcomes["chat_history"] == "ok"


def test_init_failure_marks_enabled_stores_failed_and_clears_repositories(tmp_path):
    factory = _bare_factory(
        feature_workspaces_enabled=True,
        feature_chat_history_enabled=False,
        chat_history_db_url=f"duckdb:///{tmp_path / 'x.db'}",
    )
    with patch("atlas.modules.chat_history.init_database", side_effect=RuntimeError("boom")):
        factory._init_persistent_storage()
    assert factory.startup_outcomes == {"chat_history": "disabled", "user_data": "failed"}
    assert factory.workspace_repository is None
    assert factory.user_settings_repository is None
    assert factory.startup_errors == {"user_data": "boom"}
    assert factory.user_data_unavailable_reason() == "Workspace and settings storage failed to initialize"


def test_user_data_unavailable_reason_when_not_enabled():
    factory = _bare_factory()
    factory.startup_outcomes = {"user_data": "disabled"}
    assert factory.user_data_unavailable_reason() == "Workspace and settings storage is not enabled"
    factory.startup_outcomes = {}
    assert factory.user_data_unavailable_reason() == "Workspace and settings storage is not enabled"


class TestHealthReportsUserData:
    def _health(self, outcomes):
        from main import app
        from starlette.testclient import TestClient

        with patch.object(app_factory, "startup_outcomes", outcomes), \
                patch.object(app_factory, "redis", None):
            return TestClient(app).get("/api/health").json()

    def test_user_data_ok_is_reported(self):
        body = self._health({"chat_history": "disabled", "user_data": "ok"})
        assert body["checks"]["user_data"] == "ok"
        assert body["checks"]["chat_history"] == "disabled"

    def test_user_data_defaults_to_disabled(self):
        assert self._health({})["checks"]["user_data"] == "disabled"

    def test_user_data_failure_degrades_status_but_stays_200(self):
        from main import app
        from starlette.testclient import TestClient

        with patch.object(app_factory, "startup_outcomes", {"user_data": "failed"}), \
                patch.object(app_factory, "redis", None):
            resp = TestClient(app).get("/api/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "degraded"
        assert resp.json()["checks"]["user_data"] == "failed"


@pytest.mark.asyncio
async def test_db_probe_is_not_disabled_when_only_workspaces_exist(tmp_path):
    from atlas.infrastructure.dependency_probes import probe_chat_history_db

    factory = _bare_factory(
        feature_workspaces_enabled=True,
        feature_chat_history_enabled=False,
        chat_history_db_url=f"duckdb:///{tmp_path / 'probe.db'}",
    )
    factory._init_persistent_storage()
    result = await probe_chat_history_db(factory, use_cache=False)
    assert result["status"] == "ok"


@pytest.mark.asyncio
async def test_db_probe_disabled_without_any_repository():
    from atlas.infrastructure.dependency_probes import probe_chat_history_db

    result = await probe_chat_history_db(_bare_factory(), use_cache=False)
    assert result["status"] == "disabled"
