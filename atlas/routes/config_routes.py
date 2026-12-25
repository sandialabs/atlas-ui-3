"""Configuration API routes."""

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends

from atlas.core.auth import is_user_in_group
from atlas.core.compliance import declared_classifications
from atlas.core.log_sanitizer import get_current_user, sanitize_for_logging
from atlas.core.model_access import is_model_allowed
from atlas.infrastructure.app_factory import app_factory
from atlas.modules.audio.audio_config import public_audio_config
from atlas.modules.config.models import qualified_tool_name
from atlas.modules.config.settings import configured_agent_max_steps, context_compaction_config
from atlas.modules.help.help_config import resolve_help_config
from atlas.modules.help.local_content import load_local_help_content
from atlas.modules.mcp_tools.atlas_server import (
    ATLAS_SERVER_DESCRIPTION,
    ATLAS_SERVER_NAME,
    ATLAS_TOOL_NAMES,
    ATLAS_TOOL_SCHEMAS,
    DISCOVER_TOOL_NAME,
    LAUNCH_GATED_TOOL_NAMES,
    SEARCH_TOOL_NAME,
    is_memory_tool,
    launch_tool_enabled,
    normalize_tool_name,
    search_tools_enabled,
)
from atlas.modules.mcp_tools.atlas_server import (
    SLEEP_TOOL_NAME as ATLAS_SLEEP_TOOL_NAME,
)
from atlas.modules.mcp_tools.sleep_tool import sleep_tool_enabled
from atlas.routes.files_routes import get_file_upload_limit_config
from atlas.routes.litellm_gateway_routes import build_gateway_summaries, model_picker_config

logger = logging.getLogger(__name__)

# How long /api/config waits for lazy per-user MCP discovery before returning
# without it. Short on purpose: the SPA polls this endpoint, and the discovery
# it kicked off keeps running for the next request either way.
MCP_USER_DISCOVERY_WAIT_SECONDS = 2.0

router = APIRouter(prefix="/api", tags=["config"])


def _search_config_paths(config_manager, filename):
    """Return candidate paths for a config file, mirroring ConfigManager search.

    Falls back to a minimal hard-coded search list if the config manager does
    not expose ``_search_paths``.
    """
    try:
        return config_manager._search_paths(filename)  # type: ignore[attr-defined]
    except AttributeError:
        from pathlib import Path
        atlas_root = Path(__file__).parent.parent
        project_root = atlas_root.parent
        return [
            project_root / "config" / "overrides" / filename,
            project_root / "config" / "defaults" / filename,
            atlas_root / "configfilesadmin" / filename,
            atlas_root / "configfiles" / filename,
            atlas_root / filename,
            project_root / filename,
        ]


def _atlas_tools_info(
    *,
    sleep_enabled: bool,
    search_enabled: bool,
    launch_enabled: bool = False,
    all_classifications: Optional[List[str]] = None,
) -> dict:
    """Build the consolidated built-in ``atlas`` server entry for the tools panel.

    Canvas, sleep, search and source discovery used to be three separate
    pseudo-servers (#855).
    They are one server now; the gated ones simply drop out of the tool list
    when their feature is off, rather than the whole server disappearing.

    ``all_classifications`` is every configured compliance level name, passed
    only when compliance levels are enabled.
    """
    tool_names = []
    tools_detailed = []
    for full_name, schema in ATLAS_TOOL_SCHEMAS.items():
        if full_name == ATLAS_SLEEP_TOOL_NAME and not sleep_enabled:
            continue
        if full_name in (SEARCH_TOOL_NAME, DISCOVER_TOOL_NAME) and not search_enabled:
            continue
        if full_name in LAUNCH_GATED_TOOL_NAMES and not launch_enabled:
            continue
        if is_memory_tool(full_name):
            # Memory tools are never picked in the tools panel: the "Use
            # memory" switch adds all of them to a turn server-side.
            continue
        function = schema["function"]
        tool_name = full_name.removeprefix(f"{ATLAS_SERVER_NAME}_")
        tool_names.append(tool_name)
        tools_detailed.append({
            "name": tool_name,
            "description": function.get("description", ""),
            "inputSchema": function.get("parameters", {}),
        })

    return {
        "server": ATLAS_SERVER_NAME,
        "tools": tool_names,
        "tools_detailed": tools_detailed,
        "tool_count": len(tool_names),
        "description": ATLAS_SERVER_DESCRIPTION,
        "author": "Atlas",
        "short_description": "Built-in ATLAS tools",
        "help_email": "",
        # The built-in server runs in-process and is exempt from the
        # classification policy on both sides (the turn check skips ``atlas_*``
        # tools; the web UI never filters this server out). Say so instead of
        # pinning it to one level (issue #1261): it is permitted under every
        # configured classification. The RAG *sources* that search reads are
        # still compliance-filtered on their own in the RAG panel and at query
        # time, so this does not widen data access.
        "all_data_classifications": True,
        "compliance_level": None,
        "allowed_data_classifications": (
            list(all_classifications) if all_classifications is not None else None
        ),
        "auth_type": "none",
        "auth_required": False,
    }


