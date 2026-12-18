"""Built-in memory: policy, lifecycle and partition isolation over a real DuckDB.

The isolation matrix is the core guarantee: memories, topics, revisions and
references of one (user, classification) partition never surface in, or touch,
another partition -- whichever operation is used.
"""

import json
from itertools import product
from types import SimpleNamespace

import pytest

from atlas.modules.chat_history.database import reset_engine
from atlas.modules.memory.memory_partition import (
    UNCLASSIFIED,
    MemoryPartition,
    MemoryUnavailable,
    resolve_partition,
)
from atlas.modules.memory.memory_policy import (
    MemoryPolicyError,
    parse_expiry,
    utcnow,
    validate_summary,
)
from atlas.modules.memory.memory_repository import MemoryConflict, MemoryNotFound


@pytest.fixture(autouse=True)
def _clean_engine():
    reset_engine()
    yield
    reset_engine()


@pytest.fixture
def factory(tmp_path):
    from atlas.modules.chat_history import get_session_factory, init_database

    init_database(f"duckdb:///{tmp_path / 'memory.db'}")
    return get_session_factory()


@pytest.fixture
def service(factory):
    from atlas.modules.memory.memory_service import MemoryService

    return MemoryService(factory, max_per_partition=50)


def _seed_topics(service, partition, *names):
    for name in names:
        service.create_topic(
            partition, name, f"Everything about {name} for this test partition.",
            f"Needed for the {name} test fixture; nothing else fits here.",
        )


def _write(service, partition, summary="The deploy port is 8443 on staging.", topics=("ops-notes", "network-facts")):
    return service.write(partition, summary=summary, body="Seen in the runbook.", topics=list(topics))


# -- policy -------------------------------------------------------------------


@pytest.mark.parametrize("bad", [
    "Too short.",
    "No terminal punctuation here at all",
    "First sentence is here. Second sentence follows it.",
    "x" * 300 + ".",
    "The service listens on port 8080. It restarts nightly.",
    "Use the backup plan B. Then page the on-call engineer.",
    "Deploys run at 09:00. 2 replicas stay up during them.",
    "Use v2. for the API and the new client.",
])
def test_summary_must_be_one_sentence(bad):
    with pytest.raises(MemoryPolicyError):
        validate_summary(bad)


def test_summary_allows_listed_abbreviations():
    assert validate_summary("Use the v2 API, e.g. the new client, for exports etc. on staging.")
    assert validate_summary("Prefer Postgres vs. DuckDB for shared deployments.")


@pytest.mark.parametrize("value", [
    "1000000000d", "99999999y", "9999999999999w",
    # Valid ISO, but past datetime.max once converted to UTC.
    "9999-12-31T23:59:59-01:00",
])
def test_huge_relative_expiry_is_a_policy_error(value):
    with pytest.raises(MemoryPolicyError):
        parse_expiry(value, utcnow())


def test_expiry_parsing():
    now = utcnow()
    assert parse_expiry(None, now) is None
    assert parse_expiry("never", now) is None
    assert parse_expiry("7d", now) > now
    with pytest.raises(MemoryPolicyError):
        parse_expiry("2001-01-01", now)


def test_write_requires_two_existing_topics(service):
    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "ops-notes")
    with pytest.raises(MemoryPolicyError, match="at least 2"):
        _write(service, p, topics=("ops-notes",))
    with pytest.raises(MemoryPolicyError, match="unknown topic"):
        _write(service, p, topics=("ops-notes", "missing-topic"))


def test_near_duplicate_topic_needs_justification_naming_it(service):
    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "deploy-notes")
    with pytest.raises(MemoryPolicyError, match="looks close"):
        service.create_topic(p, "deploy-steps", "How deployments are performed step by step.",
                             "A different focus than other deployment material.")
    created = service.create_topic(
        p, "deploy-steps", "How deployments are performed step by step.",
        "deploy-notes holds observations; this holds ordered procedures only.",
    )
    assert created["compared_against"] == ["deploy-notes"]


# -- lifecycle ----------------------------------------------------------------


