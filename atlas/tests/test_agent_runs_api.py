"""The agent-runs REST API for a trusted external service (issue #1105).

These pin the boundaries the issue cares about, end to end through HTTP:
only the master key opens the API (and nothing else stands in for it), a run
is admitted under the *target user's* access and keeps running after the
request returns, the API can only see and act on runs it started, approval-
mandatory tools are never waved through, and idempotent retries and
concurrent requests do not duplicate work.
"""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from atlas.application.chat.runs.context import clear_current_run
from atlas.application.chat.runs.external_runs import API_SOURCE, reset_idempotency_cache
from atlas.application.chat.runs.registry import RunStatus, get_run_registry, reset_run_registry
from atlas.core.agent_runs_paths import is_agent_runs_path
from atlas.domain.errors import ValidationError
from atlas.routes.agent_run_routes import get_factory
from atlas.routes.agent_run_routes import router as agent_run_router

KEY = "k" * 40
AUTH = {"Authorization": f"Bearer {KEY}"}
USER = "user@example.com"

WORKSPACE = {
    "id": "ws-1",
    "name": "Research",
    "config": {
        "selected_tools": ["math_add", "filesystem_read"],
        "selected_data_sources": [],
        "rag_enabled": False,
    },
}


class _Workspaces:
    """Scoped by user like the real WorkspaceRepository."""

    def __init__(self, owner=USER):
        self.owner = owner
        self.rows = [WORKSPACE]

    def get_workspace(self, workspace_id, user_email):
        if user_email != self.owner:
            return None
        return next((r for r in self.rows if r["id"] == workspace_id), None)

    def list_workspaces(self, user_email):
        return list(self.rows) if user_email == self.owner else []


class _ChatService:
    """Stands in for ChatService: records the turn, finishes on ``release``."""

    def __init__(self, connection, authorized=("math_add",), admission_error=None):
        self.connection = connection
        self.calls = []
        self.tool_authorization = SimpleNamespace(filter_authorized_tools=self._filter)
        self._authorized = list(authorized)
        self.agent_mode = SimpleNamespace(agent_loop_factory=SimpleNamespace(skip_approval=False))
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.admission_error = admission_error
        self.session_repository = SimpleNamespace(get=self._session)

    async def _filter(self, tools, user_email):
        return [t for t in tools if t in self._authorized]

    async def check_turn_admission(self, **kwargs):
        if self.admission_error:
            raise ValidationError(self.admission_error)

    async def _session(self, session_id):
        return SimpleNamespace(
            history=SimpleNamespace(
                messages=[
                    SimpleNamespace(role=SimpleNamespace(value="user"), content="go", metadata={}),
                    SimpleNamespace(
                        role=SimpleNamespace(value="assistant"), content="the answer", metadata={}
                    ),
                ]
            )
        )

    async def handle_chat_message(self, **kwargs):
        self.calls.append(kwargs)
        self.started.set()
        await self.release.wait()


def _settings(**overrides):
    base = dict(
        feature_agent_runs_api_enabled=True,
        agent_runs_api_key=KEY,
        feature_chat_history_enabled=True,
        feature_agent_mode_available=True,
        atlas_launch_max_depth=2,
        atlas_launch_max_children_per_run=2,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class _Factory:
    def __init__(self, settings=None, service_kwargs=None):
        self.settings = settings or _settings()
        self.workspace_repository = _Workspaces()
        self.conversation_repository = object()
        self.models = {"gpt-4o": SimpleNamespace(groups=None)}
        self.service_kwargs = service_kwargs or {}
        self.services = []

    def get_config_manager(self):
        return SimpleNamespace(
            app_settings=self.settings, llm_config=SimpleNamespace(models=self.models)
        )

    def create_chat_service(self, connection=None):
        service = _ChatService(connection, **self.service_kwargs)
        self.services.append(service)
        return service

    def release_all(self):
        for service in self.services:
            service.release.set()


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    reset_run_registry()
    reset_idempotency_cache()
    clear_current_run()
    # No tool is approval-mandatory unless a test says so.
    monkeypatch.setattr(
        "atlas.application.chat.utilities.tool_executor.requires_approval",
        lambda name, cfg: (True, True, False),
    )
    yield
    reset_run_registry()
    reset_idempotency_cache()


@pytest.fixture
def factory():
    f = _Factory()
    yield f
    f.release_all()


def _app(factory):
    app = FastAPI()
    app.include_router(agent_run_router)
    app.dependency_overrides[get_factory] = lambda: factory
    return app


def _client(factory):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(factory)), base_url="http://t")


LAUNCH = {"user": USER, "workspace": "Research", "model": "gpt-4o", "message": "Summarize the build"}


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


async def test_the_api_does_not_exist_when_disabled():
    factory = _Factory(settings=_settings(feature_agent_runs_api_enabled=False))
    async with _client(factory) as client:
        response = await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)
    assert response.status_code == 404
    assert factory.services == []


@pytest.mark.parametrize("key", [None, "", "short-key"])
async def test_enabled_without_a_strong_key_fails_closed(key):
    factory = _Factory(settings=_settings(agent_runs_api_key=key))
    async with _client(factory) as client:
        response = await client.post(
            "/api/agent-runs", json=LAUNCH, headers={"Authorization": f"Bearer {key or ''}"}
        )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "not_configured"
    assert factory.services == []


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-key-wrong-key-wrong-key-wrong"},
        {"Authorization": KEY},
        {"Authorization": f"Basic {KEY}"},
        {"X-User-Email": USER},
    ],
)
async def test_every_route_requires_the_key(factory, headers):
    async with _client(factory) as client:
        for method, path in [
            ("POST", "/api/agent-runs"),
            ("GET", "/api/agent-runs"),
            ("GET", f"/api/agent-runs/options?user={USER}"),
            ("GET", "/api/agent-runs/some-run"),
            ("POST", "/api/agent-runs/some-run/follow-up"),
            ("POST", "/api/agent-runs/some-run/cancel"),
        ]:
            response = await client.request(method, path, json=LAUNCH, headers=headers)
            assert response.status_code == 401, path
            assert response.headers["www-authenticate"] == "Bearer"
    assert factory.services == []


