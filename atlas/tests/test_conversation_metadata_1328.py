"""Persistent conversation and message metadata (issue #1328).

The repository on DuckDB (the dev backend): usage columns and totals from a
message's ``llm_usage``, unknown kept as NULL, feedback carried across saves,
pin/archive state, file associations, export, and per-user isolation. Plus an
existing DuckDB file upgraded in place, migration 007 on SQLite (Alembic has
no DuckDB dialect) and, with ``ATLAS_TEST_POSTGRES_URL``, on PostgreSQL, and
the REST routes.
"""

import os
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, inspect, text

from atlas.domain.messages.message_usage import LLM_USAGE_METADATA_KEY
from atlas.modules.chat_history.database import reset_engine
from atlas.modules.config.config_manager import config_manager

PG_URL = os.environ.get("ATLAS_TEST_POSTGRES_URL")
OWNER = "owner@example.com"
OTHER = "other@example.com"


@pytest.fixture(autouse=True)
def _clean_engine():
    reset_engine()
    yield
    reset_engine()


@pytest.fixture
def repo(tmp_path):
    from atlas.modules.chat_history import ConversationRepository, get_session_factory, init_database

    init_database(f"duckdb:///{tmp_path / 'meta.db'}")
    return ConversationRepository(get_session_factory())


def _usage(model="gpt-x", inp=100, out=20, calls=2, cached=None):
    return {
        "schema_version": 1, "model": model, "provider": "openai", "llm_calls": calls,
        "input_tokens": inp, "output_tokens": out, "cached_tokens": cached, "reasoning_tokens": None,
        "latency_ms": 900, "time_to_first_token_ms": 150, "finish_reason": "stop",
        "status": "completed", "invocations": [{"invocation_id": "i1"}, {"invocation_id": "i2"}],
    }


def _turn(with_usage=True, **usage):
    user_id, reply_id = str(uuid.uuid4()), str(uuid.uuid4())
    reply_meta = {"message_type": "chat"}
    if with_usage:
        reply_meta[LLM_USAGE_METADATA_KEY] = _usage(**usage)
    return [
        {"id": user_id, "role": "user", "content": "q", "message_type": "chat"},
        {"id": reply_id, "role": "assistant", "content": "a", "message_type": "chat", "metadata": reply_meta},
    ]


def _save(repo, conv_id, messages, user=OWNER, **kwargs):
    return repo.save_conversation(conv_id, user, "t", "gpt-x", messages, metadata={"agent_mode": True}, **kwargs)


class TestUsagePersistence:
    def test_message_usage_columns_and_conversation_totals(self, repo):
        first = _turn(inp=100, out=20, calls=2, cached=40)
        _save(repo, "c1", first)
        _save(repo, "c1", first + _turn(inp=50, out=5, calls=1))
        conv = repo.get_conversation("c1", OWNER)
        reply = conv["messages"][1]
        assert reply["usage"]["model"] == "gpt-x" and reply["usage"]["provider"] == "openai"
        assert reply["usage"]["input_tokens"] == 100 and reply["usage"]["cached_tokens"] == 40
        assert reply["usage"]["llm_calls"] == 2 and reply["usage"]["time_to_first_token_ms"] == 150
        assert reply["metadata"][LLM_USAGE_METADATA_KEY]["invocations"][0]["invocation_id"] == "i1"
        assert conv["messages"][0]["usage"] is None  # the prompt made no call
        assert conv["usage"] == {
            "input_tokens": 150, "output_tokens": 25, "cached_tokens": 40,
            "reasoning_tokens": None, "llm_calls": 3,
        }

    def test_legacy_conversation_reads_as_unknown(self, repo):
        _save(repo, "legacy", _turn(with_usage=False))
        conv = repo.get_conversation("legacy", OWNER)
        assert all(m["usage"] is None for m in conv["messages"])
        assert all(v is None for v in conv["usage"].values())
        assert conv["pinned"] is False and conv["archived"] is False and conv["files"] == []
        listed = repo.list_conversations(OWNER)[0]
        assert listed["usage"]["input_tokens"] is None

    def test_usage_view_is_owner_only(self, repo):
        _save(repo, "c2", _turn())
        view = repo.get_conversation_usage("c2", OWNER)
        assert view["usage"]["llm_calls"] == 2
        assert [m["role"] for m in view["messages"]] == ["assistant"]
        assert "content" not in view["messages"][0]
        assert repo.get_conversation_usage("c2", OTHER) is None


