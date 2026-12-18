# ruff: noqa: F811  (pytest fixtures imported by name are used as test arguments)
"""Per-user settings sync: repository, optimistic concurrency and routes (issue #1306)."""

import threading

import pytest
from sqlalchemy import Update
from sqlalchemy.exc import OperationalError
from user_data_api_fixtures import api, as_user, build_client  # noqa: F401

from atlas.modules.chat_history import (
    SettingsVersionConflict,
    UserSettingsRepository,
    get_session_factory,
    init_database,
)
from atlas.modules.chat_history.database import reset_engine
from atlas.modules.chat_history.user_settings_repository import normalize_settings

# --- normalization --------------------------------------------------------


def test_normalize_drops_unknown_keys_and_invalid_values():
    result = normalize_settings(
        {
            "selected_tools": ["a", "a", " b ", 7, "", None],
            "selected_prompts": "not-a-list",
            "rag_enabled": 1,
            "agent_mode_enabled": 0,
            "selected_model": "x" * 301,
            "active_prompt_key": 42,
            "active_workspace_id": " ws-1 ",
            "sneaky": {"nested": True},
        }
    )
    # A non-list selection and non-boolean flags are dropped, not coerced.
    assert result == {
        "selected_tools": ["a", "b"],
        "active_workspace_id": "ws-1",
    }


def test_list_of_only_invalid_entries_never_clears_a_selection():
    for bad in ([7, None, ""], ["x" * 301], "not-a-list", {"a": 1}, None):
        assert normalize_settings({"selected_tools": bad}) == {}
    # An empty list is a deliberate "nothing selected" and is kept.
    assert normalize_settings({"selected_tools": []}) == {"selected_tools": []}
    # Valid entries survive alongside invalid ones.
    assert normalize_settings({"selected_tools": ["a", 7]}) == {"selected_tools": ["a"]}


def test_bool_keys_require_a_real_boolean():
    # bool("false") is True: a malformed stored "off" must not fail open.
    for bad in ("false", "true", "0", 1, 0, [], None):
        assert normalize_settings({"auto_approve_tools": bad, "rag_enabled": bad}) == {}
    assert normalize_settings({"auto_approve_tools": False}) == {"auto_approve_tools": False}


def test_malformed_stored_values_are_ignored_on_read(repo):
    """A stored row with bad list/bool values reads back without them."""
    import json

    from atlas.modules.chat_history.models import UserSettingsRecord

    repo.update_settings("a@x.com", {"selected_tools": ["t"], "auto_approve_tools": False}, 0)
    with repo._get_session() as session:
        record = session.get(UserSettingsRecord, "a@x.com")
        record.settings_json = json.dumps({"selected_tools": [5, ""], "auto_approve_tools": "false"})
        session.commit()
    assert repo.get_settings("a@x.com")["settings"] == {}


def test_normalize_caps_workspace_id_and_ignores_absent_keys():
    assert normalize_settings({"active_workspace_id": "w" * 65}) == {}
    assert normalize_settings({}) == {}
    assert normalize_settings("junk") == {}


# --- repository -----------------------------------------------------------


@pytest.fixture
def repo(tmp_path):
    reset_engine()
    init_database(f"duckdb:///{tmp_path / 'settings.db'}")
    yield UserSettingsRepository(get_session_factory())
    reset_engine()


def test_no_row_is_version_zero(repo):
    assert repo.get_settings("a@x.com") == {"settings": {}, "version": 0, "updated_at": None}


def test_first_write_inserts_then_merges_only_sent_keys(repo):
    first = repo.update_settings("a@x.com", {"rag_enabled": True, "selected_model": "m1"}, 0)
    assert first["version"] == 1
    second = repo.update_settings("a@x.com", {"selected_model": "m2"}, 1)
    assert second["version"] == 2
    assert second["settings"] == {"rag_enabled": True, "selected_model": "m2"}
    assert repo.get_settings("a@x.com")["settings"] == second["settings"]


def test_a_key_never_saved_stays_absent(repo):
    repo.update_settings("a@x.com", {"selected_tools": ["t"]}, 0)
    assert "agent_mode_enabled" not in repo.get_settings("a@x.com")["settings"]