def test_agent_runs_path_matching_is_exact_on_the_prefix():
    assert is_agent_runs_path("/api/agent-runs")
    assert is_agent_runs_path("/api/agent-runs/abc/cancel")
    assert not is_agent_runs_path("/api/agent-runsx")
    assert not is_agent_runs_path("/api/conversations")


async def test_browser_auth_cannot_reach_the_api_and_the_proxy_secret_does_not_gate_it(factory):
    """Through the real AuthMiddleware: identity headers are not a credential here."""
    from atlas.core.middleware import AuthMiddleware

    app = _app(factory)
    app.add_middleware(
        AuthMiddleware,
        debug_mode=False,
        proxy_secret_enabled=True,
        proxy_secret="proxy-secret",
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        browser = await client.get(
            "/api/agent-runs",
            headers={"X-User-Email": USER, "X-Proxy-Secret": "proxy-secret"},
        )
        service = await client.get("/api/agent-runs", headers=AUTH)
    assert browser.status_code == 401
    assert service.status_code == 200


# ---------------------------------------------------------------------------
# Launch
# ---------------------------------------------------------------------------


async def test_launch_returns_a_handle_and_the_run_outlives_the_request(factory):
    async with _client(factory) as client:
        response = await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)
        assert response.status_code == 202
        handle = response.json()
        assert response.headers["location"] == handle["status_url"]
        assert handle["status_url"] == f"/api/agent-runs/{handle['run_id']}"
        assert handle["user"] == USER
        assert handle["workspace"] == "Research"
        assert handle["tools"] == ["math_add"]  # re-filtered through the user's ACLs

        await factory.services[0].started.wait()
        record = get_run_registry().get(handle["run_id"])
        assert record.status is RunStatus.RUNNING
        # A root run: top-level in the user's history, no parent lineage.
        assert record.depth == 0
        assert record.parent_run_id is None
        assert record.parent_conversation_id is None
        call = factory.services[0].calls[0]
        assert call["user_email"] == USER
        assert call["content"] == "Summarize the build"
        assert call["incognito"] is False
        assert call["agent_mode"] is True
        assert call["conversation_id"] == handle["conversation_id"]
        # The turn is told how it was launched, so the conversation's first
        # save records it for the history sidebar (issue #1187).
        assert call["launch_origin"] == "agent_runs_api"
        assert call["parent_conversation_id"] is None
        assert record.to_public_dict()["launch_origin"] == "agent_runs_api"
        assert factory.services[0].agent_mode.agent_loop_factory.skip_approval is True

        factory.release_all()
        await _settle()
        status = (await client.get(handle["status_url"], headers=AUTH)).json()
    assert status["status"] == "completed"
    assert status["result"] == "the answer"
    assert status["result_status"] == "available"


@pytest.mark.parametrize(
    "overrides, status, code",
    [
        ({"workspace": "Nope"}, 404, "workspace_not_found"),
        ({"user": "someone-else@example.com"}, 404, "workspace_not_found"),
        ({"model": "secret-model"}, 422, "model_not_available"),
        ({"message": "x" * 20001}, 400, "invalid_request"),
    ],
)
async def test_invalid_launches_are_refused_with_structured_errors(factory, overrides, status, code):
    async with _client(factory) as client:
        response = await client.post("/api/agent-runs", json={**LAUNCH, **overrides}, headers=AUTH)
    assert response.status_code == status
    assert response.json()["detail"]["code"] == code
    assert get_run_registry().all_records() == []


async def test_model_refusal_is_worded_for_the_api_caller(factory):
    async with _client(factory) as client:
        response = await client.post(
            "/api/agent-runs", json={**LAUNCH, "model": "secret-model"}, headers=AUTH
        )
    message = response.json()["detail"]["message"]
    assert "/api/agent-runs/options" in message
    assert "conversation" not in message


async def test_another_users_workspace_is_not_found_rather_than_forbidden(factory):
    """Impersonating the wrong user reveals nothing about the right one's workspaces."""
    async with _client(factory) as client:
        response = await client.post(
            "/api/agent-runs", json={**LAUNCH, "user": "other@example.com", "workspace": "ws-1"},
            headers=AUTH,
        )
    assert response.status_code == 404
    assert "Research" not in response.text


async def test_a_workspace_with_no_tools_the_user_may_use_is_refused():
    factory = _Factory(service_kwargs={"authorized": ()})
    async with _client(factory) as client:
        response = await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "no_authorized_tools"


async def test_any_target_user_domain_is_launched_without_a_domain_gate():
    # The email domain whitelist was removed (#1331): the target user's email
    # domain alone neither admits nor refuses a run, even with the obsolete
    # flag still present in the settings. The service key and the user's own
    # ACLs remain the controls.
    outsider = "someone@elsewhere.org"
    factory = _Factory(settings=_settings(feature_domain_whitelist_enabled=True))
    factory.workspace_repository = _Workspaces(owner=outsider)
    async with _client(factory) as client:
        options = await client.get(f"/api/agent-runs/options?user={outsider}", headers=AUTH)
        launched = await client.post("/api/agent-runs", json={**LAUNCH, "user": outsider}, headers=AUTH)
        unauthenticated = await client.post("/api/agent-runs", json={**LAUNCH, "user": outsider})
    factory.release_all()
    assert options.status_code == 200
    assert [w["name"] for w in options.json()["workspaces"]] == ["Research"]
    assert launched.status_code == 202
    assert launched.json()["user"] == outsider
    assert unauthenticated.status_code == 401


def test_user_not_allowed_is_no_longer_a_refusal_code():
    from atlas.routes import agent_run_routes

    assert "user_not_allowed" not in agent_run_routes._STATUS_FOR_CODE


async def test_missing_persistence_is_refused(factory):
    factory.conversation_repository = None
    async with _client(factory) as client:
        response = await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "persistence_unavailable"


