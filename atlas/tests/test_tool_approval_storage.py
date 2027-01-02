# ruff: noqa: F811  (pytest fixtures imported by name are used as test arguments)
"""Where Always allow approvals are kept (issue #1310): both stores, the
routes, the table, and which store a deployment gets."""

import os
import uuid
from types import SimpleNamespace

import pytest
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, make_url, text
from sqlalchemy.exc import IntegrityError, OperationalError

from alembic import command
from atlas.application.chat.always_allow import (
    DatabaseToolApprovalStore,
    MemoryToolApprovalStore,
    get_tool_approval_store,
    set_tool_approval_store,
)
from atlas.core.log_sanitizer import get_current_user
from atlas.domain.tool_auto_approval import (
    MAX_ALWAYS_ALLOWED_TOOLS,
    AlwaysAllowListFull,
    is_tool_name,
)
from atlas.infrastructure.app_factory import AppFactory
from atlas.modules.chat_history import ToolApprovalRepository, get_session_factory, init_database
from atlas.modules.chat_history.database import reset_engine
from atlas.modules.chat_history.models import Base
from atlas.modules.chat_history.schema_migration import default_alembic_ini
from atlas.routes import tool_approval_routes

ALICE, BOB = "alice@example.com", "bob@example.com"
PG_URL = os.environ.get("ATLAS_TEST_POSTGRES_URL")


@pytest.fixture(params=["memory", "duckdb"])
def store(request, tmp_path):
    before = get_tool_approval_store()
    if request.param == "memory":
        chosen = MemoryToolApprovalStore()
    else:
        reset_engine()
        init_database(f"duckdb:///{tmp_path / 'approvals.db'}")
        chosen = DatabaseToolApprovalStore(ToolApprovalRepository(get_session_factory()))
    set_tool_approval_store(chosen)
    yield chosen
    set_tool_approval_store(before)
    reset_engine()


async def _names(store, user):
    return [tool["tool_name"] for tool in await store.list_tools(user)]


# ---- both stores behave the same ----------------------------------------------


@pytest.mark.asyncio
async def test_approvals_are_kept_per_user_and_tool(store):
    await store.save(ALICE, "docs_search", "v1:a")
    await store.save(BOB, "docs_search", "v1:b")
    await store.save(ALICE, "calendar_read", "v1:c")

    assert await store.get_fingerprint(" Alice@Example.com", "docs_search") == "v1:a"
    assert await store.get_fingerprint(BOB, "docs_search") == "v1:b"
    assert await store.get_fingerprint(BOB, "calendar_read") is None
    assert await store.get_fingerprint(ALICE, "docs_search_all") is None
    assert await _names(store, ALICE) == ["calendar_read", "docs_search"]
    assert all(tool["approved_at"].endswith("+00:00") for tool in await store.list_tools(ALICE))


@pytest.mark.asyncio
async def test_a_new_approval_replaces_the_old_definition(store):
    await store.save(ALICE, "docs_search", "v1:old")
    await store.save(ALICE, "docs_search", "v1:new")
    assert await store.get_fingerprint(ALICE, "docs_search") == "v1:new"
    assert await _names(store, ALICE) == ["docs_search"]


@pytest.mark.asyncio
async def test_removing_touches_only_what_was_named(store):
    for user in (ALICE, BOB):
        for tool in ("a_tool", "b_tool"):
            await store.save(user, tool, "v1:x")
    assert await store.remove(ALICE, "a_tool") == 1
    assert await store.remove(ALICE, "a_tool") == 0
    assert await _names(store, ALICE) == ["b_tool"]
    assert await store.remove(ALICE) == 1
    assert await _names(store, ALICE) == []
    assert await _names(store, BOB) == ["a_tool", "b_tool"]


@pytest.mark.asyncio
async def test_a_blank_identity_is_refused(store):
    for call in (store.get_fingerprint("  ", "t"), store.save("", "t", "v1:x"),
                 store.list_tools(""), store.remove(" ")):
        with pytest.raises(ValueError):
            await call


