# ruff: noqa: F811  (pytest fixtures imported by name are used as test arguments)
"""Workspace routes with chat history disabled (issue #1306).

Workspaces persist in the configured database independently of chat history:
full CRUD must work, other users' ids must stay invisible, database failures
must surface as an actionable 503 (never a 200 with an empty list), and the
conversation endpoints must keep reporting that history is disabled.
"""

import pytest
from sqlalchemy.exc import OperationalError
from user_data_api_fixtures import api, as_user, build_client  # noqa: F401

from atlas.modules.chat_history.database import reset_engine

CONFIG = {
    "active_prompt_key": "p1",
    "selected_tools": ["a_b", "a_b", "c_d"],
    "selected_prompts": [],
    "selected_data_sources": ["corpus"],
    "rag_enabled": True,
}


def test_full_crud_with_chat_history_disabled(api):
    created = api.post("/api/workspaces", json={"name": "Work", "config": CONFIG})
    assert created.status_code == 200
    ws = created.json()["workspace"]
    assert ws["config"]["selected_tools"] == ["a_b", "c_d"]

    listed = api.get("/api/workspaces").json()["workspaces"]
    assert [w["id"] for w in listed] == [ws["id"]]

    updated = api.put(f"/api/workspaces/{ws['id']}", json={"name": "Work 2"})
    assert updated.status_code == 200 and updated.json()["workspace"]["name"] == "Work 2"

    deleted = api.delete(f"/api/workspaces/{ws['id']}")
    assert deleted.status_code == 200
    assert api.get("/api/workspaces").json()["workspaces"] == []


def test_conversation_endpoints_still_report_history_disabled(api):
    resp = api.get("/api/conversations")
    assert resp.status_code == 200
    body = resp.json()
    assert body["conversations"] == []
    assert body["error"] == "Chat history is not enabled"


def test_user_cannot_see_modify_or_delete_another_users_workspace(api):
    ws = api.post("/api/workspaces", json={"name": "Private", "config": CONFIG}).json()["workspace"]
    bob = as_user("bob@test.com")

    assert api.get("/api/workspaces", headers=bob).json()["workspaces"] == []
    # 404, never 403, so ids cannot be probed.
    bob_put = api.put(f"/api/workspaces/{ws['id']}", json={"name": "pwn"}, headers=bob)
    assert bob_put.status_code == 404
    bob_delete = api.delete(f"/api/workspaces/{ws['id']}", headers=bob)
    assert bob_delete.status_code == 404

    mine = api.get("/api/workspaces").json()["workspaces"]
    assert len(mine) == 1 and mine[0]["name"] == "Private"
    assert mine[0]["updated_at"] == ws["updated_at"]


def test_mixed_case_email_maps_to_same_user(api):
    api.post("/api/workspaces", json={"name": "Case"}, headers=as_user("Alice@Test.COM"))
    listed = api.get("/api/workspaces", headers=as_user("alice@test.com")).json()["workspaces"]
    assert [w["name"] for w in listed] == ["Case"]


def test_workspaces_persist_across_engine_restart(monkeypatch, tmp_path):
    db = tmp_path / "restart.db"
    first = build_client(monkeypatch, db)
    ws = first.post("/api/workspaces", json={"name": "Durable", "config": CONFIG}).json()["workspace"]
    reset_engine()  # dispose the engine: simulates a process restart

    second = build_client(monkeypatch, db)
    listed = second.get("/api/workspaces").json()["workspaces"]
    reset_engine()
    assert [w["id"] for w in listed] == [ws["id"]]
    assert listed[0]["config"]["selected_data_sources"] == ["corpus"]


def test_disabled_feature_is_404(monkeypatch, tmp_path):
    client = build_client(monkeypatch, tmp_path / "off.db", feature_workspaces_enabled=False)
    try:
        assert client.get("/api/workspaces").status_code == 404
    finally:
        reset_engine()


def test_missing_repository_is_503_with_reason(api, monkeypatch):
    from atlas.infrastructure.app_factory import app_factory

    monkeypatch.setattr(app_factory, "workspace_repository", None)
    monkeypatch.setattr(app_factory, "startup_outcomes", {"user_data": "failed"})
    for resp in (
        api.get("/api/workspaces"),
        api.post("/api/workspaces", json={"name": "x"}),
        api.put("/api/workspaces/1", json={"name": "x"}),
        api.delete("/api/workspaces/1"),
    ):
        assert resp.status_code == 503
        assert resp.json()["detail"] == "Workspace and settings storage failed to initialize"