def test_stale_version_conflicts_with_current_state(repo):
    repo.update_settings("a@x.com", {"rag_enabled": True}, 0)
    repo.update_settings("a@x.com", {"rag_enabled": False}, 1)
    with pytest.raises(SettingsVersionConflict) as exc:
        repo.update_settings("a@x.com", {"selected_model": "late"}, 1)
    assert exc.value.current_state["version"] == 2
    assert exc.value.current_state["settings"] == {"rag_enabled": False}
    assert repo.get_settings("a@x.com")["version"] == 2


def test_nonzero_version_without_row_conflicts(repo):
    with pytest.raises(SettingsVersionConflict) as exc:
        repo.update_settings("a@x.com", {"rag_enabled": True}, 3)
    assert exc.value.current_state["version"] == 0


def test_second_first_insert_conflicts(repo):
    repo.update_settings("a@x.com", {"rag_enabled": True}, 0)
    with pytest.raises(SettingsVersionConflict) as exc:
        repo.update_settings("a@x.com", {"rag_enabled": False}, 0)
    assert exc.value.current_state["settings"] == {"rag_enabled": True}


def test_concurrent_first_inserts_one_wins_one_conflicts(repo):
    barrier = threading.Barrier(2)
    outcomes = []

    def writer(model):
        barrier.wait()
        try:
            repo.update_settings("a@x.com", {"selected_model": model}, 0)
            outcomes.append("won")
        except SettingsVersionConflict:
            outcomes.append("conflict")

    threads = [threading.Thread(target=writer, args=(m,)) for m in ("m1", "m2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == ["conflict", "won"]
    assert repo.get_settings("a@x.com")["version"] == 1


def test_settings_are_per_user_and_email_case_insensitive(repo):
    repo.update_settings("Alice@X.com", {"rag_enabled": True}, 0)
    assert repo.get_settings("alice@x.com")["version"] == 1
    assert repo.get_settings("bob@x.com") == {"settings": {}, "version": 0, "updated_at": None}


def test_delete_settings(repo):
    repo.update_settings("a@x.com", {"rag_enabled": True}, 0)
    assert repo.delete_settings("a@x.com") is True
    assert repo.delete_settings("a@x.com") is False
    assert repo.get_settings("a@x.com")["version"] == 0


def test_settings_survive_engine_restart(tmp_path):
    db = f"duckdb:///{tmp_path / 'restart.db'}"
    reset_engine()
    init_database(db)
    UserSettingsRepository(get_session_factory()).update_settings(
        "a@x.com", {"selected_tools": ["t1"], "active_workspace_id": "w1"}, 0
    )
    reset_engine()
    init_database(db)
    state = UserSettingsRepository(get_session_factory()).get_settings("a@x.com")
    reset_engine()
    assert state["version"] == 1
    assert state["settings"] == {"selected_tools": ["t1"], "active_workspace_id": "w1"}


# --- routes ---------------------------------------------------------------


def test_get_before_any_save(api):
    resp = api.get("/api/user-settings")
    assert resp.status_code == 200
    assert resp.json() == {"settings": {}, "version": 0, "updated_at": None}


def test_patch_roundtrip_and_partial_merge(api):
    first = api.patch(
        "/api/user-settings",
        json={"changes": {"selected_tools": ["a", "a"], "rag_enabled": True}, "expected_version": 0},
    )
    assert first.status_code == 200
    assert first.json()["version"] == 1
    assert first.json()["settings"] == {"selected_tools": ["a"], "rag_enabled": True}

    second = api.patch(
        "/api/user-settings",
        json={"changes": {"selected_model": "m"}, "expected_version": 1},
    )
    assert second.json()["settings"] == {
        "selected_tools": ["a"],
        "rag_enabled": True,
        "selected_model": "m",
    }
    assert api.get("/api/user-settings").json()["version"] == 2


def test_explicit_null_clears_a_value(api):
    api.patch("/api/user-settings", json={"changes": {"selected_model": "m"}, "expected_version": 0})
    cleared = api.patch(
        "/api/user-settings", json={"changes": {"selected_model": None}, "expected_version": 1}
    )
    assert cleared.json()["settings"] == {"selected_model": None}


@pytest.mark.parametrize("key", ["selected_model", "active_workspace_id"])
@pytest.mark.parametrize("bad", ["   ", "x" * 301])
def test_invalid_string_never_clears_stored_value(api, key, bad):
    saved = api.patch("/api/user-settings", json={"changes": {key: "keep"}, "expected_version": 0})
    assert saved.json()["version"] == 1
    resp = api.patch("/api/user-settings", json={"changes": {key: bad}, "expected_version": 1})
    if len(bad) > 64:
        # Over the length bound: refused outright at the API.
        assert resp.status_code == 422
    else:
        assert resp.status_code == 200
        # Nothing valid changed: stored value kept and the version not bumped.
        assert resp.json()["settings"] == {key: "keep"}
        assert resp.json()["version"] == 1
    assert api.get("/api/user-settings").json() | {"updated_at": None} == {
        "settings": {key: "keep"}, "version": 1, "updated_at": None,
    }


@pytest.mark.parametrize("key", ["selected_model", "active_workspace_id"])
def test_invalid_string_alongside_valid_change_only_applies_valid(api, key):
    api.patch("/api/user-settings", json={"changes": {key: "keep"}, "expected_version": 0})
    resp = api.patch(
        "/api/user-settings",
        json={"changes": {key: "  ", "rag_enabled": True}, "expected_version": 1},
    )
    assert resp.json()["settings"] == {key: "keep", "rag_enabled": True}
    assert resp.json()["version"] == 2


def test_stale_version_is_409_with_current_state(api):
    api.patch("/api/user-settings", json={"changes": {"rag_enabled": True}, "expected_version": 0})
    resp = api.patch(
        "/api/user-settings", json={"changes": {"rag_enabled": False}, "expected_version": 0}
    )
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["message"] == "Settings were changed elsewhere; reload them before saving."
    assert detail["current"]["version"] == 1
    assert detail["current"]["settings"] == {"rag_enabled": True}


@pytest.mark.parametrize(
    "body",
    [
        {"changes": {"surprise": 1}, "expected_version": 0},
        {"changes": {"rag_enabled": True}, "expected_version": -1},
        {"changes": {"rag_enabled": True}},
        {"expected_version": 0},
        {"changes": {"selected_tools": "nope"}, "expected_version": 0},
        {"changes": {"rag_enabled": True}, "expected_version": 0, "extra": 1},
        # Over the per-value bounds.
        {"changes": {"selected_model": "m" * 301}, "expected_version": 0},
        {"changes": {"active_workspace_id": "w" * 65}, "expected_version": 0},
        {"changes": {"selected_tools": ["t" * 301]}, "expected_version": 0},
        {"changes": {"selected_tools": [f"t{i}" for i in range(501)]}, "expected_version": 0},
        # Not JSON at all.
        "not json",
    ],
)
def test_invalid_bodies_are_422(api, body):
    if isinstance(body, str):
        resp = api.patch("/api/user-settings", content=body, headers={"Content-Type": "application/json"})
    else:
        resp = api.patch("/api/user-settings", json=body)
    assert resp.status_code == 422
    assert api.get("/api/user-settings").json()["version"] == 0


def test_selections_at_the_bounds_are_stored(api):
    tools = [f"srv_{i}_" + "x" * 100 for i in range(500)]
    resp = api.patch(
        "/api/user-settings",
        json={"changes": {"selected_tools": tools, "selected_model": "m" * 300}, "expected_version": 0},
    )
    assert resp.status_code == 200
    assert len(resp.json()["settings"]["selected_tools"]) == 500
    assert resp.json()["settings"]["selected_model"] == "m" * 300


def test_oversized_bodies_are_refused_before_parsing(api):
    from atlas.routes.user_settings_routes import MAX_REQUEST_BODY_BYTES

    padding = " " * (MAX_REQUEST_BODY_BYTES + 1)
    body = '{"changes": {"rag_enabled": true}, "expected_version": 0}' + padding
    resp = api.patch("/api/user-settings", content=body, headers={"Content-Type": "application/json"})
    assert resp.status_code == 413

    # Sent without a declared length (chunked), it is refused once past the cap.
    def chunks():
        yield b'{"changes": {"rag_enabled": true}, "expected_version": 0}'
        for _ in range(MAX_REQUEST_BODY_BYTES // 1024 + 2):
            yield b" " * 1024

    resp = api.patch("/api/user-settings", content=chunks(), headers={"Content-Type": "application/json"})
    assert resp.status_code == 413
    assert api.get("/api/user-settings").json()["version"] == 0


def test_settings_are_isolated_between_users(api):
    api.patch("/api/user-settings", json={"changes": {"rag_enabled": True}, "expected_version": 0})
    bob = api.get("/api/user-settings", headers=as_user("bob@test.com")).json()
    assert bob == {"settings": {}, "version": 0, "updated_at": None}
    # Bob's first write is version 0 -> 1 independently of Alice's version.
    resp = api.patch(
        "/api/user-settings",
        json={"changes": {"rag_enabled": False}, "expected_version": 0},
        headers=as_user("bob@test.com"),
    )
    assert resp.status_code == 200
    assert api.get("/api/user-settings").json()["settings"] == {"rag_enabled": True}


def test_sync_disabled_is_404(monkeypatch, tmp_path):
    client = build_client(
        monkeypatch, tmp_path / "off.db", feature_user_settings_sync_enabled=False
    )
    try:
        assert client.get("/api/user-settings").status_code == 404
        resp = client.patch(
            "/api/user-settings", json={"changes": {}, "expected_version": 0}
        )
        assert resp.status_code == 404
    finally:
        reset_engine()


def test_no_persistent_feature_means_404(monkeypatch, tmp_path):
    client = build_client(
        monkeypatch,
        tmp_path / "none.db",
        feature_workspaces_enabled=False,
        feature_chat_history_enabled=False,
    )
    try:
        assert client.get("/api/user-settings").status_code == 404
    finally:
        reset_engine()


def test_missing_repository_is_503_with_reason(api, monkeypatch):
    from atlas.infrastructure.app_factory import app_factory

    monkeypatch.setattr(app_factory, "user_settings_repository", None)
    monkeypatch.setattr(app_factory, "startup_outcomes", {"user_data": "failed"})
    resp = api.get("/api/user-settings")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "Workspace and settings storage failed to initialize"


@pytest.mark.parametrize("method,body", [("get", None), ("patch", {"changes": {}, "expected_version": 0})])
def test_database_error_is_503_not_200(api, monkeypatch, method, body):
    def boom(*_args, **_kwargs):
        raise OperationalError("SELECT 1", {}, Exception("password=hunter2"))

    monkeypatch.setattr(api.user_settings, "get_settings", boom)
    monkeypatch.setattr(api.user_settings, "update_settings", boom)
    resp = api.request(method.upper(), "/api/user-settings", json=body)
    assert resp.status_code == 503
    expected = "not saved" if method == "patch" else "could not be loaded"
    assert expected in resp.json()["detail"]
    assert "hunter2" not in resp.text


def test_config_payload_advertises_user_settings_sync(monkeypatch):
    """The shell reads ``features.user_settings_sync`` to decide whether to sync."""
    import importlib

    from main import app
    from starlette.testclient import TestClient

    from atlas.modules.config.config_manager import config_manager

    factory_module = importlib.import_module("atlas.infrastructure.app_factory")
    settings = factory_module.app_factory.get_config_manager().app_settings
    client = TestClient(app)
    headers = {"X-User-Email": config_manager.app_settings.test_user}
    for workspaces, expected in ((True, True), (False, False)):
        monkeypatch.setattr(settings, "feature_workspaces_enabled", workspaces)
        monkeypatch.setattr(settings, "feature_chat_history_enabled", False)
        monkeypatch.setattr(settings, "feature_user_settings_sync_enabled", True)
        features = client.get("/api/config/shell", headers=headers).json()["features"]
        assert features["user_settings_sync"] is expected
        assert features["workspaces"] is workspaces


def test_no_op_change_keeps_the_version(api):
    first = api.patch("/api/user-settings", json={"changes": {"rag_enabled": True}, "expected_version": 0})
    assert first.json()["version"] == 1
    same = api.patch("/api/user-settings", json={"changes": {"rag_enabled": True}, "expected_version": 1})
    assert same.status_code == 200
    assert same.json()["version"] == 1


# --- explicit null on list/bool keys ----------------------------------------


def test_normalize_drops_explicit_null_for_list_and_bool_keys():
    assert normalize_settings(
        {"selected_tools": None, "selected_prompts": None, "selected_data_sources": None,
         "rag_enabled": None, "agent_mode_enabled": None}
    ) == {}
    assert normalize_settings({"selected_model": None}) == {"selected_model": None}


def test_null_list_and_bool_do_not_change_or_bump(api):
    api.patch(
        "/api/user-settings",
        json={"changes": {"selected_tools": ["a"], "rag_enabled": True}, "expected_version": 0},
    )
    resp = api.patch(
        "/api/user-settings",
        json={"changes": {"selected_tools": None, "rag_enabled": None}, "expected_version": 1},
    )
    assert resp.status_code == 200
    assert resp.json()["version"] == 1
    assert resp.json()["settings"] == {"selected_tools": ["a"], "rag_enabled": True}


# --- empty first write -------------------------------------------------------


def test_first_write_that_normalizes_away_creates_no_row(api):
    resp = api.patch(
        "/api/user-settings", json={"changes": {"selected_model": "   "}, "expected_version": 0}
    )
    assert resp.status_code == 200
    assert resp.json() == {"settings": {}, "version": 0, "updated_at": None}
    assert api.user_settings.get_settings("alice@test.com")["version"] == 0
    # A real first write from another device still gets version 1.
    real = api.patch(
        "/api/user-settings", json={"changes": {"rag_enabled": True}, "expected_version": 0}
    )
    assert real.status_code == 200
    assert real.json()["version"] == 1


def test_empty_first_write_against_existing_row_conflicts(repo):
    repo.update_settings("a@x.com", {"rag_enabled": True}, 0)
    with pytest.raises(SettingsVersionConflict) as exc:
        repo.update_settings("a@x.com", {"selected_model": "  "}, 0)
    assert exc.value.current_state["version"] == 1
    assert repo.get_settings("a@x.com")["version"] == 1


# --- versioned-path concurrency (DuckDB) -------------------------------------


def test_two_clients_second_gets_409_with_current_version_2(api):
    api.patch("/api/user-settings", json={"changes": {"rag_enabled": True}, "expected_version": 0})
    first = api.patch(
        "/api/user-settings", json={"changes": {"selected_model": "m1"}, "expected_version": 1}
    )
    assert first.status_code == 200
    assert first.json()["version"] == 2
    second = api.patch(
        "/api/user-settings", json={"changes": {"selected_model": "m2"}, "expected_version": 1}
    )
    assert second.status_code == 409
    assert second.json()["detail"]["current"]["version"] == 2
    assert second.json()["detail"]["current"]["settings"]["selected_model"] == "m1"


def test_update_that_matches_no_row_is_a_conflict_not_a_silent_success(repo, monkeypatch):
    """The pre-read sees version 1, but another writer bumps it before the UPDATE."""
    repo.update_settings("a@x.com", {"rag_enabled": True}, 0)
    from sqlalchemy.orm import Session

    real_get = Session.get
    state = {"bumped": False}

    def get_then_bump(self, *args, **kwargs):
        record = real_get(self, *args, **kwargs)
        if not state["bumped"]:
            state["bumped"] = True
            # A separate session/connection wins the race after our read.
            other = UserSettingsRepository(repo._session_factory)
            other.update_settings("a@x.com", {"selected_model": "winner"}, 1)
        return record

    monkeypatch.setattr(Session, "get", get_then_bump)
    with pytest.raises(SettingsVersionConflict) as exc:
        repo.update_settings("a@x.com", {"selected_model": "loser"}, 1)
    monkeypatch.undo()
    assert state["bumped"]
    assert exc.value.current_state["version"] == 2
    assert repo.get_settings("a@x.com")["settings"]["selected_model"] == "winner"


def _transient_error():
    class TransactionException(Exception):
        pass

    return OperationalError("UPDATE", {}, TransactionException("Conflict on update!"))


def test_transient_conflict_at_execute_maps_to_version_conflict(repo, monkeypatch):
    repo.update_settings("a@x.com", {"rag_enabled": True}, 0)
    from sqlalchemy.orm import Session

    real_execute = Session.execute
    calls = {"n": 0}

    def flaky(self, statement, *args, **kwargs):
        if isinstance(statement, Update) and calls["n"] == 0:
            calls["n"] += 1
            raise _transient_error()
        return real_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(Session, "execute", flaky)
    with pytest.raises(SettingsVersionConflict) as exc:
        repo.update_settings("a@x.com", {"selected_model": "m"}, 1)
    assert exc.value.current_state["version"] == 1


def test_transient_conflict_at_commit_maps_to_version_conflict(repo, monkeypatch):
    repo.update_settings("a@x.com", {"rag_enabled": True}, 0)
    from sqlalchemy.orm import Session

    real_commit = Session.commit
    calls = {"n": 0}

    def flaky(self):
        if calls["n"] == 0:
            calls["n"] += 1
            raise _transient_error()
        return real_commit(self)

    monkeypatch.setattr(Session, "commit", flaky)
    with pytest.raises(SettingsVersionConflict) as exc:
        repo.update_settings("a@x.com", {"selected_model": "m"}, 1)
    assert exc.value.current_state["version"] == 1


def test_non_transient_database_error_still_propagates(repo, monkeypatch):
    repo.update_settings("a@x.com", {"rag_enabled": True}, 0)
    from sqlalchemy.orm import Session

    def boom(self, *args, **kwargs):
        raise OperationalError("UPDATE", {}, Exception("connection lost"))

    monkeypatch.setattr(Session, "execute", boom)
    with pytest.raises(OperationalError):
        repo.update_settings("a@x.com", {"selected_model": "m"}, 1)


def test_failed_commit_of_an_update_is_reported_as_uncertain(repo, monkeypatch):
    """A commit that raised may still have been stored: it is not "not saved"."""
    from sqlalchemy.orm import Session

    from atlas.modules.chat_history.workspace_repository import StorageCommitUncertain

    repo.update_settings("a@x.com", {"rag_enabled": True}, 0)

    def lost(self):
        raise OperationalError("COMMIT", {}, Exception("connection lost"))

    monkeypatch.setattr(Session, "commit", lost)
    with pytest.raises(StorageCommitUncertain):
        repo.update_settings("a@x.com", {"selected_model": "m"}, 1)


def test_failed_commit_of_a_first_insert_is_reported_as_uncertain(repo, monkeypatch):
    """The first write (version 0) gets the same uncertainty handling."""
    from sqlalchemy.orm import Session

    from atlas.modules.chat_history.workspace_repository import StorageCommitUncertain

    def lost(self):
        raise OperationalError("COMMIT", {}, Exception("connection lost"))

    monkeypatch.setattr(Session, "commit", lost)
    with pytest.raises(StorageCommitUncertain):
        repo.update_settings("a@x.com", {"selected_model": "m"}, 0)


def test_failed_first_insert_statement_is_a_definite_failure(repo, monkeypatch):
    """A failing INSERT (before any commit) is not saved, so not reported as uncertain."""
    from sqlalchemy.orm import Session

    from atlas.modules.chat_history.workspace_repository import StorageCommitUncertain

    def broken(self, *args, **kwargs):
        raise OperationalError("INSERT", {}, Exception("disk full"))

    monkeypatch.setattr(Session, "flush", broken)
    with pytest.raises(OperationalError) as caught:
        repo.update_settings("a@x.com", {"selected_model": "m"}, 0)
    assert not isinstance(caught.value, StorageCommitUncertain)
    monkeypatch.undo()
    assert repo.get_settings("a@x.com")["version"] == 0


def test_first_insert_returns_the_inserted_values_without_a_refresh(repo, monkeypatch):
    """No round trip after a successful commit can turn a stored write into an error."""
    from sqlalchemy.orm import Session

    def no_refresh(self, *args, **kwargs):
        raise AssertionError("refresh after commit")

    monkeypatch.setattr(Session, "refresh", no_refresh)
    state = repo.update_settings("a@x.com", {"selected_model": " m "}, 0)
    assert state["settings"] == {"selected_model": "m"}
    assert state["version"] == 1
    assert state["updated_at"].endswith("+00:00")
    assert repo.get_settings("a@x.com")["version"] == 1


def test_uncertain_first_insert_is_a_503_with_the_header(api, monkeypatch):
    from sqlalchemy.orm import Session

    def lost(self):
        raise OperationalError("COMMIT", {}, Exception("connection lost"))

    monkeypatch.setattr(Session, "commit", lost)
    resp = api.patch("/api/user-settings", json={"changes": {"rag_enabled": True}, "expected_version": 0})
    assert resp.status_code == 503
    assert resp.headers.get("X-Atlas-Commit-Uncertain") == "true"
    assert "may have been saved" in resp.json()["detail"]


def test_settings_timestamps_are_utc_on_read_and_write(repo):
    written = repo.update_settings("a@x.com", {"rag_enabled": True}, 0)
    read = repo.get_settings("a@x.com")
    assert written["updated_at"].endswith("+00:00")
    assert read["updated_at"].endswith("+00:00")
    updated = repo.update_settings("a@x.com", {"rag_enabled": False}, 1)
    assert updated["updated_at"].endswith("+00:00")
    assert repo.get_settings("a@x.com")["updated_at"].endswith("+00:00")


def test_uncertain_settings_commit_is_a_distinct_503(api, monkeypatch):
    from atlas.modules.chat_history.workspace_repository import StorageCommitUncertain

    def uncertain(*_args, **_kwargs):
        raise StorageCommitUncertain("unknown")

    monkeypatch.setattr(api.user_settings, "update_settings", uncertain)
    resp = api.patch("/api/user-settings", json={"changes": {"rag_enabled": True}, "expected_version": 0})
    assert resp.status_code == 503
    assert resp.headers.get("X-Atlas-Commit-Uncertain") == "true"
    detail = resp.json()["detail"]
    assert "may have been saved" in detail
    assert "not saved" not in detail


def test_compliance_level_filter_roams_and_clears(api):
    saved = api.patch(
        "/api/user-settings",
        json={"changes": {"compliance_level_filter": " CUI ", "selected_tools": ["a"]}, "expected_version": 0},
    )
    assert saved.status_code == 200
    assert saved.json()["settings"]["compliance_level_filter"] == "CUI"
    # Blank is invalid and ignored; null is "All levels" and clears it.
    kept = api.patch(
        "/api/user-settings", json={"changes": {"compliance_level_filter": "  "}, "expected_version": 1}
    )
    assert kept.json()["version"] == 1
    assert kept.json()["settings"]["compliance_level_filter"] == "CUI"
    cleared = api.patch(
        "/api/user-settings", json={"changes": {"compliance_level_filter": None}, "expected_version": 1}
    )
    assert cleared.json()["version"] == 2
    assert cleared.json()["settings"]["compliance_level_filter"] is None


def test_save_mode_roams_and_rejects_unknown_values():
    assert normalize_settings({"save_mode": "server"}) == {"save_mode": "server"}
    # An unknown, mistyped or null value is ignored, never stored or cleared.
    for bad in ("cloud", "", None, 1, " server"):
        assert normalize_settings({"save_mode": bad}) == {}


def test_save_mode_round_trips_through_the_api(api):
    saved = api.patch("/api/user-settings", json={"changes": {"save_mode": "local"}, "expected_version": 0})
    assert saved.status_code == 200
    assert saved.json()["settings"]["save_mode"] == "local"
    ignored = api.patch("/api/user-settings", json={"changes": {"save_mode": "cloud"}, "expected_version": 1})
    assert ignored.status_code == 200
    assert api.get("/api/user-settings").json()["settings"]["save_mode"] == "local"


def test_auto_approve_tools_roams_as_a_bool():
    assert normalize_settings({"auto_approve_tools": False}) == {"auto_approve_tools": False}
    assert normalize_settings({"auto_approve_tools": True}) == {"auto_approve_tools": True}
    # An explicit null never clears it.
    assert normalize_settings({"auto_approve_tools": None}) == {}


def test_use_memory_roams_as_a_bool():
    assert normalize_settings({"use_memory": False}) == {"use_memory": False}
    assert normalize_settings({"use_memory": True}) == {"use_memory": True}
    for bad in (None, "true", 1):
        assert normalize_settings({"use_memory": bad}) == {}


def test_use_memory_round_trips_through_the_api(api):
    saved = api.patch("/api/user-settings", json={"changes": {"use_memory": True}, "expected_version": 0})
    assert saved.status_code == 200
    assert saved.json()["settings"]["use_memory"] is True
    turned_off = api.patch("/api/user-settings", json={"changes": {"use_memory": False}, "expected_version": 1})
    assert turned_off.status_code == 200
    assert api.get("/api/user-settings").json()["settings"]["use_memory"] is False


def test_blank_identity_is_refused_by_the_repositories(repo):
    from atlas.modules.chat_history import WorkspaceRepository

    for blank in ("", "   ", None):
        with pytest.raises(ValueError):
            repo.get_settings(blank)
        with pytest.raises(ValueError):
            repo.update_settings(blank, {"rag_enabled": True}, 0)
    workspaces = WorkspaceRepository(get_session_factory())
    with pytest.raises(ValueError):
        workspaces.list_workspaces("   ")


@pytest.mark.parametrize("path", ["/api/user-settings", "/api/workspaces"])
def test_whitespace_identity_is_refused_by_the_routes(api, path):
    # A blank identity would normalize to "" and share one row between clients.
    assert api.get(path, headers=as_user("   ")).status_code == 401
    assert api.get(path, headers=as_user("alice@test.com")).status_code == 200


def test_failed_first_insert_statement_is_a_503_without_the_uncertain_header(api, monkeypatch):
    from sqlalchemy.orm import Session

    def broken(self, *args, **kwargs):
        raise OperationalError("INSERT", {}, Exception("disk full"))

    monkeypatch.setattr(Session, "flush", broken)
    resp = api.patch("/api/user-settings", json={"changes": {"rag_enabled": True}, "expected_version": 0})
    assert resp.status_code == 503
    assert resp.headers.get("X-Atlas-Commit-Uncertain") is None


def test_sync_disabled_is_404_before_the_body_is_read(monkeypatch, tmp_path):
    from atlas.routes.user_settings_routes import MAX_REQUEST_BODY_BYTES

    client = build_client(monkeypatch, tmp_path / "off2.db", feature_user_settings_sync_enabled=False)
    try:
        oversized = " " * (MAX_REQUEST_BODY_BYTES + 1)
        assert client.patch("/api/user-settings", content=oversized,
                            headers={"Content-Type": "application/json"}).status_code == 404
        assert client.patch("/api/user-settings", content="not json",
                            headers={"Content-Type": "application/json"}).status_code == 404
    finally:
        reset_engine()


def test_largest_valid_body_fits_under_the_size_limit(api):
    from atlas.routes.user_settings_routes import MAX_REQUEST_BODY_BYTES

    full = [f"{i:04d}" + "x" * 296 for i in range(500)]
    changes = {k: full for k in ("selected_tools", "selected_prompts", "selected_data_sources")}
    changes.update(selected_model="m" * 300, active_prompt_key="p" * 300,
                   compliance_level_filter="c" * 300, active_workspace_id="w" * 64)
    import json as _json
    body = _json.dumps({"changes": changes, "expected_version": 0})
    assert len(body.encode()) < MAX_REQUEST_BODY_BYTES
    resp = api.patch("/api/user-settings", content=body, headers={"Content-Type": "application/json"})
    assert resp.status_code == 200


def test_storage_failure_logs_carry_no_driver_text(api, monkeypatch, caplog):
    import logging

    from sqlalchemy.orm import Session

    def broken(self, *args, **kwargs):
        raise OperationalError("INSERT ... VALUES (secret-value)", {"p": "secret-value"},
                               Exception("password=hunter2 host=db"))

    monkeypatch.setattr(Session, "flush", broken)
    with caplog.at_level(logging.ERROR):
        resp = api.patch("/api/user-settings", json={"changes": {"selected_model": "m"}, "expected_version": 0})
    assert resp.status_code == 503
    text = "\n".join(r.getMessage() + (str(r.exc_info) if r.exc_info else "") for r in caplog.records)
    assert "User settings write failed (OperationalError" in text
    assert "secret-value" not in text and "hunter2" not in text