class TestFeedback:
    def test_feedback_survives_later_saves_and_is_exported(self, repo):
        turn = _turn()
        _save(repo, "c1", turn)
        reply_id = turn[1]["id"]
        assert repo.record_message_feedback("c1", reply_id, OWNER, -1, "  wrong citation ")
        _save(repo, "c1", turn + _turn())
        msg = repo.get_conversation("c1", OWNER)["messages"][1]
        assert msg["feedback"]["rating"] == -1 and msg["feedback"]["comment"] == "wrong citation"
        exported = repo.export_all_conversations(OWNER)[0]["messages"][1]
        assert exported["id"] == reply_id and exported["feedback"]["rating"] == -1

    def test_feedback_is_scoped_to_the_owner(self, repo):
        turn = _turn()
        _save(repo, "c1", turn)
        assert not repo.record_message_feedback("c1", turn[1]["id"], OTHER, 1)
        assert not repo.record_message_feedback("c1", "no-such-message", OWNER, 1)
        assert repo.get_conversation("c1", OWNER)["messages"][1]["feedback"] is None


class TestState:
    def test_pin_and_archive_without_touching_updated_at(self, repo):
        _save(repo, "c1", _turn())
        _save(repo, "c2", _turn())
        before = repo.get_conversation("c1", OWNER)["updated_at"]
        state = repo.set_conversation_state("c1", OWNER, pinned=True, archived=True)
        assert state["pinned"] and state["archived"] and state["pinned_at"]
        assert repo.get_conversation("c1", OWNER)["updated_at"] == before
        assert [c["id"] for c in repo.list_conversations(OWNER, archived=False)] == ["c2"]
        assert [c["id"] for c in repo.list_conversations(OWNER, archived=True)] == ["c1"]
        assert repo.count_conversations(OWNER, archived=False) == 1
        assert len(repo.list_conversations(OWNER)) == 2
        # A chat save never changes the owner-set state.
        _save(repo, "c1", _turn() + _turn())
        assert repo.get_conversation("c1", OWNER)["archived"] is True
        assert repo.set_conversation_state("c1", OWNER, archived=False)["archived"] is False

    def test_state_is_owner_only(self, repo):
        _save(repo, "c1", _turn())
        assert repo.set_conversation_state("c1", OTHER, pinned=True) is None
        assert repo.get_conversation("c1", OWNER)["pinned"] is False


class TestFilesAndIdentity:
    def test_files_are_associated_once_and_removed_with_the_conversation(self, repo):
        turn = _turn()
        files = [{"filename": "a.pdf", "file_key": "users/o/a.pdf", "content_type": "application/pdf",
                  "size_bytes": 10, "source": "user", "message_id": turn[0]["id"]}]
        _save(repo, "c1", turn, files=files, user_oid="0000-oid")
        later = _turn()
        _save(repo, "c1", turn + later, files=files + [
            {"filename": "a.pdf", "file_key": "users/o/a.pdf", "message_id": later[0]["id"]},
            {"filename": "out.csv", "file_key": "users/o/out.csv", "source": "tool", "message_id": later[0]["id"]},
        ])
        conv = repo.get_conversation("c1", OWNER)
        assert conv["user_oid"] == "0000-oid"
        by_name = {f["filename"]: f for f in conv["files"]}
        assert set(by_name) == {"a.pdf", "out.csv"}
        assert by_name["a.pdf"]["message_id"] == turn[0]["id"]  # first association kept
        assert by_name["a.pdf"]["owner"] == OWNER and by_name["out.csv"]["source"] == "tool"
        assert repo.export_all_conversations(OWNER)[0]["files"]
        assert repo.delete_conversation("c1", OWNER)
        _save(repo, "c1", _turn())
        assert repo.get_conversation("c1", OWNER)["files"] == []

    def test_a_save_without_an_oid_keeps_the_stored_one(self, repo):
        _save(repo, "c1", _turn(), user_oid="abc")
        _save(repo, "c1", _turn() + _turn())
        assert repo.get_conversation("c1", OWNER)["user_oid"] == "abc"