def _all_compliance_level_names(app_settings: Any) -> Optional[List[str]]:
    """Every configured compliance level, or None when there is no list to give.

    None when levels are disabled, when none are defined, or when they cannot
    be loaded. Clients read ``all_data_classifications`` first; this list is
    only an enumeration of it, so an empty list must not stand in for "no
    classification permitted".
    """
    if not app_settings.feature_compliance_levels_enabled:
        return None
    try:
        from atlas.core.compliance import get_compliance_manager
        levels = list(get_compliance_manager().get_all_levels() or [])
    except Exception as e:  # never let level loading break the config payload
        logger.warning("Could not load compliance levels for the atlas server: %s", e)
        return None
    return levels or None


def _add_classification_fields(model_info: Dict[str, Any], model_config: Any) -> None:
    """Expose a model's legacy level and its effective classifications.

    ``allowed_data_classifications`` is what the client filters on (issue
    #1032); ``compliance_level`` stays for older clients and the badge.
    """
    if model_config.compliance_level:
        model_info["compliance_level"] = model_config.compliance_level
    classifications = declared_classifications(model_config)
    if classifications is not None:
        model_info["allowed_data_classifications"] = classifications


@router.get("/banners")
async def get_banners(current_user: str = Depends(get_current_user)):
    """Get banners for the user."""
    config_manager = app_factory.get_config_manager()
    app_settings = config_manager.app_settings

    # Check if banners are enabled
    if not app_settings.banner_enabled:
        return {"messages": []}

    # Read messages from messages.txt file
    try:
        from pathlib import Path

        # Use app settings for config path
        base = Path(app_settings.app_config_dir)

        # If relative path, resolve from project root
        if not base.is_absolute():
            project_root = Path(__file__).parent.parent.parent
            base = project_root / base

        messages_file = base / app_settings.messages_config_file

        if messages_file.exists():
            with open(messages_file, "r", encoding="utf-8") as f:
                content = f.read()
            messages = [line.strip() for line in content.splitlines() if line.strip()]
            return {"messages": messages}
        else:
            return {"messages": []}
    except Exception as e:
        logger.error(f"Error reading banner messages: {e}")
        return {"messages": []}