async def test_a_classification_mismatch_is_refused_before_admission():
    factory = _Factory(service_kwargs={"admission_error": "Not approved for SECRET data: gpt-4o."})
    async with _client(factory) as client:
        response = await client.post(
            "/api/agent-runs", json={**LAUNCH, "compliance_level": "SECRET"}, headers=AUTH
        )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "classification_refused"
    assert get_run_registry().all_records() == []


async def test_the_compliance_level_travels_with_the_run(factory):
    async with _client(factory) as client:
        response = await client.post(
            "/api/agent-runs", json={**LAUNCH, "compliance_level": "Internal"}, headers=AUTH
        )
    assert response.json()["compliance_level"] == "Internal"
    await factory.services[0].started.wait()
    assert factory.services[0].calls[0]["compliance_level"] == "Internal"


async def test_the_handle_names_tools_that_could_not_be_reached(factory, monkeypatch):
    create = factory.create_chat_service

    def _create(connection=None):
        service = create(connection=connection)
        service.tool_authorization.tool_manager = SimpleNamespace(
            get_tools_schema=lambda tools, user_email: []
        )
        return service

    monkeypatch.setattr(factory, "create_chat_service", _create)
    async with _client(factory) as client:
        response = await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)
    assert response.status_code == 202
    assert response.json()["tools_unavailable"] == response.json()["tools"] == ["math_add"]


async def test_approval_mandatory_tools_are_refused_unless_pausing_is_allowed(factory, monkeypatch):
    monkeypatch.setattr(
        "atlas.application.chat.utilities.tool_executor.requires_approval",
        lambda name, cfg: (True, True, True),
    )
    async with _client(factory) as client:
        refused = await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "approval_required"
        assert "math_add" in refused.json()["detail"]["message"]
        assert get_run_registry().all_records() == []

        paused = await client.post(
            "/api/agent-runs", json={**LAUNCH, "allow_approval_pause": True}, headers=AUTH
        )
    assert paused.status_code == 202
    assert paused.json()["tools_needing_approval"] == ["math_add"]
    # The mandatory tool is never auto-approved: the executor keeps it on the
    # gate even though the run is pre-approved (see test_child_approval_scope.py).
    assert factory.services[-1].agent_mode.agent_loop_factory.skip_approval is True


async def test_the_per_user_concurrency_cap_applies(factory):
    get_run_registry().set_max_concurrent_runs_per_user(1)
    async with _client(factory) as client:
        first = await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)
        second = await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)
    assert first.status_code == 202
    assert second.status_code == 429
    assert second.json()["detail"]["code"] == "concurrency_limit"


async def test_concurrent_launches_cannot_overrun_the_cap(factory):
    get_run_registry().set_max_concurrent_runs_per_user(2)
    async with _client(factory) as client:
        responses = await asyncio.gather(
            *[client.post("/api/agent-runs", json=LAUNCH, headers=AUTH) for _ in range(5)]
        )
    codes = sorted(r.status_code for r in responses)
    assert codes == [202, 202, 429, 429, 429]
    assert len(get_run_registry().active_for_user(USER)) == 2


async def test_a_coordinator_outage_fails_closed_with_503(factory):
    """Redis unreachable: refused as ``unavailable``, never run untracked (#1128)."""
    from atlas.application.chat.runs.coordination import (
        InProcessRunCoordinator,
        RunCoordinationUnavailableError,
        set_run_coordinator,
    )

    class _Down(InProcessRunCoordinator):
        async def claim(self, **_kwargs):
            raise RunCoordinationUnavailableError("ConnectionError")

    set_run_coordinator(_Down())
    try:
        async with _client(factory) as client:
            response = await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)
    finally:
        set_run_coordinator(None)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "unavailable"
    assert get_run_registry().records_for_user(USER) == []


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


async def test_an_idempotent_retry_returns_the_original_run(factory):
    body = {**LAUNCH, "idempotency_key": "build-42"}
    async with _client(factory) as client:
        first = await client.post("/api/agent-runs", json=body, headers=AUTH)
        retry = await client.post("/api/agent-runs", json=body, headers=AUTH)
        conflict = await client.post(
            "/api/agent-runs", json={**body, "message": "something else"}, headers=AUTH
        )
    assert first.status_code == 202
    assert retry.status_code == 200
    assert retry.json()["run_id"] == first.json()["run_id"]
    assert retry.json()["idempotent_replay"] is True
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "idempotency_conflict"
    assert len(get_run_registry().all_records()) == 1


async def test_concurrent_requests_with_one_key_launch_once(factory):
    body = {**LAUNCH, "idempotency_key": "build-43"}
    async with _client(factory) as client:
        responses = await asyncio.gather(
            *[client.post("/api/agent-runs", json=body, headers=AUTH) for _ in range(4)]
        )
    assert len(get_run_registry().all_records()) == 1
    assert [r.status_code for r in responses].count(202) == 1
    for r in responses:
        assert r.status_code in (200, 202, 409)


async def test_a_refused_launch_does_not_burn_its_idempotency_key(factory):
    body = {**LAUNCH, "idempotency_key": "build-44"}
    async with _client(factory) as client:
        factory.conversation_repository = None
        refused = await client.post("/api/agent-runs", json=body, headers=AUTH)
        factory.conversation_repository = object()
        retried = await client.post("/api/agent-runs", json=body, headers=AUTH)
    assert refused.status_code == 503
    assert retried.status_code == 202


@pytest.fixture
def shared_store():
    """Bind the Redis idempotency store, as the app factory does with Redis."""
    import fakeredis

    from atlas.application.chat.runs.idempotency import set_idempotency_store
    from atlas.infrastructure.redis import RedisClientManager, RedisSettings
    from atlas.infrastructure.redis.idempotency_store import RedisIdempotencyStore

    manager = RedisClientManager(
        RedisSettings(url="redis://fake/0"), client=fakeredis.FakeAsyncRedis()
    )
    store = RedisIdempotencyStore(manager)
    set_idempotency_store(store)
    yield store
    set_idempotency_store(None)