def test_lifecycle_edit_append_invalidate(service):
    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "ops-notes", "network-facts")
    m = _write(service, p)
    edited = service.edit(p, m["id"], old="runbook", new="staging runbook")
    assert edited["body"] == "Seen in the staging runbook."
    assert edited["revision"] == 2
    appended = service.append(p, m["id"], text="Confirmed twice.")
    assert appended["body"].endswith("Confirmed twice.")
    newer = _write(service, p, summary="The deploy port moved to 9443 on staging.")
    retired = service.invalidate(p, m["id"], reason="Port changed in the November rollout.",
                                 superseded_by=newer["id"])
    assert retired["status"] == "superseded"
    with pytest.raises(MemoryPolicyError, match="frozen"):
        service.edit(p, m["id"], summary="Another one-sentence summary for it.")
    history = service.read(p, m["id"], include_history=True)["history"]
    assert [h["change_kind"] for h in history] == ["create", "edit:body", "append", "invalidate"]
    assert {h["actor"] for h in history} == {"model"}
    # Retired memories drop out of default search.
    assert [r["id"] for r in service.search(p, "port")["results"]] == [newer["id"]]


def test_append_never_shortens_expiry(service):
    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "ops-notes", "network-facts")
    m = service.write(p, summary="The VPN token rotates every month.", body="b",
                      topics=["ops-notes", "network-facts"], expires_at="60d")
    after = service.append(p, m["id"], text="more", extend_expiry_to="1d")
    assert after["expires_at"] == m["expires_at"]


def test_search_ranks_summary_over_body(service):
    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "ops-notes", "network-facts")
    body_hit = service.write(p, summary="The office closes early on Fridays.",
                             body="Unrelated mention of kubernetes.", topics=["ops-notes", "network-facts"])
    summary_hit = service.write(p, summary="Kubernetes upgrades happen on Tuesdays.",
                                body="b", topics=["ops-notes", "network-facts"])
    assert [r["id"] for r in service.search(p, "kubernetes")["results"]] == [summary_hit["id"]]
    full = [r["id"] for r in service.search(p, "kubernetes", scope="full")["results"]]
    assert full == [summary_hit["id"], body_hit["id"]]


def test_search_bounds_and_topic_filter_run_in_the_database(service):
    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "ops-notes", "network-facts", "team-habits")
    ops = [
        service.write(p, summary=f"Ops fact number {i} is recorded here.", body="x" * 1000,
                      topics=["ops-notes", "network-facts"])
        for i in range(5)
    ]
    habit = service.write(p, summary="The team prefers short standups.", body="b",
                          topics=["team-habits", "network-facts"])
    newest = service.search(p, limit=3)
    assert newest["truncated"] is True and len(newest["results"]) == 3
    assert all("body" not in r for r in newest["results"])
    exact = service.search(p, limit=6)
    assert exact["truncated"] is False and len(exact["results"]) == 6
    only_habits = service.search(p, topics=["team-habits"])
    assert [r["id"] for r in only_habits["results"]] == [habit["id"]]
    ops_ids = {r["id"] for r in service.search(p, topics=["ops-notes"], limit=50)["results"]}
    assert ops_ids == {m["id"] for m in ops}
    assert service.search(p, topics=["no-such-topic"])["results"] == []


def _count_statements(factory):
    from sqlalchemy import event

    engine = factory().get_bind()
    seen = []

    def _record(conn, cursor, statement, *args):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    return engine, _record, seen


def test_summary_search_never_loads_bodies(service, factory):
    """Ranked summary search is a fixed number of queries and never reads a body."""
    from sqlalchemy import event

    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "ops-notes", "network-facts")

    def statements_for_search(count):
        for i in range(count):
            service.write(p, summary=f"Kubernetes fact {i} is recorded here.",
                          body="secret body text", topics=["ops-notes", "network-facts"])
        engine, hook, seen = _count_statements(factory)
        try:
            result = service.search(p, "kubernetes", limit=200)
        finally:
            event.remove(engine, "before_cursor_execute", hook)
        return result, seen

    few, few_sql = statements_for_search(1)
    many, many_sql = statements_for_search(9)
    assert len(few["results"]) == 1 and len(many["results"]) == 10
    assert len(many_sql) == len(few_sql)
    assert not any("body" in sql.split("FROM")[0] for sql in many_sql)


