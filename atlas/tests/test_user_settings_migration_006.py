"""Migration 006: the ``user_settings`` table (issue #1306).

Exercised on SQLite (Alembic has no DuckDB dialect) and, with
``ATLAS_TEST_POSTGRES_URL``, on PostgreSQL: the table and primary key exist,
server defaults apply, the schema matches the models, and the downgrade
restores 005 without touching existing data.
"""

import os
import uuid
from datetime import datetime, timezone

import pytest
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, make_url, text

from alembic import command
from atlas.modules.chat_history.database import reset_engine
from atlas.modules.chat_history.models import Base
from atlas.modules.chat_history.schema_migration import default_alembic_ini

PG_URL = os.environ.get("ATLAS_TEST_POSTGRES_URL")
EXPECTED_COLUMNS = {"user_email", "settings_json", "version", "created_at", "updated_at"}


@pytest.fixture(autouse=True)
def _clean_engine():
    reset_engine()
    yield
    reset_engine()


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


def _check(db_url, monkeypatch):
    _migrate(db_url, monkeypatch, command.upgrade, "005")
    engine = create_engine(db_url)
    now = datetime.now(timezone.utc)
    try:
        assert "user_settings" not in set(inspect(engine).get_table_names())
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO conversations (id, user_email, title, model, created_at, updated_at, "
                "message_count) VALUES ('c1', 'u@example.com', 't', 'm', :n, :n, 0)"
            ), {"n": now})

        _migrate(db_url, monkeypatch, command.upgrade, "head")
        insp = inspect(engine)
        assert "user_settings" in set(insp.get_table_names())
        assert {c["name"] for c in insp.get_columns("user_settings")} == EXPECTED_COLUMNS
        assert insp.get_pk_constraint("user_settings")["constrained_columns"] == ["user_email"]

        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO user_settings (user_email, created_at, updated_at) "
                "VALUES ('u@example.com', :n, :n)"
            ), {"n": now})
        with engine.connect() as conn:
            row = conn.execute(text(
                "SELECT user_email, settings_json, version FROM user_settings"
            )).one()
            assert tuple(row) == ("u@example.com", "{}", 1)
            diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
        assert [d for d in diff if "user_settings" in repr(d)] == []

        _migrate(db_url, monkeypatch, command.downgrade, "005")
        assert "user_settings" not in set(inspect(engine).get_table_names())
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM conversations")).scalar() == 1
    finally:
        engine.dispose()


def test_migration_006_sqlite(tmp_path, monkeypatch):
    _check(f"sqlite:///{tmp_path / 'm.db'}", monkeypatch)


def test_migration_006_postgresql(monkeypatch):
    if not PG_URL:
        pytest.skip("ATLAS_TEST_POSTGRES_URL not set")
    admin = create_engine(PG_URL, isolation_level="AUTOCOMMIT")
    name = f"atlas_m006_{uuid.uuid4().hex[:10]}"
    with admin.connect() as conn:
        conn.execute(text(f"CREATE DATABASE {name}"))
    try:
        _check(make_url(PG_URL).set(database=name).render_as_string(hide_password=False), monkeypatch)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
        admin.dispose()