class TestRestoreKeepsIds:
    def test_reload_keeps_stored_ids_so_feedback_survives_a_resave(self, repo):
        from atlas.application.chat.utilities.conversation_loader import load_messages_into_history
        from atlas.domain.messages.models import ConversationHistory

        turn = _turn()
        _save(repo, "c1", turn)
        repo.record_message_feedback("c1", turn[1]["id"], OWNER, 1)
        history = ConversationHistory()
        load_messages_into_history(history, repo.get_conversation("c1", OWNER)["messages"], "c1")
        assert [str(m.id) for m in history.messages] == [turn[0]["id"], turn[1]["id"]]
        resaved = [{**m.to_dict(), "message_type": "chat"} for m in history.messages]
        _save(repo, "c1", resaved + _turn())
        assert repo.get_conversation("c1", OWNER)["messages"][1]["feedback"]["rating"] == 1

    def test_duplicate_or_invalid_ids_get_fresh_ones(self):
        from atlas.application.chat.utilities.conversation_loader import load_messages_into_history
        from atlas.domain.messages.models import ConversationHistory

        same = str(uuid.uuid4())
        history = ConversationHistory()
        load_messages_into_history(history, [
            {"id": same, "role": "user", "content": "a"},
            {"id": same, "role": "assistant", "content": "b"},
            {"id": "not-a-uuid", "role": "user", "content": "c"},
        ], "c")
        ids = [str(m.id) for m in history.messages]
        assert ids[0] == same and len(set(ids)) == 3


class TestDuckDBUpgradeInPlace:
    def test_existing_file_gains_the_new_columns_and_stays_readable(self, tmp_path):
        db = tmp_path / "old.db"
        engine = create_engine(f"duckdb:///{db}")
        now = datetime.now(timezone.utc)
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "CREATE TABLE conversations (id VARCHAR(36) PRIMARY KEY, user_email VARCHAR(255) NOT NULL, "
                "title VARCHAR(500), model VARCHAR(255), created_at TIMESTAMPTZ NOT NULL, "
                "updated_at TIMESTAMPTZ NOT NULL, message_count INTEGER NOT NULL, metadata_json TEXT)"
            )
            conn.exec_driver_sql(
                "CREATE TABLE conversation_messages (id VARCHAR(36) PRIMARY KEY, conversation_id VARCHAR(36) "
                "NOT NULL, role VARCHAR(20) NOT NULL, content TEXT, message_type VARCHAR(50), "
                "timestamp TIMESTAMPTZ NOT NULL, sequence_number INTEGER NOT NULL, metadata_json TEXT)"
            )
            conn.execute(text(
                "INSERT INTO conversations VALUES ('old', :u, 't', 'm', :n, :n, 1, NULL)"
            ), {"u": OWNER, "n": now})
            conn.execute(text(
                "INSERT INTO conversation_messages VALUES ('m1', 'old', 'user', 'hi', 'chat', :n, 0, NULL)"
            ), {"n": now})
        engine.dispose()

        from atlas.modules.chat_history import ConversationRepository, get_session_factory, init_database

        init_database(f"duckdb:///{db}")
        repo = ConversationRepository(get_session_factory())
        conv = repo.get_conversation("old", OWNER)
        assert conv["messages"][0]["content"] == "hi" and conv["messages"][0]["usage"] is None
        assert conv["usage"]["llm_calls"] is None
        _save(repo, "old", conv["messages"][:1] + _turn())
        assert repo.get_conversation("old", OWNER)["usage"]["llm_calls"] == 2