@pytest.mark.parametrize("query, scope", [(None, "full"), ("", "full"), (None, "summary")])
def test_unranked_listing_never_loads_bodies(service, factory, query, scope):
    """The Memory tab's plain listing asks for scope=full but scores nothing."""
    from sqlalchemy import event

    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "ops-notes", "network-facts")
    for i in range(3):
        service.write(p, summary=f"Kubernetes fact {i} is recorded here.",
                      body="secret body text", topics=["ops-notes", "network-facts"])
    engine, hook, seen = _count_statements(factory)
    try:
        result = service.search(p, query, scope=scope, for_model=False)
    finally:
        event.remove(engine, "before_cursor_execute", hook)
    assert len(result["results"]) == 3
    assert not any("body" in sql.split("FROM")[0] for sql in seen)


def test_history_read_does_not_load_revision_bodies(service):
    from sqlalchemy import event

    from atlas.modules.chat_history.database import get_engine

    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "ops-notes", "network-facts")
    m = _write(service, p)
    service.edit(p, m["id"], old="runbook", new="staging runbook")
    statements = []

    def capture(conn, cursor, statement, params, context, executemany):
        statements.append(statement)

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        history = service.read(p, m["id"], include_history=True)["history"]
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert [h["revision"] for h in history] == [1, 2]
    revision_selects = [s for s in statements if "FROM memory_revisions" in s]
    assert revision_selects
    assert not any("memory_revisions.body" in s for s in revision_selects)


def test_delete_all_works_in_chunks_and_stays_in_partition(service, monkeypatch):
    from atlas.modules.memory import memory_repository

    monkeypatch.setattr(memory_repository, "DELETE_CHUNK_SIZE", 2)
    p = MemoryPartition("a@x.com", "Internal")
    other = MemoryPartition("a@x.com", "HIPAA")
    _seed_topics(service, p, "ops-notes", "network-facts")
    _seed_topics(service, other, "ops-notes", "network-facts")
    for i in range(5):
        service.write(p, summary=f"Fact number {i} is recorded here.", body="b",
                      topics=["ops-notes", "network-facts"])
    kept = _write(service, other)
    deleted = service.delete_all(p)
    assert deleted == 5
    remaining = service.search(p, None, for_model=False)["results"]
    assert remaining == []
    survivor = service.read(other, kept["id"])
    assert survivor["id"] == kept["id"]


def test_ranked_search_prefilters_without_losing_matches(service):
    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "ops-notes", "network-facts", "deploy-steps")
    port = service.write(p, summary="The staging port is 8443 for deploys.", body="b",
                         topics=["ops-notes", "network-facts"])
    by_topic = service.write(p, summary="Rollbacks need a second approver.", body="b",
                             topics=["deploy-steps", "ops-notes"])
    in_body = service.write(p, summary="The office closes early on Fridays.",
                            body="Mentions a deploy_key file.", topics=["ops-notes", "network-facts"])
    # A plural query still meets the singular word through its stem.
    assert [r["id"] for r in service.search(p, "ports")["results"]] == [port["id"]]
    # A quoted phrase matches a hyphenated topic name.
    assert [r["id"] for r in service.search(p, '"deploy steps"')["results"]] == [by_topic["id"]]
    # Body text is a candidate only in full scope; "_" is literal, not a wildcard.
    assert service.search(p, '"deploy_key"')["results"] == []
    assert [r["id"] for r in service.search(p, '"deploy_key"', scope="full")["results"]] == [in_body["id"]]
    assert service.search(p, '"deployxkey"', scope="full")["results"] == []
    # Only stopwords: nothing can match.
    assert service.search(p, "the of and")["results"] == []


def test_ranked_search_is_capped_and_reports_it(service, monkeypatch):
    from atlas.modules.memory import memory_repository

    monkeypatch.setattr(memory_repository, "RANKED_CANDIDATE_CAP", 3)
    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "ops-notes", "network-facts")
    written = [
        service.write(p, summary=f"Kubernetes fact {i} is recorded here.", body="b",
                      topics=["ops-notes", "network-facts"])
        for i in range(5)
    ]
    result = service.search(p, "kubernetes", limit=20)
    assert result["truncated"] is True
    # At most the cap is scored (timestamps are per second, so which three
    # of these same-second rows is decided by id).
    assert len(result["results"]) == 3
    assert {r["id"] for r in result["results"]} <= {m["id"] for m in written}