@pytest.mark.asyncio
async def test_a_full_list_refuses_a_new_tool_but_not_an_update(store):
    for i in range(MAX_ALWAYS_ALLOWED_TOOLS):
        await store.save(ALICE, f"tool_{i}", "v1:x")
    with pytest.raises(AlwaysAllowListFull):
        await store.save(ALICE, "one_more", "v1:x")
    await store.save(ALICE, "tool_0", "v1:y")
    assert await store.get_fingerprint(ALICE, "tool_0") == "v1:y"
    await store.save(BOB, "one_more", "v1:x")


def test_a_save_that_loses_a_race_tries_again(monkeypatch):
    """Two replicas insert the same row: the second finds it and updates it."""
    repository = ToolApprovalRepository(session_factory=None)
    outcomes = [IntegrityError("insert", {}, Exception("duplicate key")), None]
    calls = []

    def save_once(*args):
        calls.append(args)
        outcome = outcomes.pop(0)
        if outcome:
            raise outcome

    monkeypatch.setattr(repository, "_save_once", save_once)
    repository.save(ALICE, "docs_search", "v1:x")
    assert calls == [(ALICE, "docs_search", "v1:x")] * 2

    outcomes[:] = [OperationalError("insert", {}, Exception("connection lost")), None]
    with pytest.raises(OperationalError):
        repository.save(ALICE, "docs_search", "v1:x")


def test_what_counts_as_a_tool_name():
    for bad in ("", None, 7, "x" * 257, "a\nb", "a\x00", "del\x7f", "c1\x85"):
        assert is_tool_name(bad) is False
    assert is_tool_name("caf\u00e9_lookup") is True


# ---- the routes ----------------------------------------------------------------


@pytest.fixture
def api():
    app = FastAPI()
    app.include_router(tool_approval_routes.router)
    def current_user(request: Request) -> str:
        return request.headers.get("x-test-user", "")

    app.dependency_overrides[get_current_user] = current_user
    return TestClient(app)


def _as(user):
    return {"x-test-user": user}


@pytest.mark.asyncio
async def test_each_user_reads_and_removes_their_own_list(store, api):
    for user in (ALICE, BOB):
        await store.save(user, "docs_search", "v1:x")
        await store.save(user, "files/read", "v1:x")

    listed = api.get("/api/tool-approvals", headers=_as(ALICE)).json()
    assert listed["available"] is True
    assert [t["tool_name"] for t in listed["tools"]] == ["docs_search", "files/read"]
    # The fingerprint is the server's business.
    assert set(listed["tools"][0]) == {"tool_name", "approved_at"}

    # A slash in a name must not turn into another path.
    gone = api.delete("/api/tool-approvals/files%2Fread", headers=_as(ALICE))
    assert (gone.status_code, gone.json()) == (200, {"removed": 1})
    assert await _names(store, ALICE) == ["docs_search"]
    assert api.delete("/api/tool-approvals", headers=_as(ALICE)).json() == {"removed": 1}
    assert await _names(store, ALICE) == []
    assert await _names(store, BOB) == ["docs_search", "files/read"]


def test_there_is_no_way_to_add_an_approval_over_rest(store, api):
    for method in ("post", "put", "patch"):
        for path in ("/api/tool-approvals", "/api/tool-approvals/docs_search"):
            assert getattr(api, method)(path, headers=_as(ALICE)).status_code == 405


def test_a_caller_without_an_identity_is_refused(store, api):
    assert api.get("/api/tool-approvals", headers=_as(" ")).status_code == 401
    assert api.delete("/api/tool-approvals", headers=_as(" ")).status_code == 401


def test_a_name_no_tool_could_have_is_refused(store, api):
    for bad in ("a%09b", "x" * 257):
        assert api.delete(f"/api/tool-approvals/{bad}", headers=_as(ALICE)).status_code == 422