def _migrate(db_url, monkeypatch, action, revision):
    from alembic.config import Config

    from atlas.modules.chat_history.schema_migration import default_alembic_ini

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
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from alembic import command
    from atlas.modules.chat_history.models import Base

    _migrate(db_url, monkeypatch, command.upgrade, "006")
    engine = create_engine(db_url)
    now = datetime.now(timezone.utc)
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO conversations (id, user_email, title, model, created_at, updated_at, message_count) "
                "VALUES ('c1', 'u@example.com', 't', 'm', :n, :n, 1)"
            ), {"n": now})
            conn.execute(text(
                "INSERT INTO conversation_messages (id, conversation_id, role, content, timestamp, sequence_number) "
                "VALUES ('m1', 'c1', 'user', 'hi', :n, 0)"
            ), {"n": now})
        _migrate(db_url, monkeypatch, command.upgrade, "head")
        insp = inspect(engine)
        assert "conversation_files" in insp.get_table_names()
        assert {"user_oid", "pinned_at", "llm_call_count"} <= {c["name"] for c in insp.get_columns("conversations")}
        with engine.connect() as conn:
            # Nothing backfilled: existing rows are unknown, not zero.
            row = conn.execute(text("SELECT llm_call_count, total_input_tokens FROM conversations")).one()
            assert tuple(row) == (None, None)
            row = conn.execute(text("SELECT input_tokens, feedback_rating FROM conversation_messages")).one()
            assert tuple(row) == (None, None)
            diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
        relevant = [d for d in diff if any(t in repr(d) for t in (
            "conversation_files", "'conversations'", "'conversation_messages'"))]
        assert relevant == []
        _migrate(db_url, monkeypatch, command.downgrade, "006")
        insp = inspect(engine)
        assert "conversation_files" not in insp.get_table_names()
        assert "user_oid" not in {c["name"] for c in insp.get_columns("conversations")}
        with engine.connect() as conn:
            assert conn.execute(text("SELECT content FROM conversation_messages")).scalar() == "hi"
    finally:
        engine.dispose()


def test_migration_007_on_sqlite(tmp_path, monkeypatch):
    _check_migration(f"sqlite:///{tmp_path / 'm.db'}", monkeypatch)


@pytest.mark.skipif(not PG_URL, reason="ATLAS_TEST_POSTGRES_URL not set")
def test_migration_007_on_postgres(monkeypatch):
    engine = create_engine(PG_URL)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    engine.dispose()
    _check_migration(PG_URL, monkeypatch)


class TestRoutes:
    @pytest.fixture
    def client(self, repo):
        from main import app
        from starlette.testclient import TestClient

        with patch("atlas.routes.conversation_routes._get_repo", return_value=repo):
            yield TestClient(app)

    @property
    def user(self):
        return config_manager.app_settings.test_user

    def _headers(self):
        return {"X-User-Email": self.user}

    def test_usage_route(self, client, repo):
        repo.save_conversation("r1", self.user, "t", "gpt-x", _turn())
        resp = client.get("/api/conversations/r1/usage", headers=self._headers())
        assert resp.status_code == 200
        body = resp.json()
        assert body["usage"]["llm_calls"] == 2 and body["messages"][0]["usage"]["model"] == "gpt-x"
        assert client.get("/api/conversations/missing/usage", headers=self._headers()).status_code == 404

    def test_state_route(self, client, repo):
        repo.save_conversation("r2", self.user, "t", "gpt-x", _turn())
        resp = client.patch("/api/conversations/r2/state", json={"archived": True}, headers=self._headers())
        assert resp.status_code == 200 and resp.json()["archived"] is True
        listed = client.get("/api/conversations?archived=false", headers=self._headers()).json()
        assert listed["conversations"] == [] and listed["total"] == 0
        assert client.patch("/api/conversations/r2/state", json={}, headers=self._headers()).status_code == 400
        assert client.patch(
            "/api/conversations/nope/state", json={"pinned": True}, headers=self._headers()
        ).status_code == 404

    def test_export_carries_the_new_metadata(self, client, repo):
        repo.save_conversation("r3", self.user, "t", "gpt-x", _turn())
        conv = client.get("/api/conversations/export", headers=self._headers()).json()["conversations"][0]
        assert conv["usage"]["llm_calls"] == 2 and "pinned" in conv and "files" in conv
        assert conv["messages"][1]["usage"]["output_tokens"] == 20

    def test_feedback_links_to_the_message(self, client, repo, tmp_path):
        from atlas.infrastructure.app_factory import app_factory

        turn = _turn()
        repo.save_conversation("r4", self.user, "t", "gpt-x", turn)
        with patch("atlas.routes.feedback_routes.get_feedback_directory", return_value=tmp_path), \
                patch.object(app_factory, "conversation_repository", repo, create=True):
            resp = client.post("/api/feedback", headers=self._headers(), json={
                "rating": 1, "comment": "good", "conversation_id": "r4", "message_id": turn[1]["id"],
            })
            assert resp.status_code == 200 and resp.json()["message_feedback_recorded"] is True
            resp = client.post("/api/feedback", headers=self._headers(), json={"rating": 0, "comment": "x"})
            assert "message_feedback_recorded" not in resp.json()
        msg = repo.get_conversation("r4", self.user)["messages"][1]
        assert msg["feedback"] == {"rating": 1, "comment": "good", "submitted_at": msg["feedback"]["submitted_at"]}