def test_search_matches_words_in_any_script(service):
    from atlas.modules.memory.memory_search import candidate_terms

    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "ops-notes", "network-facts")
    german = service.write(p, summary="Die Ölwanne wird jeden Montag geprüft.", body="b",
                           topics=["ops-notes", "network-facts"])
    russian = service.write(p, summary="Сервер перезапускается каждую ночь.", body="Журнал в /var/log.",
                            topics=["ops-notes", "network-facts"])
    service.write(p, summary="The deploy port is 8443 on staging.", body="b",
                  topics=["ops-notes", "network-facts"])
    assert [r["id"] for r in service.search(p, "Ölwanne")["results"]] == [german["id"]]
    assert [r["id"] for r in service.search(p, "geprüft montag")["results"]] == [german["id"]]
    # Case-insensitive outside ASCII too, and body words in full scope.
    assert [r["id"] for r in service.search(p, "СЕРВЕР")["results"]] == [russian["id"]]
    assert service.search(p, "журнал")["results"] == []
    assert [r["id"] for r in service.search(p, "журнал", scope="full")["results"]] == [russian["id"]]
    # Non-ASCII terms skip the SQL pre-filter (backends lowercase them
    # differently) rather than risk dropping a match; ASCII terms keep it.
    assert candidate_terms("Ölwanne") is None
    assert candidate_terms('"geprüft"') is None
    assert candidate_terms("ports") == ["port"]


def test_model_write_loses_to_a_disable_that_lands_first(service, monkeypatch):
    """Disabling does not bump the revision, so the write itself must check it."""
    from sqlalchemy import update as sql_update

    from atlas.modules.chat_history.memory_models import MemoryRecord
    from atlas.modules.memory.memory_repository import MemoryRepository

    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "ops-notes", "network-facts")
    m = _write(service, p)
    original_get = MemoryRepository._get

    def get_then_user_disables(self, session, partition, memory_id, for_model):
        record = original_get(self, session, partition, memory_id, for_model)
        # The user disables it after the model's read, before its write.
        session.execute(
            sql_update(MemoryRecord).where(MemoryRecord.id == memory_id).values(disabled_at=utcnow())
        )
        return record

    monkeypatch.setattr(MemoryRepository, "_get", get_then_user_disables)
    with pytest.raises(MemoryConflict, match="no longer available"):
        service.append(p, m["id"], text="Model text for a memory the user just disabled.")
    with pytest.raises(MemoryConflict):
        service.invalidate(p, m["id"], reason="Outdated now.", actor="model")
    monkeypatch.setattr(MemoryRepository, "_get", original_get)
    current = service.read(p, m["id"], for_model=False)
    assert current["revision"] == 1 and current["body"] == "Seen in the runbook."
    assert current["status"] == "active"


def test_export_streams_in_bounded_batches(service, factory):
    from sqlalchemy import event

    from atlas.modules.chat_history.database import get_engine

    p = MemoryPartition("a@x.com", "Internal")
    other = MemoryPartition("a@x.com", "HIPAA")
    _seed_topics(service, p, "ops-notes", "network-facts")
    _seed_topics(service, other, "ops-notes", "network-facts")
    written = [
        service.write(p, summary=f"Fact number {i} is recorded here.", body=f"Body {i}.",
                      topics=["ops-notes", "network-facts"])
        for i in range(5)
    ]
    _write(service, other)
    selects = []

    def hook(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and "FROM memories" in statement:
            selects.append(statement)

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", hook)
    try:
        exported = list(service.memories.iter_export(p, batch_size=2))
    finally:
        event.remove(engine, "before_cursor_execute", hook)
    assert sorted(m["id"] for m in exported) == sorted(m["id"] for m in written)
    assert len({m["id"] for m in exported}) == 5
    assert all(m["body"].startswith("Body ") for m in exported)
    # Three batches of at most two rows each; bodies come with each batch.
    assert len(selects) == 3
    assert all("LIMIT" in sql.upper() for sql in selects)


def test_concurrent_edit_has_one_winner(service):
    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "ops-notes", "network-facts")
    m = _write(service, p)
    service.user_update(p, m["id"], {"body": "User rewrote it."}, expected_revision=1)
    with pytest.raises(MemoryConflict):
        service.user_update(p, m["id"], {"body": "Stale tab edit."}, expected_revision=1)