@router.get("/config/shell")
async def get_config_shell(
    current_user: str = Depends(get_current_user),
):
    """Fast config endpoint returning UI shell data (feature flags, models, app metadata).

    Skips slow operations (MCP tool/prompt discovery, RAG source discovery) so the
    frontend can render the UI shell immediately while the full /api/config loads
    tools and prompts in the background.
    """
    config_manager = app_factory.get_config_manager()
    llm_config = config_manager.llm_config
    app_settings = config_manager.app_settings

    # The Help display mode (issue #1107) belongs in the shell config: the
    # header needs it on the first paint to know whether the Help button
    # opens the in-app page or an external site. The configuration error
    # names the settings an operator has to change, so it is only for
    # administrators.
    help_config = resolve_help_config(app_settings)
    is_admin = await is_user_in_group(current_user, app_settings.admin_group)
    help_public = help_config.as_public_dict(include_error=is_admin)

    # Build models list without per-user token validity checks (fast path)
    models_list = []
    for model_name, model_config in llm_config.models.items():
        # Hide models the user is not authorized to access (per-model `groups`).
        if not await is_model_allowed(model_config, current_user):
            continue
        model_info = {
            "name": model_name,
            "description": model_config.description,
        }
        if app_settings.feature_compliance_levels_enabled:
            _add_classification_fields(model_info, model_config)
        api_key_source = getattr(model_config, "api_key_source", "system")
        if api_key_source == "user":
            model_info["api_key_source"] = "user"
        elif api_key_source == "globus":
            model_info["api_key_source"] = "globus"
            model_info["globus_scope"] = getattr(model_config, "globus_scope", None)
        model_info["supports_vision"] = bool(getattr(model_config, "supports_vision", False))
        model_info["supports_pdf"] = bool(getattr(model_config, "supports_pdf", False))
        model_info["supports_tools"] = bool(getattr(model_config, "supports_tools", True))
        model_card = getattr(model_config, "model_card", None)
        if model_card:
            model_info["model_card"] = model_card
        models_list.append(model_info)

    return {
        "app_name": app_settings.app_name,
        "models": models_list,
        "llm_gateways": await build_gateway_summaries(llm_config, current_user, app_settings),
        # llmconfig.yml: picker section order and the configured starting model.
        **(await model_picker_config(llm_config, current_user)),
        "user": current_user,
        "is_in_admin_group": await is_user_in_group(current_user, app_settings.admin_group),
"agent_mode_available": app_settings.agent_mode_available,
        # Mirrors the orchestrator's clamp: int() with a fallback, floor of 1.
        "agent_max_steps": configured_agent_max_steps(app_settings),
        "context_compaction": context_compaction_config(app_settings),
        "banner_enabled": app_settings.banner_enabled,
        "help": help_public,
        "features": {
            "workspaces": app_settings.workspaces_effective,
            "user_settings_sync": app_settings.user_settings_sync_effective,
            "rag": app_settings.feature_rag_enabled,
            "tools": app_settings.feature_tools_enabled,
            "marketplace": app_settings.feature_marketplace_enabled,
            "files_panel": app_settings.feature_files_panel_enabled,
            "chat_history": app_settings.feature_chat_history_enabled,
            "chat_history_storage": _get_chat_history_storage_label(app_settings) if app_settings.feature_chat_history_enabled else None,
            "chat_history_save_modes": ["none", "local", "server"] if app_settings.feature_chat_history_enabled else [],
            "custom_prompts": app_settings.custom_prompts_effective,
            "prompt_library": app_settings.prompt_library_effective,
            "memory": app_settings.memory_effective,
            "compliance_levels": app_settings.feature_compliance_levels_enabled,
            "compliance_level_required": app_settings.compliance_level_required_effective,
            "splash_screen": app_settings.feature_splash_screen_enabled,
            "file_content_extraction": app_settings.feature_file_content_extraction_enabled,
            "globus_auth": app_settings.feature_globus_auth_enabled,
            "oidc_auth": app_settings.feature_oidc_auth_enabled,
            "followup_suggestions": app_settings.feature_followup_suggestions_enabled,
            # Retro theme gallery (issue #1119); the bundle must also ship it
            # (VITE_FEATURE_RETRO_THEMES build flag).
            "retro_themes": app_settings.feature_retro_themes_enabled,
            "allowed_themes": list(app_settings.allowed_theme_ids),
            "finetune_capture": app_settings.feature_finetune_capture_enabled,
            # Whether the data sources imply the built-in search tool in a
            # turn that also carries an MCP server's tool (issue #1102).
            "atlas_search_with_outbound_tools": app_settings.feature_atlas_search_with_outbound_tools,
            # The built-in tool names, so the client can tell a built-in from
            # an MCP server's tool even when the deployment has gated one of
            # them off.
            "atlas_builtin_tools": list(ATLAS_TOOL_NAMES),
        },
        "file_upload": get_file_upload_limit_config(),
        "file_extraction": _get_file_extraction_config(config_manager),
        # Dictation and read-aloud (issue #1251): per-user availability, the
        # admin's default button visibility and the limits. No endpoint
        # address, model, voice or credential.
        "audio": await public_audio_config(app_settings, current_user),
    }