async def test_shared_store_replays_on_another_replica(factory, shared_store):
    body = {**LAUNCH, "idempotency_key": "xrep-1"}
    async with _client(factory) as client:
        first = await client.post("/api/agent-runs", json=body, headers=AUTH)
        # Another replica has no local record of the run.
        reset_run_registry()
        retry = await client.post("/api/agent-runs", json=body, headers=AUTH)
        conflict = await client.post(
            "/api/agent-runs", json={**body, "message": "other"}, headers=AUTH
        )
    assert first.status_code == 202
    assert retry.status_code == 200
    assert retry.json()["run_id"] == first.json()["run_id"]
    assert retry.json()["conversation_id"] == first.json()["conversation_id"]
    assert retry.json()["idempotent_replay"] is True
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "idempotency_conflict"
    assert len(get_run_registry().all_records()) == 0  # no second run here


async def test_a_slow_admission_keeps_its_reservation_alive(factory, shared_store, monkeypatch):
    """The key must not lapse while the first request is still admitting."""
    module = "atlas.application.chat.runs.external_runs"
    monkeypatch.setattr(f"{module}.IDEMPOTENCY_RENEW_INTERVAL_SECONDS", 0.01)
    renewals = []
    original = shared_store.renew

    async def counting_renew(slot):
        renewals.append(slot.key)
        return await original(slot)

    shared_store.renew = counting_renew
    started = asyncio.Event()
    gate = asyncio.Event()

    async def slow_resolve(config_manager, model, user_email):
        started.set()
        await gate.wait()

    monkeypatch.setattr(f"{module}._resolve_api_model", slow_resolve)
    body = {**LAUNCH, "idempotency_key": "slow-1"}
    async with _client(factory) as client:
        first = asyncio.ensure_future(client.post("/api/agent-runs", json=body, headers=AUTH))
        await started.wait()
        await asyncio.sleep(0.1)
        gate.set()
        response = await first
    assert response.status_code == 202
    assert len(renewals) >= 2


async def test_a_failed_handle_write_is_retried_so_the_key_still_replays(
    factory, shared_store, monkeypatch
):
    module = "atlas.application.chat.runs.external_runs"
    monkeypatch.setattr(f"{module}.IDEMPOTENCY_COMPLETE_RETRY_SECONDS", 0.01)
    original = shared_store.complete
    attempts = []

    async def flaky_complete(slot, handle):
        attempts.append(1)
        if len(attempts) <= 2:
            return False  # Redis blip right after the run was admitted
        return await original(slot, handle)

    shared_store.complete = flaky_complete
    body = {**LAUNCH, "idempotency_key": "blip-1"}
    async with _client(factory) as client:
        first = await client.post("/api/agent-runs", json=body, headers=AUTH)
        await asyncio.sleep(0.2)
        reset_run_registry()  # another replica
        retry = await client.post("/api/agent-runs", json=body, headers=AUTH)
    assert first.status_code == 202
    assert len(attempts) == 3
    assert retry.status_code == 200
    assert retry.json()["run_id"] == first.json()["run_id"]