def test_disable_hides_from_model_paths_only(service):
    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "ops-notes", "network-facts")
    m = _write(service, p)
    service.set_disabled(p, m["id"], True)
    assert service.search(p, "port")["results"] == []
    with pytest.raises(MemoryNotFound):
        service.read(p, m["id"])
    with pytest.raises(MemoryNotFound):
        service.edit(p, m["id"], summary="Changed while disabled, which must fail.")
    assert service.list_topics(p)[0]["active_count"] == 0
    # A topic whose only members are disabled reports none to the model.
    from atlas.modules.memory.memory_tool_executor import _run

    model_view = _run(service, p, "atlas_memory_list_topics", {}, {})
    assert {t["name"]: t["active_count"] for t in model_view} == {"network-facts": 0, "ops-notes": 0}
    assert all("memory_count" not in t for t in model_view)
    user_view = service.search(p, "port", for_model=False)["results"]
    assert [r["disabled"] for r in user_view] == [True]
    service.set_disabled(p, m["id"], False)
    assert [r["id"] for r in service.search(p, "port")["results"]] == [m["id"]]


def test_delete_removes_every_trace(service, factory):
    from atlas.modules.chat_history.memory_models import (
        MemoryRecord,
        MemoryRevisionRecord,
        MemoryTopicMemberRecord,
    )

    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(service, p, "ops-notes", "network-facts")
    old = _write(service, p)
    new = _write(service, p, summary="The deploy port moved to 9443 on staging.")
    service.invalidate(p, new["id"], reason="Wrong, reverted the same day.", superseded_by=old["id"])
    deleted = service.delete(p, old["id"])
    assert deleted is True
    with factory() as s:
        for model, col in ((MemoryRecord, MemoryRecord.id),
                           (MemoryRevisionRecord, MemoryRevisionRecord.memory_id),
                           (MemoryTopicMemberRecord, MemoryTopicMemberRecord.memory_id)):
            assert s.query(model).filter(col == old["id"]).count() == 0
        assert s.query(MemoryRecord).filter(MemoryRecord.superseded_by_id == old["id"]).count() == 0
    deleted = service.delete(p, old["id"])
    assert deleted is False


def test_quota_per_partition(factory):
    from atlas.modules.memory.memory_service import MemoryService

    svc = MemoryService(factory, max_per_partition=1)
    p = MemoryPartition("a@x.com", "Internal")
    _seed_topics(svc, p, "ops-notes", "network-facts")
    _write(svc, p)
    with pytest.raises(MemoryPolicyError, match="memory is full"):
        _write(svc, p, summary="A second memory over the quota line.")


# -- partition isolation -------------------------------------------------------

USERS = ("alice@x.com", "bob@x.com")
LEVELS = ("Public", "Internal", "HIPAA", UNCLASSIFIED)
PARTITIONS = [MemoryPartition(u, lvl) for u, lvl in product(USERS, LEVELS)]


def _populate(service):
    written = {}
    for p in PARTITIONS:
        tag = f"{p.user_email.split('@')[0]}{LEVELS.index(p.classification)}"
        _seed_topics(service, p, "shared-name", f"only-{tag}")
        written[p] = service.write(
            p, summary=f"Secret {tag} codeword is zebra.", body=f"body {tag}",
            topics=["shared-name", f"only-{tag}"],
        )
    return written


