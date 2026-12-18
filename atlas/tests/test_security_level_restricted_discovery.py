"""Security-level restrictions disable; authorization restrictions hide (issue #1333).

The frontend shows a model, MCP server or data source the selected security
level does not permit as disabled rather than removing it. That only works,
and is only safe, if the config API keeps two things apart:

- a resource the user is *authorized* to discover is listed whatever its
  classifications, with those classifications, so the client can grey it out;
- a resource the user is *not* authorized to discover never appears in the
  response at all, under any name or description.

Enforcement stays on the server: a turn naming a restricted model, tool or
source is refused by the classification policy regardless of what the client
shows.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from main import app
from starlette.testclient import TestClient

from atlas.application.chat.policies.classification_policy import (
    find_classification_violations,
)
from atlas.core.compliance import ComplianceLevelManager
from atlas.domain.rag_corpus_classifications import CorpusMetadataCache
from atlas.domain.unified_rag_service import UnifiedRAGService
from atlas.infrastructure.app_factory import app_factory
from atlas.modules.config.models import LLMConfig, MCPConfig, RAGSourcesConfig
from atlas.modules.mcp_tools.mcp_user_clients import UserClientMixin
from atlas.modules.mcp_tools.mcp_user_discovery import UserDiscoveryMixin
from atlas.modules.rag.client import DataSource

USER = "test@test.com"
# A group nobody is in: no mock table lists it and no auth endpoint is set.
CLOSED_GROUP = "issue-1333-closed-group"
HIDDEN_MARKER = "HIDDEN-FROM-UNAUTHORIZED-USERS"


@pytest.fixture
def compliance_on(monkeypatch):
    settings = app_factory.get_config_manager().app_settings
    originals = {
        "feature_compliance_levels_enabled": settings.feature_compliance_levels_enabled,
        "feature_tools_enabled": settings.feature_tools_enabled,
    }
    for name in originals:
        object.__setattr__(settings, name, True)
    yield settings
    for name, value in originals.items():
        object.__setattr__(settings, name, value)


@pytest.fixture
def levels(tmp_path):
    path = tmp_path / "compliance-levels.json"
    path.write_text(json.dumps({
        "levels": [
            {"name": "Public", "allowed_with": ["Public"]},
            {"name": "Internal", "allowed_with": ["Internal", "Public"]},
        ],
    }))
    return ComplianceLevelManager(path)


def _llm_config():
    return LLMConfig(models={
        "public-model": {
            "model_name": "p", "model_url": "http://p/v1",
            "allowed_data_classifications": ["Public"],
        },
        "internal-model": {
            "model_name": "i", "model_url": "http://i/v1",
            "allowed_data_classifications": ["Internal"],
        },
        "closed-model": {
            "model_name": "c", "model_url": "http://c/v1",
            "description": HIDDEN_MARKER,
            "groups": [CLOSED_GROUP],
            "allowed_data_classifications": ["Public", "Internal"],
        },
    })


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("path", ["/api/config", "/api/config/shell"])
@pytest.mark.parametrize("query", ["", "?compliance_level=Public", "?compliance_level=Internal"])
def test_models_are_listed_at_every_level_and_unauthorized_ones_never(
    compliance_on, monkeypatch, path, query
):
    monkeypatch.setattr(app_factory.get_config_manager(), "_llm_config", _llm_config())

    response = TestClient(app).get(path + query, headers={"X-User-Email": USER})

    assert response.status_code == 200
    models = {m["name"]: m for m in response.json()["models"]}
    # The same list whatever level the client names: a model the level does
    # not permit is still discoverable, with the classifications the client
    # needs to show it disabled.
    assert list(models) == ["public-model", "internal-model"]
    assert models["public-model"]["allowed_data_classifications"] == ["Public"]
    assert models["internal-model"]["allowed_data_classifications"] == ["Internal"]
    # Not authorized to discover it: neither its name nor its metadata.
    assert "closed-model" not in response.text
    assert HIDDEN_MARKER not in response.text


# --------------------------------------------------------------------------- #
# MCP servers
# --------------------------------------------------------------------------- #

class _Manager(UserClientMixin, UserDiscoveryMixin):
    """The surface /api/config touches; ``authorized`` is the ACL's answer."""

    def __init__(self, servers_config, authorized):
        self.servers_config = servers_config
        self._authorized = authorized
        self.available_tools = {
            name: {
                "tools": [SimpleNamespace(
                    name="lookup", description=f"{name} lookup", input_schema={"type": "object"},
                )],
                "config": config,
            }
            for name, config in servers_config.items()
        }
        self.available_prompts = {}
        self._ensure_user_discovery_state()

    async def get_authorized_servers(self, user, is_user_in_group):
        return list(self._authorized)

    async def discover_tools_for_user_servers(self, user_email, server_names, *, wait_timeout=None):
        return {}