@pytest.mark.parametrize(
    "method,path,body,repo_method",
    [
        ("get", "/api/workspaces", None, "list_workspaces"),
        ("post", "/api/workspaces", {"name": "x"}, "create_workspace"),
        ("put", "/api/workspaces/1", {"name": "x"}, "update_workspace"),
        ("delete", "/api/workspaces/1", None, "delete_workspace"),
    ],
)
def test_database_error_is_actionable_503_not_200(api, monkeypatch, method, path, body, repo_method):
    def boom(*_args, **_kwargs):
        raise OperationalError("SELECT secret_table", {}, Exception("password=hunter2 host=db"))

    monkeypatch.setattr(api.workspaces, repo_method, boom)
    resp = api.request(method.upper(), path, json=body)
    assert resp.status_code == 503
    detail = resp.json()["detail"]
    if method == "get":
        assert detail.startswith("Workspace storage is unavailable; your workspaces could not be loaded.")
    else:
        assert detail.startswith("Workspace storage is unavailable; your change was not saved.")
    assert "X-Atlas-Commit-Uncertain" not in resp.headers
    # The raw database error never reaches the client.
    assert "hunter2" not in resp.text and "secret_table" not in resp.text


# --- commit-uncertain handling --------------------------------------------


def _fail_commit(monkeypatch):
    from sqlalchemy.orm import Session

    def boom(self):
        raise OperationalError("COMMIT", {}, Exception("password=hunter2"))

    monkeypatch.setattr(Session, "commit", boom)


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("post", "/api/workspaces", {"name": "x"}),
        ("put", "/api/workspaces/{id}", {"name": "renamed"}),
        ("delete", "/api/workspaces/{id}", None),
    ],
)
def test_commit_failure_is_uncertain_503_with_header(api, monkeypatch, method, path, body):
    ws = api.workspaces.create_workspace("alice@test.com", "seed")
    _fail_commit(monkeypatch)
    resp = api.request(method.upper(), path.format(id=ws["id"]), json=body)
    assert resp.status_code == 503
    assert resp.headers["X-Atlas-Commit-Uncertain"] == "true"
    assert resp.json()["detail"].startswith("Workspace storage did not confirm your change")
    assert "may have been saved" in resp.json()["detail"]
    assert "hunter2" not in resp.text


def test_flush_failure_is_definite_not_saved(api, monkeypatch):
    from sqlalchemy.orm import Session

    def boom(self, *args, **kwargs):
        raise OperationalError("INSERT", {}, Exception("db down"))

    monkeypatch.setattr(Session, "flush", boom)
    resp = api.post("/api/workspaces", json={"name": "x"})
    assert resp.status_code == 503
    assert "X-Atlas-Commit-Uncertain" not in resp.headers
    assert resp.json()["detail"].startswith("Workspace storage is unavailable; your change was not saved.")


def test_commit_uncertain_is_not_a_sqlalchemy_error():
    from sqlalchemy.exc import SQLAlchemyError

    from atlas.modules.chat_history.workspace_repository import StorageCommitUncertain

    assert not issubclass(StorageCommitUncertain, SQLAlchemyError)


def test_create_returns_complete_dict_built_before_commit(api, monkeypatch):
    from sqlalchemy.orm import Session

    def no_refresh(self, *args, **kwargs):
        raise AssertionError("no refresh after commit")

    monkeypatch.setattr(Session, "refresh", no_refresh)
    resp = api.post("/api/workspaces", json={"name": " W ", "description": "d"})
    assert resp.status_code == 200
    ws = resp.json()["workspace"]
    assert ws["name"] == "W" and ws["description"] == "d"
    assert ws["id"] and ws["created_at"] and ws["updated_at"]
    stored = api.workspaces.get_workspace(ws["id"], "alice@test.com")
    assert stored is not None and stored["id"] == ws["id"]


def test_commit_failure_leaves_no_row_in_repository(api, monkeypatch):
    from atlas.modules.chat_history.workspace_repository import StorageCommitUncertain

    _fail_commit(monkeypatch)
    with pytest.raises(StorageCommitUncertain):
        api.workspaces.create_workspace("alice@test.com", "ghost")
    monkeypatch.undo()
    assert api.workspaces.list_workspaces("alice@test.com") == []


def test_a_refused_commit_conflict_is_a_definite_failure(api, monkeypatch):
    """A serialization failure at commit means the database refused it: not saved."""
    from sqlalchemy.orm import Session

    class SerializationFailure(Exception):
        sqlstate = "40001"
        pgcode = "40001"

    def refused(self):
        raise OperationalError("COMMIT", {}, SerializationFailure("could not serialize access"))

    monkeypatch.setattr(Session, "commit", refused)
    resp = api.post("/api/workspaces", json={"name": "x"})
    assert resp.status_code == 503
    assert "X-Atlas-Commit-Uncertain" not in resp.headers
    assert resp.json()["detail"].startswith("Workspace storage is unavailable; your change was not saved.")