@pytest.mark.skipif(not PG_URL, reason="ATLAS_TEST_POSTGRES_URL not set")
def test_repository_on_a_migrated_postgres(monkeypatch):
    """The ORM works against a database Alembic brought to head (production path)."""
    from alembic import command
    from atlas.modules.chat_history import ConversationRepository, get_session_factory
    from atlas.modules.chat_history.database import get_engine

    engine = create_engine(PG_URL)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    engine.dispose()
    _migrate(PG_URL, monkeypatch, command.upgrade, "head")
    repo = ConversationRepository(get_session_factory(get_engine(PG_URL)))
    turn = _turn()
    files = [{"filename": "a.txt", "file_key": "k/a.txt", "source": "user", "message_id": turn[0]["id"]}]
    _save(repo, "pg1", turn, files=files, user_oid="oid-1")
    assert repo.record_message_feedback("pg1", turn[1]["id"], OWNER, 1, "ok")
    _save(repo, "pg1", turn + _turn(), files=files)
    assert repo.set_conversation_state("pg1", OWNER, pinned=True)["pinned"] is True
    conv = repo.get_conversation("pg1", OWNER)
    assert conv["usage"]["llm_calls"] == 4 and conv["user_oid"] == "oid-1"
    assert conv["messages"][1]["feedback"]["rating"] == 1 and len(conv["files"]) == 1
    assert repo.get_conversation_usage("pg1", OTHER) is None
    assert repo.delete_conversation("pg1", OWNER)


@pytest.mark.skipif(not PG_URL, reason="ATLAS_TEST_POSTGRES_URL not set")
def test_feedback_waits_for_an_in_progress_save_on_postgres(monkeypatch):
    """Feedback takes the conversation row lock a save holds (review finding).

    Otherwise feedback committed between a save's snapshot and its row
    replace would be acknowledged and then written over with the old value.
    """
    import threading

    from alembic import command
    from atlas.modules.chat_history import ConversationRepository, get_session_factory
    from atlas.modules.chat_history.database import get_engine

    engine = create_engine(PG_URL)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    engine.dispose()
    _migrate(PG_URL, monkeypatch, command.upgrade, "head")
    repo = ConversationRepository(get_session_factory(get_engine(PG_URL)))
    turn = _turn()
    _save(repo, "lock1", turn)

    locker = create_engine(PG_URL)
    conn = locker.connect()
    tx = conn.begin()
    conn.execute(text("SELECT id FROM conversations WHERE id = 'lock1' FOR UPDATE"))
    done = threading.Event()
    result = {}

    def submit():
        result["ok"] = repo.record_message_feedback("lock1", turn[1]["id"], OWNER, 1, "x")
        done.set()

    worker = threading.Thread(target=submit)
    worker.start()
    try:
        assert not done.wait(1.0), "feedback must wait for the save holding the row"
    finally:
        tx.commit()
        conn.close()
        locker.dispose()
    assert done.wait(10) and result["ok"] is True
    worker.join(5)