@router.get("/config")
async def get_config(
    current_user: str = Depends(get_current_user),
    compliance_level: Optional[str] = None,
):
    """Get available models, tools, and data sources for the user.
    Only returns MCP servers and tools that the user is authorized to access.
    """
    config_manager = app_factory.get_config_manager()
    llm_config = config_manager.llm_config
    app_settings = config_manager.app_settings

    # Get RAG data sources for the user from unified RAG service
    rag_data_sources = []
    rag_servers = []
    # Only attempt RAG discovery if RAG feature is enabled
    if app_settings.feature_rag_enabled:
        # Discover HTTP and MCP RAG sources independently (best-effort)
        # so a failure in one type does not prevent discovery of the other.
        # atlas_rag pseudo-server exposure is separately gated.
        try:
            unified_rag = app_factory.get_unified_rag_service()
            if unified_rag:
                http_rag_servers = await unified_rag.discover_data_sources(
                    current_user, user_compliance_level=compliance_level
                )
                rag_servers.extend(http_rag_servers)
        except Exception as e:
            logger.warning("Error discovering HTTP RAG sources: %s", e)

        if app_settings.feature_atlas_rag_tools_enabled:
            try:
                rag_mcp = app_factory.get_rag_mcp_service()
                if rag_mcp:
                    mcp_rag_servers = await rag_mcp.discover_servers(
                        current_user, user_compliance_level=compliance_level
                    )
                    rag_servers.extend(mcp_rag_servers)
            except Exception as e:
                logger.warning("Error discovering MCP RAG sources: %s", e)

        # Build flat list of data sources for backward compatibility
        # Format: "server:source_id" for qualified references
        for server in rag_servers:
            server_name = server.get("server", "")
            for source in server.get("sources", []):
                source_id = source.get("id", "")
                if server_name and source_id:
                    rag_data_sources.append(f"{server_name}:{source_id}")

    # Check if tools are enabled
    tools_info = []
    prompts_info = []
    authorized_servers = []

    if app_settings.feature_tools_enabled:
        # Get MCP manager
        mcp_manager = app_factory.get_mcp_manager()

        # Get authorized servers for the user - this filters out unauthorized servers completely
        authorized_servers = await mcp_manager.get_authorized_servers(current_user, is_user_in_group)

        # The built-in ATLAS server is available to every user; its individual
        # tools are gated below.
        atlas_search_enabled = search_tools_enabled(app_settings)
        atlas_sleep_enabled = sleep_tool_enabled(app_settings)
        atlas_launch_enabled = launch_tool_enabled(app_settings)

        # Servers that gate tools/list behind authorization discovered nothing
        # at startup, when no user was logged in. Now that there is a user with
        # (possibly) a stored token, retry those with the user's own client.
        # Results are cached per (user, server), so this is a no-op on all but
        # the first request after a token appears (issue #912).
        #
        # Bounded, because this endpoint is polled by the SPA: past the wait the
        # discovery keeps running and its result is picked up by a later
        # request, rather than one slow server stalling every /api/config.
        try:
            await mcp_manager.discover_tools_for_user_servers(
                current_user,
                authorized_servers,
                wait_timeout=MCP_USER_DISCOVERY_WAIT_SECONDS,
            )
        except Exception as e:  # never let discovery break the config payload
            logger.warning(
                "Per-user MCP tool discovery failed: %s",
                sanitize_for_logging(str(e)),
                exc_info=True,
            )

        authorized_servers.append(ATLAS_SERVER_NAME)

        # Only build tool information for servers the user is authorized to access
        for server_name in authorized_servers:
            # Handle the built-in ATLAS server (canvas / sleep / search)
            if server_name == ATLAS_SERVER_NAME:
                tools_info.append(_atlas_tools_info(
                    sleep_enabled=atlas_sleep_enabled,
                    search_enabled=atlas_search_enabled,
                    launch_enabled=atlas_launch_enabled,
                    all_classifications=_all_compliance_level_names(app_settings),
                ))
            else:
                # Config comes from mcp.json rather than the discovery result,
                # so a server that never connected still describes itself.
                server_config = (
                    mcp_manager.servers_config.get(server_name)
                    or (mcp_manager.available_tools.get(server_name) or {}).get('config')
                    or {}
                )
                auth_type = server_config.get('auth_type', 'none')
                # auth_required drives the panel's connect control, and a
                # delegated server has nothing for the user to connect: Atlas
                # mints its token from their OIDC session. It still needs
                # per-user credentials, though, so it belongs in the group of
                # servers listed before they have discovered anything.
                auth_required = auth_type in ('jwt', 'bearer', 'oauth', 'api_key')
                needs_user_credentials = auth_required or auth_type == 'delegated'

                # This user's own discovery, falling back to the shared
                # catalogue only when that came from a real anonymous sweep. A
                # gated server's tool metadata, fetched with someone else's
                # token, is not this user's to read.
                server_tools = mcp_manager.get_visible_tools_for_server(
                    current_user, server_name
                )

                # A server that needs per-user credentials is listed even with
                # zero tools. For an auth_required one its row is the only place
                # the connect control lives, so hiding it leaves the user no way
                # out of the bootstrap deadlock (issue #912); for a delegated one
                # the row is how the user learns the server exists at all while
                # discovery has yet to succeed for them. A server that needs
                # nothing and offers nothing is still omitted -- there would be
                # nothing to show and nothing to do.
                if server_tools or needs_user_credentials:
                    # Build detailed tool information including descriptions and input schemas
                    tools_detailed = []
                    for tool in server_tools:
                        tool_detail = {
                            'name': tool.name,
                            'description': tool.description or '',
                            'inputSchema': getattr(tool, 'input_schema', {}) or {}
                        }
                        tools_detailed.append(tool_detail)

                    tools_info.append({
                        'server': server_name,
                        'tools': [tool.name for tool in server_tools],
                        'tools_detailed': tools_detailed,
                        'tool_count': len(server_tools),
                        'description': server_config.get('description', f'{server_name} tools'),
                        'author': server_config.get('author', 'Unknown'),
                        'short_description': server_config.get('short_description', server_config.get('description', f'{server_name} tools')),
                        'help_email': server_config.get('help_email', ''),
                        'compliance_level': server_config.get('compliance_level'),
                        'allowed_data_classifications': declared_classifications(server_config),
                        'auth_type': auth_type,
                        'auth_required': auth_required
                    })

            # Collect prompts from this server if available
            if server_name in mcp_manager.available_prompts:
                server_prompts = mcp_manager.available_prompts[server_name]['prompts']
                server_config = mcp_manager.available_prompts[server_name]['config']
                if server_prompts:  # Only show servers with actual prompts
                    prompts_info.append({
                        'server': server_name,
                        'prompts': [{'name': prompt.name, 'description': prompt.description} for prompt in server_prompts],
                        'prompt_count': len(server_prompts),
                        'description': f'{server_name} custom prompts',
                        'author': server_config.get('author', 'Unknown'),
                        'short_description': server_config.get('short_description', f'{server_name} custom prompts'),
                        'help_email': server_config.get('help_email', ''),
                        'compliance_level': server_config.get('compliance_level'),
                        'allowed_data_classifications': declared_classifications(server_config),
                    })

    # Read help page content from a markdown file (with legacy JSON fallback).
    # The dedicated /api/help endpoint is what the Help page uses; this copy
    # of the local document stays in /api/config for the clients that already
    # read help_content from there.
    help_content, _help_path = load_local_help_content(config_manager, app_settings)
    help_config = resolve_help_config(app_settings)
    # The configuration error names the settings an operator has to change,
    # so it is only for administrators.
    is_in_admin_group = await is_user_in_group(current_user, app_settings.admin_group)

    # Keep INFO logging concise; server lists can be very long.
    logger.info(
        "Config for user %s: %d authorized servers, %d tool groups",
        sanitize_for_logging(current_user),
        len(authorized_servers),
        len(tools_info),
    )
    logger.debug(
        "Authorized servers for user %s: %s",
        sanitize_for_logging(current_user),
        authorized_servers,
    )
    # Build models list with compliance levels and api_key_source
    from atlas.modules.mcp_tools.token_storage import get_token_storage
    token_storage = get_token_storage()

    models_list = []
    for model_name, model_config in llm_config.models.items():
        # Hide models the user is not authorized to access (per-model `groups`).
        if not await is_model_allowed(model_config, current_user):
            continue
        model_info = {
            "name": model_name,
            "description": model_config.description,
        }
        # Include compliance fields if feature is enabled
        if app_settings.feature_compliance_levels_enabled:
            _add_classification_fields(model_info, model_config)
        # Include api_key_source so frontend knows which models need user keys
        api_key_source = getattr(model_config, "api_key_source", "system")
        if api_key_source == "user":
            model_info["api_key_source"] = "user"
            stored = token_storage.get_valid_token(current_user, f"llm:{model_name}")
            model_info["user_has_key"] = stored is not None
        elif api_key_source == "globus":
            model_info["api_key_source"] = "globus"
            globus_scope = getattr(model_config, "globus_scope", None)
            model_info["globus_scope"] = globus_scope
            if globus_scope:
                stored = token_storage.get_valid_token(current_user, f"globus:{globus_scope}")
                model_info["user_has_key"] = stored is not None
            else:
                model_info["user_has_key"] = False
        model_info["supports_vision"] = bool(getattr(model_config, "supports_vision", False))
        model_info["supports_pdf"] = bool(getattr(model_config, "supports_pdf", False))
        model_info["supports_tools"] = bool(getattr(model_config, "supports_tools", True))
        model_card = getattr(model_config, "model_card", None)
        if model_card:
            model_info["model_card"] = model_card
        models_list.append(model_info)

    # Build tool approval settings - only include tools from authorized servers
    tool_approvals_config = config_manager.tool_approvals_config
    filtered_tool_approvals = {}

    # Get all tool names from authorized servers
    authorized_tool_names = set()
    for tool_group in tools_info:
        server_name = tool_group.get('server')
        if server_name in authorized_servers:
            # tools is a list of strings (tool names), not dicts
            for tool_name in tool_group.get('tools', []):
                if isinstance(tool_name, str):
                    authorized_tool_names.add(qualified_tool_name(server_name, tool_name))

    # Only include approval settings for tools the user has access to
    for tool_name, approval_config in tool_approvals_config.tools.items():
        # A rule written under a built-in's retired name (``atlas_launch``) is
        # reported under the name the client now lists the tool by (#1141).
        listed_name = normalize_tool_name(tool_name)
        if listed_name in authorized_tool_names:
            entry = filtered_tool_approvals.setdefault(listed_name, {
                "require_approval": False,
                "allow_edit": approval_config.allow_edit,
            })
            entry["require_approval"] = bool(
                entry["require_approval"] or approval_config.require_approval
            )

    return {
        "app_name": app_settings.app_name,
        "models": models_list,
        "llm_gateways": await build_gateway_summaries(llm_config, current_user, app_settings),
        # llmconfig.yml: picker section order and the configured starting model.
        **(await model_picker_config(llm_config, current_user)),
        "tools": tools_info,  # Only authorized servers are included
        "prompts": prompts_info,  # Available prompts from authorized servers
        "data_sources": rag_data_sources,  # RAG data sources for the user
        "rag_servers": rag_servers,  # Optional richer structure for RAG UI
        "user": current_user,
    "is_in_admin_group": is_in_admin_group,
        "active_sessions": 0,  # TODO: Implement session counting in ChatService
        "authorized_servers": authorized_servers,  # Optional: expose for debugging
        "agent_mode_available": app_settings.agent_mode_available,  # Whether agent mode UI should be shown
        "agent_max_steps": configured_agent_max_steps(app_settings),  # Ceiling for the agent loop (bounds the Max Agent Iterations slider)
        "context_compaction": context_compaction_config(app_settings),  # Context meter and compaction controls (issue #877)
        "banner_enabled": app_settings.banner_enabled,  # Whether banner system is enabled
        "help_content": help_content,  # Help page content from help.md
        # How the Help page gets its content (issue #1107): the local
        # Markdown, a remotely hosted document, or an external link. The
        # configuration error names the settings an operator has to change,
        # so it is only for administrators.
        "help": help_config.as_public_dict(include_error=is_in_admin_group),
        "tool_approvals": {
            "require_approval_by_default": tool_approvals_config.require_approval_by_default,
            "tools": filtered_tool_approvals
        },
        "features": {
            "workspaces": app_settings.workspaces_effective,
            "user_settings_sync": app_settings.user_settings_sync_effective,
            "rag": app_settings.feature_rag_enabled,
            "tools": app_settings.feature_tools_enabled,
            "marketplace": app_settings.feature_marketplace_enabled,
            "files_panel": app_settings.feature_files_panel_enabled,
            "chat_history": app_settings.feature_chat_history_enabled,
            "chat_history_storage": _get_chat_history_storage_label(app_settings) if app_settings.feature_chat_history_enabled else None,
            "chat_history_save_modes": ["none", "local", "server"] if app_settings.feature_chat_history_enabled else [],
            "custom_prompts": app_settings.custom_prompts_effective,
            "prompt_library": app_settings.prompt_library_effective,
            "memory": app_settings.memory_effective,
            "compliance_levels": app_settings.feature_compliance_levels_enabled,
            "compliance_level_required": app_settings.compliance_level_required_effective,
            "splash_screen": app_settings.feature_splash_screen_enabled,
            "file_content_extraction": app_settings.feature_file_content_extraction_enabled,
            "globus_auth": app_settings.feature_globus_auth_enabled,
            "oidc_auth": app_settings.feature_oidc_auth_enabled,
            "followup_suggestions": app_settings.feature_followup_suggestions_enabled,
            # Retro theme gallery (issue #1119); the bundle must also ship it
            # (VITE_FEATURE_RETRO_THEMES build flag).
            "retro_themes": app_settings.feature_retro_themes_enabled,
            "allowed_themes": list(app_settings.allowed_theme_ids),
            "finetune_capture": app_settings.feature_finetune_capture_enabled,
            # Whether the data sources imply the built-in search tool in a
            # turn that also carries an MCP server's tool (issue #1102).
            "atlas_search_with_outbound_tools": app_settings.feature_atlas_search_with_outbound_tools,
            # The built-in tool names, so the client can tell a built-in from
            # an MCP server's tool even when the deployment has gated one of
            # them off.
            "atlas_builtin_tools": list(ATLAS_TOOL_NAMES),
        },
        "file_upload": get_file_upload_limit_config(),
        "file_extraction": _get_file_extraction_config(config_manager),
        "audio": await public_audio_config(app_settings, current_user),
    }