@pytest.mark.parametrize("broken", [None, "store"])
def test_a_removal_that_cannot_be_done_is_an_error(api, broken):
    """Never reported as success: the tool may still be allowed."""
    async def fail(*args):
        raise OperationalError("delete", {"user": ALICE}, Exception("connection lost"))

    before = get_tool_approval_store()
    set_tool_approval_store(
        SimpleNamespace(remove=fail, list_tools=fail) if broken else None
    )
    try:
        response = api.delete("/api/tool-approvals/docs_search", headers=_as(ALICE))
        assert response.status_code == 503
        assert "may still be allowed" in response.json()["detail"]
        listed = api.get("/api/tool-approvals", headers=_as(ALICE))
        if broken:
            assert listed.status_code == 503
        else:
            assert listed.json() == {"available": False, "tools": []}
    finally:
        set_tool_approval_store(before)


# ---- which store a deployment gets ----------------------------------------------


@pytest.mark.parametrize(
    "repository, redis, database_wanted, expected",
    [
        ("repo", None, True, DatabaseToolApprovalStore),
        ("repo", "redis", True, DatabaseToolApprovalStore),
        (None, None, False, MemoryToolApprovalStore),
        # Replicas may exist, and a removal on one would not reach the others.
        (None, "redis", False, type(None)),
        # The database failed to start: its approvals can be neither read nor removed.
        (None, None, True, type(None)),
        (None, "redis", True, type(None)),
    ],
)
def test_the_store_fits_the_deployment(repository, redis, database_wanted, expected):
    before = get_tool_approval_store()
    factory = SimpleNamespace(
        tool_approval_repository=repository,
        redis=redis,
        config_manager=SimpleNamespace(
            app_settings=SimpleNamespace(persistent_user_data_enabled=database_wanted)
        ),
    )
    try:
        AppFactory._configure_tool_approval_store(factory)
        assert type(get_tool_approval_store()) is expected
    finally:
        set_tool_approval_store(before)


# ---- migration 007 ---------------------------------------------------------------


def _migrate(db_url, monkeypatch, action, revision):
    monkeypatch.setenv("CHAT_HISTORY_DB_URL", db_url)
    cfg = Config(str(default_alembic_ini()))
    engine = create_engine(db_url)
    try:
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            action(cfg, revision)
    finally:
        engine.dispose()


def _check_migration(db_url, monkeypatch):
    _migrate(db_url, monkeypatch, command.upgrade, "006")
    engine = create_engine(db_url)
    try:
        assert "tool_approvals" not in inspect(engine).get_table_names()
        _migrate(db_url, monkeypatch, command.upgrade, "head")
        insp = inspect(engine)
        assert {c["name"] for c in insp.get_columns("tool_approvals")} == {
            "user_email", "tool_name", "fingerprint", "approved_at",
        }
        assert insp.get_pk_constraint("tool_approvals")["constrained_columns"] == [
            "user_email", "tool_name",
        ]
        with engine.connect() as conn:
            diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
        assert [d for d in diff if "tool_approvals" in repr(d)] == []
        _migrate(db_url, monkeypatch, command.downgrade, "006")
        names = inspect(engine).get_table_names()
        assert "tool_approvals" not in names and "user_settings" in names
    finally:
        engine.dispose()


def test_migration_007_sqlite(tmp_path, monkeypatch):
    _check_migration(f"sqlite:///{tmp_path / 'm.db'}", monkeypatch)


def test_migration_007_postgresql(monkeypatch):
    if not PG_URL:
        pytest.skip("ATLAS_TEST_POSTGRES_URL not set")
    admin = create_engine(PG_URL, isolation_level="AUTOCOMMIT")
    name = f"atlas_m007_{uuid.uuid4().hex[:10]}"
    with admin.connect() as conn:
        conn.execute(text(f"CREATE DATABASE {name}"))
    try:
        url = make_url(PG_URL).set(database=name).render_as_string(hide_password=False)
        _check_migration(url, monkeypatch)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
        admin.dispose()