def test_isolation_matrix(service):
    written = _populate(service)
    for p in PARTITIONS:
        mine = written[p]["id"]
        found = [r["id"] for r in service.search(p, "zebra", for_model=False)["results"]]
        assert found == [mine]
        topics = {t["name"] for t in service.list_topics(p)}
        assert len(topics) == 2 and "shared-name" in topics
        assert [t["name"] for t in service.suggest_topics(p, "zebra codeword only")] != []
        assert len(service.export(p)) == 1
        for other in PARTITIONS:
            if other == p:
                continue
            foreign = written[other]["id"]
            with pytest.raises(MemoryNotFound):
                service.read(p, foreign)
            with pytest.raises(MemoryNotFound):
                service.read(p, foreign, for_model=False)
            with pytest.raises(MemoryNotFound):
                service.edit(p, foreign, summary="Hijacked from another partition here.")
            with pytest.raises(MemoryNotFound):
                service.append(p, foreign, text="x")
            with pytest.raises(MemoryNotFound):
                service.invalidate(p, foreign, reason="cross partition attempt")
            with pytest.raises(MemoryNotFound):
                service.invalidate(p, mine, reason="cross partition supersede", superseded_by=foreign)
            with pytest.raises(MemoryNotFound):
                service.set_disabled(p, foreign, True)
            with pytest.raises(MemoryPolicyError):
                service.user_update(p, foreign, {"body": "x"})
            deleted = service.delete(p, foreign)
            assert deleted is False
            # A topic name private to another partition does not resolve here.
            other_only = next(t["name"] for t in service.list_topics(other) if t["name"] != "shared-name")
            with pytest.raises(MemoryPolicyError, match="unknown topic"):
                service.write(p, summary="Filing under a foreign topic must fail.", body="b",
                              topics=["shared-name", other_only])
    # Clearing one partition leaves every other untouched.
    target = PARTITIONS[0]
    assert service.delete_all(target) == 1
    for p in PARTITIONS[1:]:
        assert len(service.export(p)) == 1


def test_no_row_ever_references_another_partition(service, factory):
    from atlas.modules.chat_history.memory_models import (
        MemoryRecord,
        MemoryRevisionRecord,
        MemoryTopicMemberRecord,
        MemoryTopicRecord,
    )

    written = _populate(service)
    for p in PARTITIONS:
        service.edit(p, written[p]["id"], add_topics=[], summary="Updated secret codeword is still zebra.")
    with factory() as s:
        memories = {m.id: (m.user_email, m.classification) for m in s.query(MemoryRecord)}
        topics = {t.id: (t.user_email, t.classification) for t in s.query(MemoryTopicRecord)}
        for member in s.query(MemoryTopicMemberRecord):
            key = (member.user_email, member.classification)
            assert memories[member.memory_id] == key
            assert topics[member.topic_id] == key
        for rev in s.query(MemoryRevisionRecord):
            assert memories[rev.memory_id] == (rev.user_email, rev.classification)
            assert all(t in {"shared-name"} or t.startswith("only-") for t in json.loads(rev.topics_json))


# -- partition resolution ------------------------------------------------------


def _settings(compliance: bool):
    return SimpleNamespace(feature_compliance_levels_enabled=compliance)


def test_partition_without_compliance_is_single_bucket():
    p = resolve_partition("Alice@X.com ", "HIPAA", _settings(False))
    assert p == MemoryPartition("alice@x.com", UNCLASSIFIED)


def test_partition_requires_a_level_when_enforced():
    with pytest.raises(MemoryUnavailable, match="needs a compliance level"):
        resolve_partition("a@x.com", None, _settings(True))


def test_partition_canonicalizes_aliases_and_refuses_unknown_levels():
    from atlas.core.compliance import get_compliance_manager

    manager = get_compliance_manager()
    assert manager.levels, "package compliance-levels.json should define levels"
    assert resolve_partition("a@x.com", "SOC 2", _settings(True), manager).classification == "SOC2"
    with pytest.raises(MemoryUnavailable, match="not defined"):
        resolve_partition("a@x.com", "TopSecretish", _settings(True), manager)
    with pytest.raises(MemoryUnavailable, match="no compliance levels"):
        resolve_partition("a@x.com", "SOC2", _settings(True), SimpleNamespace(levels={}))


def test_partition_requires_a_user():
    with pytest.raises(MemoryUnavailable):
        resolve_partition("", None, _settings(False))