def _get_chat_history_storage_label(app_settings) -> str:
    """Return a human-readable label for the chat history storage backend."""
    db_url = app_settings.chat_history_db_url
    if not db_url:
        return "Local"
    if db_url.startswith("duckdb"):
        # Extract path from duckdb:///path/to/file.db
        path = db_url.split("///", 1)[-1] if "///" in db_url else db_url
        return f"DuckDB ({path})"
    if "postgresql" in db_url or "postgres" in db_url:
        return "PostgreSQL"
    if "sqlite" in db_url:
        path = db_url.split("///", 1)[-1] if "///" in db_url else db_url
        return f"SQLite ({path})"
    return "Database"


def _get_file_extraction_config(config_manager) -> dict:
    """Build file extraction config for frontend."""
    app_settings = config_manager.app_settings

    if not app_settings.feature_file_content_extraction_enabled:
        return {
            "enabled": False,
            "default_behavior": "none",
            "supported_extensions": []
        }

    try:
        extractors_config = config_manager.file_extractors_config

        # Get list of all extractable extensions (plain-text + enabled HTTP extractors)
        supported_extensions = list(extractors_config.plain_text_types)
        for ext, extractor_name in extractors_config.extension_mapping.items():
            extractor = extractors_config.extractors.get(extractor_name)
            if extractor and extractor.enabled and ext not in supported_extensions:
                supported_extensions.append(ext)

        return {
            "enabled": extractors_config.enabled,
            "default_behavior": extractors_config.default_behavior,
            "supported_extensions": sorted(supported_extensions)
        }
    except Exception as e:
        logger.warning(f"Error building file extraction config: {e}")
        return {
            "enabled": False,
            "default_behavior": "none",
            "supported_extensions": []
        }