def test_mcp_servers_outside_the_level_are_listed_and_unauthorized_ones_never(compliance_on):
    manager = _Manager(
        {
            "public-srv": {"allowed_data_classifications": ["Public"]},
            "internal-srv": {"allowed_data_classifications": ["Internal"]},
            "closed-srv": {
                "description": HIDDEN_MARKER,
                "groups": [CLOSED_GROUP],
                "allowed_data_classifications": ["Public"],
            },
        },
        authorized=["public-srv", "internal-srv"],
    )

    with patch.object(app_factory, "get_mcp_manager", return_value=manager):
        response = TestClient(app).get(
            "/api/config?compliance_level=Public", headers={"X-User-Email": USER}
        )

    assert response.status_code == 200
    servers = {entry["server"]: entry for entry in response.json()["tools"]}
    assert servers["public-srv"]["allowed_data_classifications"] == ["Public"]
    # Not usable at Public, but discoverable: listed with its classifications.
    assert servers["internal-srv"]["allowed_data_classifications"] == ["Internal"]
    assert servers["internal-srv"]["tools"] == ["lookup"]
    assert "closed-srv" not in response.text
    assert HIDDEN_MARKER not in response.text


# --------------------------------------------------------------------------- #
# Data sources
# --------------------------------------------------------------------------- #

def _rag_service(levels, monkeypatch, clients):
    monkeypatch.setattr("atlas.domain.unified_rag_service.get_compliance_manager", lambda: levels)

    async def in_group(user, group):
        return group != CLOSED_GROUP

    service = object.__new__(UnifiedRAGService)
    service._corpus_metadata = CorpusMetadataCache()
    service.auth_check_func = in_group
    service.config_manager = SimpleNamespace(rag_sources_config=RAGSourcesConfig(sources={
        "public_rag": {
            "type": "http", "url": "http://p", "groups": ["users"],
            "allowed_data_classifications": ["Public"],
        },
        "internal_rag": {
            "type": "http", "url": "http://i", "groups": ["users"],
            "allowed_data_classifications": ["Internal"],
        },
        "closed_rag": {
            "type": "http", "url": "http://c", "groups": [CLOSED_GROUP],
            "allowed_data_classifications": ["Public", "Internal"],
        },
    }))
    service._get_http_client = lambda name, cfg: clients[name]
    return service


def _client(*ids):
    client = MagicMock()
    client.discover_data_sources = AsyncMock(
        return_value=[DataSource(id=i, label=i) for i in ids]
    )
    return client


@pytest.mark.asyncio
async def test_data_sources_outside_the_level_are_discoverable_unauthorized_ones_never(
    levels, monkeypatch
):
    clients = {
        "public_rag": _client("handbook"),
        "internal_rag": _client("designs"),
        "closed_rag": _client(HIDDEN_MARKER),
    }
    service = _rag_service(levels, monkeypatch, clients)

    # What the picker asks for: no level, so every authorized source comes
    # back with the classifications the client disables it by.
    servers = {s["server"]: s for s in await service.discover_data_sources(USER)}

    assert set(servers) == {"public_rag", "internal_rag"}
    assert [s["id"] for s in servers["internal_rag"]["sources"]] == ["designs"]
    assert servers["internal_rag"]["sources"][0]["allowedDataClassifications"] == ["Internal"]
    assert servers["public_rag"]["sources"][0]["allowedDataClassifications"] == ["Public"]
    # The group ACL runs before the backend is even asked.
    clients["closed_rag"].discover_data_sources.assert_not_called()
    assert HIDDEN_MARKER not in json.dumps(list(servers.values()))


def test_the_picker_request_asks_for_sources_without_a_level(compliance_on):
    settings = compliance_on
    original = settings.feature_rag_enabled
    object.__setattr__(settings, "feature_rag_enabled", True)
    rag = MagicMock()
    rag.discover_data_sources = AsyncMock(return_value=[])
    try:
        with patch.object(app_factory, "get_unified_rag_service", return_value=rag):
            response = TestClient(app).get("/api/config", headers={"X-User-Email": USER})
    finally:
        object.__setattr__(settings, "feature_rag_enabled", original)

    assert response.status_code == 200
    rag.discover_data_sources.assert_awaited_once_with(USER, user_compliance_level=None)


# --------------------------------------------------------------------------- #
# Enforcement does not depend on the client
# --------------------------------------------------------------------------- #

def test_a_turn_naming_restricted_resources_is_refused_server_side(levels):
    config_manager = SimpleNamespace(
        llm_config=_llm_config(),
        mcp_config=MCPConfig(servers={
            "public-srv": {"url": "http://p", "allowed_data_classifications": ["Public"]},
            "internal-srv": {"url": "http://i", "allowed_data_classifications": ["Internal"]},
        }),
        rag_sources_config=RAGSourcesConfig(sources={
            "public_rag": {"type": "http", "url": "http://p", "allowed_data_classifications": ["Public"]},
            "internal_rag": {"type": "http", "url": "http://i", "allowed_data_classifications": ["Internal"]},
        }),
    )

    def check(level, model, tools, sources):
        return find_classification_violations(
            levels, level, model=model, config_manager=config_manager, tool_manager=None,
            selected_tools=tools, selected_data_sources=sources,
        )

    # A crafted request that ignores the disabled state in the UI.
    assert check("Public", "internal-model", ["internal-srv_lookup"], ["internal_rag:designs"]) == [
        "the selected model (internal-model)",
        "tool server internal-srv",
        "data source internal_rag",
    ]
    # allowed_with does not widen access: Internal does not admit Public-only.
    assert check("Internal", "public-model", ["public-srv_lookup"], ["public_rag:handbook"]) == [
        "the selected model (public-model)",
        "tool server public-srv",
        "data source public_rag",
    ]
    assert check("Public", "public-model", ["public-srv_lookup"], ["public_rag:handbook"]) == []

