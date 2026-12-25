"""REST API for the Memory tab (/api/memory) over a real DuckDB store.

Every request names one partition: the authenticated user at the validated
``classification``. With compliance levels enforced the level is required and
must be defined; a different level or another user's id reads as not found.
"""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.core.log_sanitizer import get_current_user
from atlas.modules.chat_history.database import reset_engine
from atlas.routes import memory_routes


@pytest.fixture(autouse=True)
def _clean_engine():
    reset_engine()
    yield
    reset_engine()


def _settings(compliance=True, memory=True, read_only=False):
    return SimpleNamespace(
        memory_effective=memory,
        feature_compliance_levels_enabled=compliance,
        memory_read_only=read_only,
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    from atlas.modules.chat_history import get_session_factory, init_database
    from atlas.modules.memory.memory_service import MemoryService

    init_database(f"duckdb:///{tmp_path / 'memory_routes.db'}")
    state = SimpleNamespace(settings=_settings(), user="alice@x.com")
    factory = SimpleNamespace(
        memory_service=MemoryService(get_session_factory()),
        chat_history_unavailable_reason=lambda: "Chat history is not enabled",
        get_config_manager=lambda: SimpleNamespace(app_settings=state.settings),
    )
    monkeypatch.setattr(memory_routes, "_factory", lambda: factory)
    app = FastAPI()
    app.include_router(memory_routes.router)
    app.dependency_overrides[get_current_user] = lambda: state.user
    state.client = TestClient(app)
    return state


def _topics(client, level):
    for name in ("ops-notes", "network-facts"):
        r = client.post(f"/api/memory/topics?classification={level}", json={
            "name": name,
            "description": f"Everything about {name} here.",
            "justification": "Needed for the route tests; nothing else fits here.",
        })
        assert r.status_code == 200, r.text


def _create(client, level, summary="The staging port is 8443 today."):
    r = client.post(f"/api/memory?classification={level}", json={
        "summary": summary, "body": "From the runbook.", "topics": ["ops-notes", "network-facts"],
    })
    assert r.status_code == 200, r.text
    return r.json()["memory"]


def test_feature_off_is_404(env):
    env.settings = _settings(memory=False)
    assert env.client.get("/api/memory?classification=Internal").status_code == 404


def test_level_is_required_and_validated_when_enforced(env):
    r = env.client.get("/api/memory")
    assert r.status_code == 409 and "compliance level" in r.json()["detail"]
    assert env.client.get("/api/memory?classification=Bogus").status_code == 409
    assert env.client.get("/api/memory?classification=Internal").status_code == 200


def test_crud_disable_retire_delete(env):
    c = env.client
    _topics(c, "Internal")
    m = _create(c, "Internal")
    assert c.get("/api/memory?classification=Internal").json()["results"][0]["id"] == m["id"]

    bad = c.patch(f"/api/memory/{m['id']}?classification=Internal",
                  json={"summary": "two. sentences here.", "expected_revision": 1})
    assert bad.status_code == 400 and "one" in bad.json()["detail"]
    # Without the revision it was read at, an edit could overwrite a newer one.
    blind = c.patch(f"/api/memory/{m['id']}?classification=Internal", json={"body": "Blind write."})
    assert blind.status_code == 422

    edited = c.patch(f"/api/memory/{m['id']}?classification=Internal",
                     json={"body": "Updated by the user.", "expected_revision": 1})
    assert edited.status_code == 200 and edited.json()["memory"]["revision"] == 2
    stale = c.patch(f"/api/memory/{m['id']}?classification=Internal",
                    json={"body": "Stale.", "expected_revision": 1})
    assert stale.status_code == 409

    disabled = c.post(f"/api/memory/{m['id']}/disable?classification=Internal").json()["memory"]
    assert disabled["disabled"] is True
    listed = c.get("/api/memory?classification=Internal").json()["results"]
    assert listed[0]["disabled"] is True  # still shown to the user
    c.post(f"/api/memory/{m['id']}/enable?classification=Internal")

    detail = c.get(f"/api/memory/{m['id']}?classification=Internal").json()["memory"]
    assert [h["actor"] for h in detail["history"]] == ["user", "user"]

    retired = c.post(f"/api/memory/{m['id']}/invalidate?classification=Internal",
                     json={"reason": "No longer true after the move."})
    assert retired.json()["memory"]["status"] == "invalidated"

    r = c.delete(f"/api/memory/{m['id']}?classification=Internal")
    assert r.status_code == 200
    assert c.get(f"/api/memory/{m['id']}?classification=Internal").status_code == 404


def test_levels_and_users_never_mix(env):
    c = env.client
    _topics(c, "Internal")
    _topics(c, "HIPAA")
    internal = _create(c, "Internal", "The Internal codeword is falcon.")
    hipaa = _create(c, "HIPAA", "The HIPAA codeword is heron.")

    assert [r["id"] for r in c.get("/api/memory?classification=Internal").json()["results"]] == [internal["id"]]
    assert c.get(f"/api/memory/{hipaa['id']}?classification=Internal").status_code == 404
    r = c.delete(f"/api/memory/{hipaa['id']}?classification=Internal")
    assert r.status_code == 404
    assert c.post(f"/api/memory/{hipaa['id']}/disable?classification=Internal").status_code == 404
    export = c.get("/api/memory/export?classification=HIPAA")
    assert export.status_code == 200
    assert "memories-hipaa.json" in export.headers["content-disposition"]
    assert [m["id"] for m in export.json()["memories"]] == [hipaa["id"]]
    # An alias resolves to the same partition.
    assert c.get("/api/memory?classification=SOC 2").json()["classification"] == "SOC2"

    env.user = "bob@x.com"
    assert c.get("/api/memory?classification=Internal").json()["results"] == []
    assert c.get(f"/api/memory/{internal['id']}?classification=Internal").status_code == 404
    assert c.get("/api/memory/topics?classification=Internal").json()["topics"] == []


def test_single_bucket_when_compliance_is_off(env):
    env.settings = _settings(compliance=False)
    c = env.client
    _topics(c, "Internal")
    m = _create(c, "HIPAA")  # the parameter is ignored: one bucket
    body = c.get("/api/memory").json()
    assert body["classification"] == "unclassified"
    assert [r["id"] for r in body["results"]] == [m["id"]]


def test_delete_all_requires_confirmation_and_stays_in_partition(env):
    c = env.client
    _topics(c, "Internal")
    _topics(c, "HIPAA")
    _create(c, "Internal")
    keep = _create(c, "HIPAA")
    r = c.delete("/api/memory?classification=Internal&confirm=yes")
    assert r.status_code == 400
    r = c.delete("/api/memory?classification=Internal&confirm=delete-all")
    assert r.json()["deleted"] == 1
    assert [r["id"] for r in c.get("/api/memory?classification=HIPAA").json()["results"]] == [keep["id"]]


def test_read_only_limits_the_assistant_not_the_owner(env):
    """MEMORY_READ_ONLY narrows the model's tools; the owner still manages memories."""
    env.settings = _settings(read_only=True)
    _topics(env.client, "Internal")
    _create(env.client, "Internal")
    assert env.client.get("/api/memory/status?classification=Internal").json()["read_only"] is True


def test_inactive_memories_hidden_when_the_tab_asks(env):
    """The tab sends include_invalidated/include_expired=false when unchecked."""
    _topics(env.client, "Internal")
    m = _create(env.client, "Internal")
    r = env.client.post(f"/api/memory/{m['id']}/invalidate?classification=Internal",
                        json={"reason": "No longer true after the move."})
    assert r.status_code == 200
    base = "/api/memory?classification=Internal"
    shown = env.client.get(base).json()["results"]
    hidden = env.client.get(base + "&include_invalidated=false&include_expired=false").json()["results"]
    assert [x["id"] for x in shown] == [m["id"]] and hidden == []


def test_export_streams_valid_json_and_never_passes_off_a_partial_file(env, monkeypatch):
    import json

    c = env.client
    empty = c.get("/api/memory/export?classification=Internal")
    assert empty.status_code == 200 and empty.headers["content-type"].startswith("application/json")
    assert empty.json()["memories"] == [] and empty.json()["classification"] == "Internal"

    _topics(c, "Internal")
    _create(c, "Internal", "The Internal codeword is falcon.")
    _create(c, "Internal", "The Internal fallback codeword is osprey.")
    service = memory_routes._factory().memory_service
    whole = service.memories.export(memory_routes.MemoryPartition("alice@x.com", "Internal"))
    monkeypatch.setattr(service.memories, "iter_export", lambda partition: _first_then_fail(whole))
    cut = c.get("/api/memory/export?classification=Internal")
    assert cut.status_code == 200
    assert f'"id": "{whole[0]["id"]}"' in cut.text and whole[1]["id"] not in cut.text
    with pytest.raises(json.JSONDecodeError):
        json.loads(cut.text)


def _first_then_fail(memories):
    yield memories[0]
    raise RuntimeError("database went away")


def _topic_names(client, level):
    response = client.get(f"/api/memory/topics?classification={level}")
    return [t["name"] for t in response.json()["topics"]]


def test_topic_delete_refuses_used_topics_and_stays_in_partition(env):
    c = env.client
    _topics(c, "Internal")
    _topics(c, "HIPAA")
    m = _create(c, "Internal")
    in_use = c.delete("/api/memory/topics/ops-notes?classification=Internal")
    assert in_use.status_code == 400 and "still has memories" in in_use.json()["detail"]
    removed_memory = c.delete(f"/api/memory/{m['id']}?classification=Internal")
    assert removed_memory.status_code == 200
    # Unused now: it goes, from this level only.
    removed_topic = c.delete("/api/memory/topics/ops-notes?classification=Internal")
    assert removed_topic.status_code == 200
    internal, hipaa = _topic_names(c, "Internal"), _topic_names(c, "HIPAA")
    assert internal == ["network-facts"]
    assert hipaa == ["network-facts", "ops-notes"]
    again = c.delete("/api/memory/topics/ops-notes?classification=Internal")
    assert again.status_code == 404
    # Another user's identical topic name is untouched too.
    env.user = "bob@x.com"
    other_user = c.delete("/api/memory/topics/network-facts?classification=Internal")
    assert other_user.status_code == 404
    env.user = "alice@x.com"
    after = _topic_names(c, "Internal")
    assert after == ["network-facts"]