@router.get("/compliance-levels")
async def get_compliance_levels(current_user: str = Depends(get_current_user)):
    """Get compliance level definitions and allowlist."""
    try:
        from atlas.core.compliance import get_compliance_manager
        compliance_mgr = get_compliance_manager()
        app_settings = app_factory.get_config_manager().app_settings
        required = app_settings.compliance_level_required_effective

        # Return level definitions for frontend use
        levels = []
        for name, level_obj in compliance_mgr.levels.items():
            levels.append({
                "name": name,
                # The canonical identifier stays machine-readable (policies,
                # aliases, persistence); display_name is the friendly label
                # the UI renders (issue #1117), resolved to ``name`` when the
                # level does not configure one.
                "display_name": level_obj.display_name or name,
                "description": level_obj.description,
                "aliases": level_obj.aliases,
                "allowed_with": level_obj.allowed_with,
                # Optional presentation-only classification banner (issue #1045).
                # Null unless the level defines a valid one; never affects access.
                "banner": level_obj.banner,
            })

        return {
            "levels": levels,
            "mode": compliance_mgr.mode,
            "all_level_names": compliance_mgr.get_all_levels(),
            # Required-level mode (features.compliance_level_required in
            # /api/config): the UI offers no "All Levels" option and starts on
            # default_level, a defined level, when nothing valid is saved.
            "default_level": (
                compliance_mgr.resolve_default_level(app_settings.compliance_default_level)
                if required
                else None
            ),
        }
    except Exception as e:
        logger.error(f"Error getting compliance levels: {e}", exc_info=True)
        return {
            "levels": [],
            "mode": "explicit_allowlist",
            "all_level_names": [],
            "default_level": None,
        }