async def _stalled_admission(factory, monkeypatch, renew):
    """POST a keyed launch whose admission stalls while ``renew`` runs."""
    module = "atlas.application.chat.runs.external_runs"
    monkeypatch.setattr(f"{module}.IDEMPOTENCY_RENEW_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(f"{module}.IDEMPOTENCY_PENDING_TTL_SECONDS", 0.05)
    started = asyncio.Event()

    async def stalled_resolve(config_manager, model, user_email):
        started.set()
        await asyncio.sleep(5)

    monkeypatch.setattr(f"{module}._resolve_api_model", stalled_resolve)
    body = {**LAUNCH, "idempotency_key": "lost-1"}
    async with _client(factory) as client:
        return await asyncio.wait_for(
            client.post("/api/agent-runs", json=body, headers=AUTH), timeout=3
        )


async def test_a_lost_reservation_aborts_the_launch_before_admission(
    factory, shared_store, monkeypatch
):
    async def lost(slot):
        return False  # another request holds the key now

    shared_store.renew = lost
    response = await _stalled_admission(factory, monkeypatch, lost)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "unavailable"
    assert len(get_run_registry().all_records()) == 0


async def test_renewal_failing_past_the_pending_ttl_aborts_the_launch(
    factory, shared_store, monkeypatch
):
    async def unreachable(slot):
        return None  # Redis cannot be reached

    shared_store.renew = unreachable
    response = await _stalled_admission(factory, monkeypatch, unreachable)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "unavailable"
    assert len(get_run_registry().all_records()) == 0


async def test_a_renewal_that_hangs_cannot_outlive_the_reservation(
    factory, shared_store, monkeypatch
):
    async def hangs(slot):
        await asyncio.sleep(30)  # Redis accepts the call and never answers

    shared_store.renew = hangs
    response = await _stalled_admission(factory, monkeypatch, hangs)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "unavailable"
    assert len(get_run_registry().all_records()) == 0


async def test_a_reservation_that_expired_during_reserve_aborts_the_launch(
    factory, shared_store, monkeypatch
):
    """The expiry clock starts before the reserve call, not after it returns."""
    original_reserve = shared_store.reserve

    async def slow_reserve(*args, **kwargs):
        result = await original_reserve(*args, **kwargs)
        await asyncio.sleep(0.2)  # the answer arrives after the pending TTL
        return result

    shared_store.reserve = slow_reserve

    async def unreachable(slot):
        return None

    shared_store.renew = unreachable
    response = await _stalled_admission(factory, monkeypatch, unreachable)
    assert response.status_code == 503
    assert len(get_run_registry().all_records()) == 0


async def test_a_run_admitted_just_before_the_loss_is_cancelled(
    factory, shared_store, monkeypatch
):
    module = "atlas.application.chat.runs.external_runs"
    monkeypatch.setattr(f"{module}.IDEMPOTENCY_RENEW_INTERVAL_SECONDS", 0.01)

    async def lost(slot):
        return False

    shared_store.renew = lost

    async def slow_publish(run_id):
        await asyncio.sleep(5)  # the run exists; the key is lost meanwhile

    monkeypatch.setattr(f"{module}.publish_run_now", slow_publish)
    body = {**LAUNCH, "idempotency_key": "lost-2"}
    async with _client(factory) as client:
        response = await asyncio.wait_for(
            client.post("/api/agent-runs", json=body, headers=AUTH), timeout=3
        )
        retry_slot, _ = await shared_store.reserve(USER, "lost-2", "other-fingerprint")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "unavailable"
    records = get_run_registry().all_records()
    assert all(record.status is RunStatus.CANCELLED for record in records)
    assert retry_slot is not None  # the lapsed key was released, not left holding a handle


async def test_losing_the_reservation_is_recorded_as_a_coordination_event(
    factory, shared_store, monkeypatch
):
    from atlas.core.coordination_metrics import coordination_metrics

    async def lost(slot):
        return False

    shared_store.renew = lost
    before = coordination_metrics().counter(
        "atlas_coordination_events_total", event="idempotency_reservation_lost"
    )
    response = await _stalled_admission(factory, monkeypatch, lost)
    assert response.status_code == 503
    assert (
        coordination_metrics().counter(
            "atlas_coordination_events_total", event="idempotency_reservation_lost"
        )
        == before + 1
    )


async def test_follow_up_replay_is_unavailable_when_the_shared_record_is_unreadable(
    factory, shared_store
):
    from types import SimpleNamespace as NS

    from atlas.application.chat.runs.leases import set_lease_guard

    async def broken(run_id):
        raise RuntimeError("redis down")

    set_lease_guard(NS(read_record=broken))
    try:
        async with _client(factory) as client:
            response = await client.post(
                "/api/agent-runs/not-here/follow-up",
                json={"message": "hi", "idempotency_key": "unread-1"},
                headers=AUTH,
            )
    finally:
        set_lease_guard(None)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "unavailable"


async def _deferred_retry(factory, shared_store, monkeypatch, key, answers):
    module = "atlas.application.chat.runs.external_runs"
    monkeypatch.setattr(f"{module}.IDEMPOTENCY_COMPLETE_RETRY_SECONDS", 0.01)
    attempts = []

    async def scripted(slot, handle):
        attempts.append(1)
        return answers[min(len(attempts) - 1, len(answers) - 1)]

    async def gone(slot):
        return False  # the reservation is no longer there

    shared_store.complete = scripted
    shared_store.renew = gone
    body = {**LAUNCH, "idempotency_key": key}
    async with _client(factory) as client:
        response = await client.post("/api/agent-runs", json=body, headers=AUTH)
        await asyncio.sleep(0.3)
    return response, attempts


async def test_an_expired_key_is_retaken_by_the_handle_retry(
    factory, shared_store, monkeypatch
):
    response, attempts = await _deferred_retry(
        factory, shared_store, monkeypatch, "expired-1", [False, True]
    )
    assert response.status_code == 202
    assert len(attempts) == 2  # renew said gone, complete re-took the key
    records = get_run_registry().all_records()
    assert len(records) == 1 and records[0].status is not RunStatus.CANCELLED


async def test_a_taken_key_cancels_the_run_in_the_handle_retry(
    factory, shared_store, monkeypatch
):
    response, attempts = await _deferred_retry(
        factory, shared_store, monkeypatch, "taken-2", [False, None]
    )
    assert response.status_code == 202
    assert len(attempts) == 2
    records = get_run_registry().all_records()
    assert len(records) == 1 and records[0].status is RunStatus.CANCELLED


async def test_the_reservation_stays_renewed_through_a_stalled_handle_write(
    factory, shared_store, monkeypatch
):
    module = "atlas.application.chat.runs.external_runs"
    monkeypatch.setattr(f"{module}.IDEMPOTENCY_RENEW_INTERVAL_SECONDS", 0.01)
    renewals = []
    original_renew = shared_store.renew
    original_complete = shared_store.complete

    async def counting_renew(slot):
        renewals.append(1)
        return await original_renew(slot)

    async def stalled_complete(slot, handle):
        before = len(renewals)
        await asyncio.sleep(0.15)  # the write hangs; the key must stay protected
        assert len(renewals) > before
        return await original_complete(slot, handle)

    shared_store.renew = counting_renew
    shared_store.complete = stalled_complete
    body = {**LAUNCH, "idempotency_key": "write-1"}
    async with _client(factory) as client:
        response = await client.post("/api/agent-runs", json=body, headers=AUTH)
        retry = await client.post("/api/agent-runs", json=body, headers=AUTH)
    assert response.status_code == 202
    assert retry.status_code == 200 and retry.json()["run_id"] == response.json()["run_id"]


async def test_a_loss_during_the_handle_write_does_not_cancel_the_finishing_request(
    factory, shared_store, monkeypatch
):
    module = "atlas.application.chat.runs.external_runs"
    monkeypatch.setattr(f"{module}.IDEMPOTENCY_RENEW_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(f"{module}.IDEMPOTENCY_COMPLETE_RETRY_SECONDS", 0.01)
    original_complete = shared_store.complete

    async def lost(slot):
        return False

    async def slow_complete(slot, handle):
        await asyncio.sleep(0.1)  # renewal reports the key lost meanwhile
        return await original_complete(slot, handle)

    shared_store.renew = lost
    shared_store.complete = slow_complete
    body = {**LAUNCH, "idempotency_key": "write-2"}
    async with _client(factory) as client:
        response = await client.post("/api/agent-runs", json=body, headers=AUTH)
    assert response.status_code == 202
    assert len(get_run_registry().all_records()) == 1


async def test_a_refused_final_handle_write_cancels_the_run_and_answers_503(
    factory, shared_store
):
    async def taken(slot, handle):
        return None  # another request owns the key now

    shared_store.complete = taken
    body = {**LAUNCH, "idempotency_key": "taken-1"}
    async with _client(factory) as client:
        response = await client.post("/api/agent-runs", json=body, headers=AUTH)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "unavailable"
    records = get_run_registry().all_records()
    assert len(records) == 1 and records[0].status is RunStatus.CANCELLED


async def test_a_completed_key_is_not_reported_lost_by_a_racing_renewal(
    factory, shared_store, monkeypatch
):
    from atlas.core.coordination_metrics import coordination_metrics

    module = "atlas.application.chat.runs.external_runs"
    monkeypatch.setattr(f"{module}.IDEMPOTENCY_RENEW_INTERVAL_SECONDS", 0.01)
    original_complete = shared_store.complete

    async def complete_then_linger(slot, handle):
        result = await original_complete(slot, handle)
        await asyncio.sleep(0.1)  # renewals keep running against the completed key
        return result

    shared_store.complete = complete_then_linger
    counter = ("atlas_coordination_events_total",)
    before = coordination_metrics().counter(*counter, event="idempotency_reservation_lost")
    body = {**LAUNCH, "idempotency_key": "race-done"}
    async with _client(factory) as client:
        response = await client.post("/api/agent-runs", json=body, headers=AUTH)
    assert response.status_code == 202
    assert coordination_metrics().counter(*counter, event="idempotency_reservation_lost") == before


async def test_follow_up_replay_names_a_sibling_run_on_another_replica(
    factory, shared_store
):
    from types import SimpleNamespace as NS

    from atlas.application.chat.runs.leases import set_lease_guard

    async with _client(factory) as client:
        first = (await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)).json()
        factory.release_all()
        await _settle()
        get_run_registry().get(first["run_id"]).status = RunStatus.COMPLETED
        body = {"message": "Again", "idempotency_key": "sib-1"}
        follow = await client.post(
            f"/api/agent-runs/{first['run_id']}/follow-up", json=body, headers=AUTH
        )
        assert follow.status_code == 202
        second_id = follow.json()["run_id"]
        reset_run_registry()  # another replica: no local runs

        async def read_record(run_id):
            return {
                "run_id": run_id,
                "source": API_SOURCE,
                "conversation_id": first["conversation_id"],
                "status": "running",
            }

        set_lease_guard(NS(read_record=read_record))
        try:
            retry = await client.post(
                f"/api/agent-runs/{second_id}/follow-up", json=body, headers=AUTH
            )
        finally:
            set_lease_guard(None)
    assert retry.status_code == 200
    assert retry.json()["run_id"] == second_id


async def test_shared_store_concurrent_requests_launch_once(factory, shared_store):
    body = {**LAUNCH, "idempotency_key": "xrep-2"}
    async with _client(factory) as client:
        responses = await asyncio.gather(
            *[client.post("/api/agent-runs", json=body, headers=AUTH) for _ in range(4)]
        )
    assert len(get_run_registry().all_records()) == 1
    assert [r.status_code for r in responses].count(202) == 1


async def test_shared_store_failed_launch_releases_the_key(factory, shared_store, monkeypatch):
    """The launch fails after the key is reserved; the key must be free again."""
    from atlas.application.chat.runs.external_runs import _resolve_api_model as real_resolve
    from atlas.application.chat.runs.launcher import LaunchRefused

    reserved = []
    original_reserve = shared_store.reserve

    async def spying_reserve(*args, **kwargs):
        result = await original_reserve(*args, **kwargs)
        reserved.append(result[0] is not None)
        return result

    shared_store.reserve = spying_reserve
    calls = []

    async def fails_once(config_manager, model, user_email):
        calls.append(1)
        if len(calls) == 1:
            raise LaunchRefused("model gone", code="model_not_available")
        await real_resolve(config_manager, model, user_email)

    monkeypatch.setattr("atlas.application.chat.runs.external_runs._resolve_api_model", fails_once)
    body = {**LAUNCH, "idempotency_key": "xrep-3"}
    async with _client(factory) as client:
        refused = await client.post("/api/agent-runs", json=body, headers=AUTH)
        retried = await client.post("/api/agent-runs", json=body, headers=AUTH)
    assert reserved == [True, True]  # the failure came after a granted reservation
    assert refused.status_code == 422
    assert retried.status_code == 202


async def test_shared_store_outage_refuses_keyed_requests_only(factory, shared_store):
    from redis.exceptions import ConnectionError as RedisConnectionError

    async def down(*args, **kwargs):
        raise RedisConnectionError("down")

    shared_store._reserve = down
    async with _client(factory) as client:
        keyed = await client.post(
            "/api/agent-runs", json={**LAUNCH, "idempotency_key": "xrep-4"}, headers=AUTH
        )
        unkeyed = await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)
    assert keyed.status_code == 503
    assert keyed.json()["detail"]["code"] == "unavailable"
    assert unkeyed.status_code == 202
    assert len(get_run_registry().all_records()) == 1


