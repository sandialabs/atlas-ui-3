"""The per-partition memory quota holds under concurrent writers.

On PostgreSQL the count and the insert are serialized per (user, level)
partition by a transaction-scoped advisory lock, so writers on different
replicas cannot both pass the quota check. The PostgreSQL test needs
ATLAS_TEST_POSTGRES_URL (an admin URL; a throwaway database is created).
"""

import os
import threading
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from atlas.modules.chat_history.database import reset_engine
from atlas.modules.memory.memory_partition import MemoryPartition
from atlas.modules.memory.memory_policy import MemoryPolicyError
from atlas.modules.memory.memory_repository import MemoryRepository

PG_URL = os.environ.get("ATLAS_TEST_POSTGRES_URL")


@pytest.fixture(autouse=True)
def _clean_engine():
    reset_engine()
    yield
    reset_engine()


class _Session:
    def __init__(self, dialect):
        self.executed = []
        self._bind = SimpleNamespace(dialect=SimpleNamespace(name=dialect))

    def get_bind(self):
        return self._bind

    def execute(self, statement, params=None):
        self.executed.append((str(statement), params))


def test_quota_lock_is_taken_per_partition_on_postgresql_only():
    p = MemoryPartition("a@x.com", "Internal")
    pg = _Session("postgresql")
    MemoryRepository._lock_partition_quota(pg, p)
    assert len(pg.executed) == 1
    sql, params = pg.executed[0]
    assert "pg_advisory_xact_lock" in sql
    assert "a@x.com" in params["key"] and "Internal" in params["key"]
    other = _Session("postgresql")
    MemoryRepository._lock_partition_quota(other, MemoryPartition("a@x.com", "HIPAA"))
    assert other.executed[0][1]["key"] != params["key"]
    duck = _Session("duckdb")
    MemoryRepository._lock_partition_quota(duck, p)
    assert duck.executed == []


@pytest.fixture
def pg_url():
    if not PG_URL:
        pytest.skip("ATLAS_TEST_POSTGRES_URL not set")
    from alembic.config import Config

    from alembic import command
    from atlas.modules.chat_history.schema_migration import default_alembic_ini

    admin = create_engine(PG_URL, isolation_level="AUTOCOMMIT")
    name = f"atlas_memq_{uuid.uuid4().hex[:10]}"
    with admin.connect() as conn:
        conn.execute(text(f"CREATE DATABASE {name}"))
    url = make_url(PG_URL).set(database=name).render_as_string(hide_password=False)
    cfg = Config(str(default_alembic_ini()))
    engine = create_engine(url)
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")
    engine.dispose()
    yield url
    with admin.connect() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
    admin.dispose()


def test_concurrent_writers_never_exceed_the_quota_postgresql(pg_url):
    from atlas.modules.memory.memory_service import MemoryService

    engines = [create_engine(pg_url) for _ in range(4)]
    try:
        services = [
            MemoryService(sessionmaker(bind=e, expire_on_commit=False), max_per_partition=3)
            for e in engines
        ]
        p = MemoryPartition("a@x.com", "Internal")
        for name in ("ops-notes", "network-facts"):
            services[0].create_topic(
                p, name, f"Everything about {name} for this test partition.",
                f"Needed for the {name} test fixture; nothing else fits here.",
            )
        start = threading.Barrier(16)
        stored, refused, errors = [], [], []

        def write(service, n):
            start.wait()
            try:
                stored.append(service.write(
                    p, summary=f"Fact number {n} about the staging deploy.",
                    body="Seen in the runbook.", topics=["ops-notes", "network-facts"],
                ))
            except MemoryPolicyError:
                refused.append(n)
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=write, args=(services[i % 4], i)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        assert len(stored) == 3
        assert len(refused) == 13
        assert services[0].memories.count(p) == 3
    finally:
        for e in engines:
            e.dispose()