@router.get("/splash")
async def get_splash_config(current_user: str = Depends(get_current_user)):
    """Get splash screen configuration.

    The splash screen message body is defined in a markdown file (default
    ``splash-screen.md``). Additional presentation settings (title,
    dismissibility, etc.) come from the JSON config file. Whether the splash
    screen is shown is controlled solely by the ``FEATURE_SPLASH_SCREEN_ENABLED``
    environment variable; any ``enabled`` field in the config file is ignored.
    """
    config_manager = app_factory.get_config_manager()
    app_settings = config_manager.app_settings

    def _default_config(enabled: bool):
        return {
            "enabled": enabled,
            "title": "",
            "markdown": "",
            "dismissible": True,
            "require_accept": False,
            "dismiss_duration_days": 30,
            "accept_button_text": "Accept",
            "dismiss_button_text": "Dismiss",
            "show_on_every_visit": False,
        }

    # The env var is the single source of truth for whether the splash screen
    # is shown. When disabled, return an inert default config.
    if not app_settings.feature_splash_screen_enabled:
        return _default_config(False)

    splash_config = _default_config(True)

    # Read additional presentation settings from the JSON config file.
    import json
    splash_config_filename = app_settings.splash_config_file
    try:
        splash_paths = _search_config_paths(config_manager, splash_config_filename)
        found_path = next((p for p in splash_paths if p.exists()), None)
        if found_path:
            with open(found_path, "r", encoding="utf-8") as f:
                file_config = json.load(f)
            # 'enabled' is intentionally ignored (env var is source of truth)
            # and the legacy 'messages' field is replaced by the markdown file.
            file_config.pop("enabled", None)
            file_config.pop("messages", None)
            splash_config.update(file_config)
            splash_config["enabled"] = True
            logger.info(f"Loaded splash config from {found_path}")
        else:
            logger.info(
                "Splash config not found in any of these locations: %s",
                [str(p) for p in splash_paths]
            )
    except Exception as e:
        logger.warning(f"Error loading splash config: {e}")

    # Read the splash screen message body from the markdown file.
    splash_markdown_filename = app_settings.splash_screen_file
    try:
        md_paths = _search_config_paths(config_manager, splash_markdown_filename)
        md_path = next((p for p in md_paths if p.exists()), None)
        if md_path:
            with open(md_path, "r", encoding="utf-8") as f:
                splash_config["markdown"] = f.read()
            logger.info(f"Loaded splash markdown from {md_path}")
        else:
            logger.info(
                "Splash markdown file not found in any of these locations: %s",
                [str(p) for p in md_paths]
            )
    except Exception as e:
        logger.warning(f"Error loading splash markdown: {e}")

    return splash_config


# @router.get("/sessions")
# async def get_session_info(current_user: str = Depends(get_current_user)):
#     """Get session information for the current user."""
#     # TODO: Implement session info retrieval from ChatService
#     return {
#         "total_sessions": 0,
#         "user_sessions": 0,
#         "sessions": []
#     }