async def test_shared_store_follow_up_replays_on_another_replica(factory, shared_store):
    async with _client(factory) as client:
        launched = (await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)).json()
        record = get_run_registry().get(launched["run_id"])
        factory.release_all()
        await _settle()
        record.status = RunStatus.COMPLETED
        body = {"message": "Again", "idempotency_key": "xrep-5"}
        first = await client.post(
            f"/api/agent-runs/{launched['run_id']}/follow-up", json=body, headers=AUTH
        )
        reset_run_registry()
        retry = await client.post(
            f"/api/agent-runs/{launched['run_id']}/follow-up", json=body, headers=AUTH
        )
    assert first.status_code == 202
    assert retry.status_code == 200
    assert retry.json()["run_id"] == first.json()["run_id"]


# ---------------------------------------------------------------------------
# Observation and scoping
# ---------------------------------------------------------------------------


async def test_runs_the_api_did_not_start_are_invisible_to_it(factory):
    ui_run = get_run_registry().start(conversation_id="ui-conv", user_email=USER)
    async with _client(factory) as client:
        for method, path in [
            ("GET", f"/api/agent-runs/{ui_run.run_id}"),
            ("POST", f"/api/agent-runs/{ui_run.run_id}/cancel"),
            ("POST", f"/api/agent-runs/{ui_run.run_id}/follow-up"),
        ]:
            response = await client.request(method, path, json={"message": "hi"}, headers=AUTH)
            assert response.status_code == 404, path
            assert response.json()["detail"]["code"] == "run_not_found"
        listing = (await client.get("/api/agent-runs", headers=AUTH)).json()
    assert listing["runs"] == []
    assert get_run_registry().get(ui_run.run_id).status is not RunStatus.CANCELLED


async def test_listing_filters_by_user(factory):
    factory.workspace_repository.owner = USER
    async with _client(factory) as client:
        launched = (await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)).json()
        mine = (await client.get(f"/api/agent-runs?user={USER}", headers=AUTH)).json()
        theirs = (await client.get("/api/agent-runs?user=other@example.com", headers=AUTH)).json()
    assert [r["run_id"] for r in mine["runs"]] == [launched["run_id"]]
    assert theirs["runs"] == []


async def test_options_lists_the_users_workspaces_and_models(factory):
    async with _client(factory) as client:
        response = await client.get(f"/api/agent-runs/options?user={USER}", headers=AUTH)
        other = await client.get("/api/agent-runs/options?user=other@example.com", headers=AUTH)
    assert response.json() == {
        "workspaces": [{"id": "ws-1", "name": "Research"}],
        "models": [{"id": None, "name": "gpt-4o"}],
    }
    assert other.json()["workspaces"] == []


async def test_cancel_stops_the_run(factory):
    async with _client(factory) as client:
        handle = (await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)).json()
        await factory.services[0].started.wait()
        response = await client.post(f"/api/agent-runs/{handle['run_id']}/cancel", headers=AUTH)
        again = await client.post(f"/api/agent-runs/{handle['run_id']}/cancel", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    assert response.json()["cancelled"] is True
    assert again.json()["cancelled"] is False


async def test_cancel_by_the_launch_id_stops_the_live_follow_up(factory):
    async with _client(factory) as client:
        first = await _completed_launch(client, factory)
        follow_up = (
            await client.post(
                f"/api/agent-runs/{first['run_id']}/follow-up",
                json={"message": "more"},
                headers=AUTH,
            )
        ).json()
        await factory.services[-1].started.wait()
        response = await client.post(f"/api/agent-runs/{first['run_id']}/cancel", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["run_id"] == follow_up["run_id"]
    assert response.json()["cancelled"] is True
    assert get_run_registry().get(follow_up["run_id"]).status is RunStatus.CANCELLED
    assert get_run_registry().get(first["run_id"]).status is RunStatus.COMPLETED


async def test_cancel_by_a_finished_launch_id_also_stops_its_sub_conversations(factory):
    """With a live follow-up too: the launch's own children are not skipped."""
    async with _client(factory) as client:
        first = await _completed_launch(client, factory)
        child = get_run_registry().start(
            conversation_id="child-conv",
            user_email=USER,
            parent_run_id=first["run_id"],
            parent_conversation_id=first["conversation_id"],
            depth=1,
        )
        follow_up = (
            await client.post(
                f"/api/agent-runs/{first['run_id']}/follow-up",
                json={"message": "more"},
                headers=AUTH,
            )
        ).json()
        await factory.services[-1].started.wait()
        response = await client.post(f"/api/agent-runs/{first['run_id']}/cancel", headers=AUTH)
    assert response.json()["run_id"] == follow_up["run_id"]
    assert get_run_registry().get(follow_up["run_id"]).status is RunStatus.CANCELLED
    assert get_run_registry().get(child.run_id).status is RunStatus.CANCELLED


# ---------------------------------------------------------------------------
# Follow-up
# ---------------------------------------------------------------------------


async def _completed_launch(client, factory, body=LAUNCH):
    handle = (await client.post("/api/agent-runs", json=body, headers=AUTH)).json()
    await factory.services[-1].started.wait()
    factory.services[-1].release.set()
    await _settle()
    return handle


async def test_follow_up_continues_the_same_conversation_on_its_launch_spec(factory):
    async with _client(factory) as client:
        first = await _completed_launch(
            client, factory, {**LAUNCH, "compliance_level": "Internal"}
        )
        response = await client.post(
            f"/api/agent-runs/{first['run_id']}/follow-up",
            json={"message": "Now list the flaky tests"},
            headers=AUTH,
        )
    assert response.status_code == 202
    handle = response.json()
    assert handle["conversation_id"] == first["conversation_id"]
    assert handle["previous_run_id"] == first["run_id"]
    assert handle["run_id"] != first["run_id"]
    await factory.services[-1].started.wait()
    call = factory.services[-1].calls[0]
    assert call["conversation_id"] == first["conversation_id"]
    assert call["content"] == "Now list the flaky tests"
    assert call["model"] == "gpt-4o"
    # The classification is the conversation's, not the caller's to change.
    assert call["compliance_level"] == "Internal"
    assert call["user_email"] == USER


async def test_follow_up_retry_replays_after_the_addressed_run_is_reaped(factory):
    async with _client(factory) as client:
        first = await _completed_launch(client, factory)
        body = {"message": "Now list the flaky tests", "idempotency_key": "turn-2"}
        url = f"/api/agent-runs/{first['run_id']}/follow-up"
        original = await client.post(url, json=body, headers=AUTH)
        get_run_registry().remove(first["run_id"])
        retry = await client.post(url, json=body, headers=AUTH)
        conflict = await client.post(
            url, json={**body, "message": "something else"}, headers=AUTH
        )
        unkeyed = await client.post(url, json={"message": "more"}, headers=AUTH)
    assert original.status_code == 202
    assert retry.status_code == 200
    assert retry.json()["run_id"] == original.json()["run_id"]
    assert retry.json()["idempotent_replay"] is True
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "idempotency_conflict"
    assert unkeyed.status_code == 404


async def test_follow_up_without_a_recorded_model_is_refused_cleanly(factory):
    async with _client(factory) as client:
        first = await _completed_launch(client, factory)
        get_run_registry().get(first["run_id"]).launch_spec.pop("model")
        response = await client.post(
            f"/api/agent-runs/{first['run_id']}/follow-up", json={"message": "more"}, headers=AUTH
        )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "not_continuable"


async def test_follow_up_is_refused_while_the_conversation_is_busy(factory):
    async with _client(factory) as client:
        handle = (await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)).json()
        response = await client.post(
            f"/api/agent-runs/{handle['run_id']}/follow-up", json={"message": "more"}, headers=AUTH
        )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "conversation_busy"


async def test_concurrent_follow_ups_admit_only_one(factory):
    async with _client(factory) as client:
        first = await _completed_launch(client, factory)
        responses = await asyncio.gather(
            *[
                client.post(
                    f"/api/agent-runs/{first['run_id']}/follow-up",
                    json={"message": f"turn {i}"},
                    headers=AUTH,
                )
                for i in range(3)
            ]
        )
    assert sorted(r.status_code for r in responses) == [202, 409, 409]


async def test_follow_up_on_a_run_that_never_completed_is_refused(factory):
    async with _client(factory) as client:
        handle = (await client.post("/api/agent-runs", json=LAUNCH, headers=AUTH)).json()
        await client.post(f"/api/agent-runs/{handle['run_id']}/cancel", headers=AUTH)
        response = await client.post(
            f"/api/agent-runs/{handle['run_id']}/follow-up", json={"message": "more"}, headers=AUTH
        )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "not_continuable"


async def test_follow_up_after_the_workspace_is_revoked_is_refused(factory):
    async with _client(factory) as client:
        first = await _completed_launch(client, factory)
        factory.workspace_repository.rows = []
        response = await client.post(
            f"/api/agent-runs/{first['run_id']}/follow-up", json={"message": "more"}, headers=AUTH
        )
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "workspace_not_found"
    message = response.json()["detail"]["message"]
    assert "/api/agent-runs/options" in message
    assert "sub-conversation" not in message
    assert "atlas_discover_subagent_options" not in message


async def test_follow_up_is_refused_while_waiting_for_the_user(factory):
    async with _client(factory) as client:
        first = await _completed_launch(client, factory)
        followed = (
            await client.post(
                f"/api/agent-runs/{first['run_id']}/follow-up", json={"message": "a"}, headers=AUTH
            )
        ).json()
        get_run_registry().set_status(
            followed["run_id"], RunStatus.WAITING_FOR_INPUT, waiting_on="tool_approval"
        )
        status = (await client.get(f"/api/agent-runs/{followed['run_id']}", headers=AUTH)).json()
        response = await client.post(
            f"/api/agent-runs/{first['run_id']}/follow-up", json={"message": "b"}, headers=AUTH
        )
    assert status["status"] == "waiting_for_input"
    assert status["waiting_on"] == "tool_approval"
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "waiting_for_input"


# ---------------------------------------------------------------------------
# OpenAPI
# ---------------------------------------------------------------------------


def test_the_openapi_document_covers_every_endpoint(factory):
    schema = _app(factory).openapi()
    paths = schema["paths"]
    assert set(paths["/api/agent-runs"]) == {"get", "post"}
    assert "202" in paths["/api/agent-runs"]["post"]["responses"]
    assert "200" in paths["/api/agent-runs"]["post"]["responses"]
    assert "get" in paths["/api/agent-runs/options"]
    assert "get" in paths["/api/agent-runs/{run_id}"]
    assert "202" in paths["/api/agent-runs/{run_id}/follow-up"]["post"]["responses"]
    assert "post" in paths["/api/agent-runs/{run_id}/cancel"]
    for status in ("401", "409", "429"):
        assert status in paths["/api/agent-runs"]["post"]["responses"]
    assert {"LaunchRequest", "FollowUpRequest", "RunHandle", "RunStatusModel", "ErrorResponse"} <= set(
        schema["components"]["schemas"]
    )


async def test_shared_follow_up_uses_latest_restricted_spec_even_when_addressing_older_run(factory):
    import fakeredis

    from atlas.application.chat.runs.admission import stop_lease_heartbeat
    from atlas.application.chat.runs.coordination import drain_pending_releases, set_run_coordinator
    from atlas.infrastructure.redis import RedisClientManager, RedisSettings
    from atlas.infrastructure.redis.run_coordinator import RedisRunCoordinator

    server = fakeredis.FakeServer()

    def coordinator(name):
        manager = RedisClientManager(
            RedisSettings(url="redis://fake/0", key_prefix="t"),
            client=fakeredis.FakeAsyncRedis(server=server),
        )
        return RedisRunCoordinator(manager, replica_id=name)

    a, b = coordinator("a"), coordinator("b")
    spec = {
        "source": API_SOURCE, "model": LAUNCH["model"], "workspace_id": WORKSPACE["id"],
        "workspace_name": WORKSPACE["name"], "tools": ["math_add", "filesystem_read"],
        "data_sources": [], "requested_data_sources": [], "compliance_level": "Internal",
    }
    first = await a.claim(
        run_id="first", conversation_id="conv", user_email=USER, max_runs_per_user=5,
        source=API_SOURCE, api_continuation=spec,
    )
    await a.publish_api_admission(first)
    await a.release(first, "completed")
    second = await a.claim(
        run_id="second", conversation_id="conv", user_email=USER, max_runs_per_user=5,
        source=API_SOURCE, follow_up_of="first",
        api_continuation={**spec, "tools": ["math_add"]},
    )
    await a.publish_api_admission(second)
    await a.release(second, "failed")
    # The previously lost tool is authorized again today; it must still not
    # be restored by naming the older run.
    factory.service_kwargs["authorized"] = ("math_add", "filesystem_read")
    set_run_coordinator(b)
    try:
        async with _client(factory) as client:
            response = await client.post(
                "/api/agent-runs/first/follow-up", json={"message": "continue"}, headers=AUTH,
            )
        assert response.status_code == 202, response.text
        handle = response.json()
        assert handle["previous_run_id"] == "second"
        assert handle["tools"] == ["math_add"]
        assert handle["compliance_level"] == "Internal"
        await factory.services[-1].started.wait()
        assert factory.services[-1].calls[0]["conversation_id"] == "conv"
    finally:
        factory.release_all()
        await _settle()
        await drain_pending_releases()
        await stop_lease_heartbeat()
        set_run_coordinator(None)
