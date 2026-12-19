"""
Tool execution utilities - pure functions for tool operations.

This module provides stateless utility functions for handling tool execution,
argument processing, and synthesis decisions without maintaining any state.
"""

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional

from atlas.core.capabilities import create_download_url
from atlas.core.log_sanitizer import sanitize_for_logging
from atlas.core.metrics_logger import log_metric
from atlas.domain.chat.citation_register import CITATION_REGISTER_KEY
from atlas.domain.errors import ToolError
from atlas.domain.messages.models import ToolCall, ToolResult
from atlas.domain.tool_auto_approval import (
    AUTO_APPROVED_BY_SWITCH,
    AUTO_APPROVED_BY_TOOL,
    TOOL_NAMES_FIELD,
    allowlist_covers,
    normalize_tool_allowlist,
)
from atlas.hooks import HookEvent, get_hook_manager
from atlas.modules.llm.tool_call_guard import repair_structural_json
from atlas.modules.mcp_tools.atlas_server import (
    ATLAS_SERVER_NAME,
    CANVAS_TOOL_NAME,
    LEGACY_SERVER_NAMES,
    matcher_candidates,
    normalize_tool_name,
)
from atlas.modules.mcp_tools.mcp_discovery import UNSCOPED
from atlas.modules.mcp_tools.sleep_tool import TURN_BUDGET_KEY
from atlas.modules.mcp_tools.token_storage import AuthenticationRequiredException

from ..approval_manager import get_approval_manager, resolve_approval_timeout
from ..runs.execution_state import (
    approval_storage_key,
    execution_identity,
    get_execution_store,
    observe_tool_callback,
    publish_execution_event,
    stamp_callback_identity,
    wait_for_shared_approval,
)
from ..runs.leases import ensure_current_run_may_act
from .event_notifier import _sanitize_filename_value  # reuse same filename sanitizer for UI args

logger = logging.getLogger(__name__)


def _try_repair_json(raw: str) -> Optional[Dict[str, Any]]:
    """Repair structurally incomplete tool arguments (missing braces only).

    Delegates to ``repair_structural_json``, which is the single definition of
    what a repair may do: complete the shape of an object, never the content of
    a value. The LLM layer applies the same repair while accumulating a
    response, so a call reaching the executor has normally been repaired
    already; this remains for arguments that arrive from elsewhere (an
    approval-time edit, a replayed history row).
    """
    return repair_structural_json(raw)


# Type hint for update callback
UpdateCallback = Callable[[Dict[str, Any]], Awaitable[None]]


async def execute_multiple_tools(
    tool_calls: list,
    session_context: Dict[str, Any],
    tool_manager,
    update_callback: Optional[UpdateCallback] = None,
    config_manager=None,
    skip_approval: bool = False,
) -> List[ToolResult]:
    """Execute multiple tool calls concurrently using asyncio.gather.

    Each tool call runs as an independent coroutine so that IO-bound MCP
    tool executions (HTTP, subprocess, etc.) overlap rather than serialize.
    Results are returned in the same order as the input *tool_calls* list.
    """
    if not tool_calls:
        return []

    if len(tool_calls) == 1:
        result = await execute_single_tool(
            tool_call=tool_calls[0],
            session_context=session_context,
            tool_manager=tool_manager,
            update_callback=update_callback,
            config_manager=config_manager,
            skip_approval=skip_approval,
        )
        return [result]

    logger.info("Executing %d tool calls in parallel", len(tool_calls))

    # A malformed step can repeat a tool_call_id. The calls would share one
    # invocation identity, so one approval (and its arguments) would answer
    # both, and the provider cannot take two results for one id anyway. The
    # first call runs; a repeat is refused without running (issue #1122).
    seen_ids = set()
    duplicate = []
    for tool_call in tool_calls:
        call_id = getattr(tool_call, "id", None)
        duplicate.append(bool(call_id) and call_id in seen_ids)
        if call_id:
            seen_ids.add(call_id)

    async def _refuse(tool_call) -> ToolResult:
        logger.warning("Refusing a repeated tool_call_id in one step")
        return ToolResult(
            tool_call_id=tool_call.id,
            content="Tool call not executed: its tool_call_id repeats an earlier call in this step.",
            success=False,
            error="duplicate_tool_call_id",
        )

    coros = [
        _refuse(tool_call) if is_duplicate else execute_single_tool(
            tool_call=tool_call,
            session_context=session_context,
            tool_manager=tool_manager,
            update_callback=update_callback,
            config_manager=config_manager,
            skip_approval=skip_approval,
        )
        for tool_call, is_duplicate in zip(tool_calls, duplicate)
    ]
    results = await asyncio.gather(*coros, return_exceptions=True)
    # A cancelled call (the run was stopped, or lost its lease -- #1128) is
    # not a tool failure to report back to the model: stop the step.
    for res in results:
        if isinstance(res, asyncio.CancelledError):
            raise res

    # Convert exceptions to error ToolResults so callers always get a list
    final: List[ToolResult] = []
    for idx, res in enumerate(results):
        if isinstance(res, Exception):
            tc = tool_calls[idx]
            tc_id = getattr(tc, "id", None) or (tc.get("id") if isinstance(tc, dict) else f"unknown-{idx}")
            tc_name = ""
            try:
                tc_name = tc.function.name
            except Exception:
                tc_name = str(tc.get("function", {}).get("name", "unknown") if isinstance(tc, dict) else "unknown")
            logger.error("Parallel tool execution failed for %s: %s", tc_name, res)
            final.append(ToolResult(
                tool_call_id=tc_id,
                content=f"Tool execution failed: {res}",
                success=False,
                error=str(res),
            ))
        else:
            final.append(res)
    return final


def _same_arguments(edited: Any, original: Any) -> bool:
    """Whether an approval sent back the arguments it was shown.

    Both sides go through JSON so tuples and lists compare alike, then compare
    as values, so key order does not matter and ``3`` equals ``3.0``. The
    browser's JSON turns a schema-coerced ``3.0`` into ``3``, and a string
    comparison reported every such approval to the model as a user edit.
    """
    try:
        return json.loads(json.dumps(edited, default=str)) == json.loads(json.dumps(original, default=str))
    except (TypeError, ValueError):
        return edited == original


def _hook_tool_identity(called_name: Any) -> Dict[str, Any]:
    """How a tool call names its tool in a hook payload.

    ``tool_name`` is the tool's current name even when the call used a retired
    one. A retired name still executes, so a policy script that compares
    ``tool_name`` against ``atlas_launch_subagent`` has to see that name for a
    model that called ``atlas_launch`` -- otherwise the alias is a way around
    the policy (#1141). ``tool_name_called`` keeps the spelling actually used,
    for audit. The two are equal for every tool that has no retired name.
    """
    return {
        "tool_name": normalize_tool_name(called_name),
        "tool_name_called": called_name,
    }


def requires_approval(tool_name: str, config_manager) -> tuple[bool, bool, bool]:
    """
    Check if a tool requires approval before execution.

    Args:
        tool_name: Name of the tool to check
        config_manager: ConfigManager instance (can be None)

    Returns:
        Tuple of (requires_approval, allow_edit, admin_required)
        - requires_approval: Whether approval is needed (always True)
        - allow_edit: Whether arguments can be edited (always True)
        - admin_required: Whether this is admin-mandated (True) or user-level (False)

    Note: with ``config_manager=None`` this reports a user-level requirement
    (``admin_required=False``) for a normal turn, which has no policy to
    consult. Code that pre-approves unattended work must use
    ``is_admin_gated``, which treats a missing policy as gated.

    Admin-required (True) means user CANNOT toggle auto-approve:
        - FORCE_TOOL_APPROVAL_GLOBALLY=true
        - Per-tool require_approval=true in mcp.json

    User-level (False) means user CAN toggle auto-approve via inline UI:
        - All other cases (including REQUIRE_TOOL_APPROVAL_BY_DEFAULT)
    """
    if config_manager is None:
        return (True, True, False)  # Default to requiring user-level approval

    try:
        # Global override: force approval for all tools (admin-enforced)
        app_settings = getattr(config_manager, "app_settings", None)
        force_flag = False
        if app_settings is not None:
            raw_force = getattr(app_settings, "force_tool_approval_globally", False)
            force_flag = (isinstance(raw_force, bool) and raw_force is True)
        if force_flag:
            return (True, True, True)

        approvals_config = config_manager.tool_approvals_config

        # Per-tool explicit requirement (admin-enforced). A built-in tool is
        # looked up under every name it answers to: a rule written for
        # ``atlas_launch`` must keep covering ``atlas_launch_subagent`` after
        # the rename, and a rule on the new name must cover a call made under
        # the deprecated one, which still executes (#1141).
        for spelling in matcher_candidates(tool_name) or (tool_name,):
            tool_config = approvals_config.tools.get(spelling)
            # Only treat as admin-required if explicitly required
            if tool_config is not None and getattr(tool_config, "require_approval", False):
                return (True, True, True)
            # Explicit false falls through to default behavior

        # Default requirement: user-level regardless of default setting
        # Users can always toggle auto-approve via inline UI unless admin explicitly requires it
        return (True, True, False)

    except Exception as e:
        logger.warning(f"Error checking approval requirements for {tool_name}: {e}")
    # Fail closed: when the policy cannot be read, treat the tool as
    # admin-mandated so nothing unattended runs on a guess.
    return (True, True, True)


def is_admin_gated(tool_name: str, config_manager) -> bool:
    """Whether an administrator made this tool's approval mandatory.

    The one answer the launcher advertises (``tools_needing_approval``) and the
    executor enforces for a pre-approved child. Fails closed: with no config
    manager, or when the policy lookup raises, the tool counts as gated.
    """
    if config_manager is None:
        return True
    try:
        return bool(requires_approval(tool_name, config_manager)[2])
    except Exception:
        return True


def user_switch_covers_turn() -> bool:
    """Whether the user's auto-approve switch may answer for this turn at all.

    False for a launched child, judged by launch lineage on its run record
    (``RunRecord.follows_user_auto_approve``), so a child of a plain
    turn, which has no ``parent_run_id``, is excluded too. The approval
    frame carries this so the browser does not answer a request the server
    deliberately left on the gate.
    """
    from atlas.application.chat.runs.context import get_current_run
    from atlas.application.chat.runs.registry import get_run_registry

    run = get_current_run()
    if run is None:
        return True
    record = get_run_registry().get(run.run_id)
    if record is None:
        # A run id with no record here cannot be checked for lineage, so it
        # is not the user's switch to answer.
        return False
    return record.follows_user_auto_approve()


def server_auto_approves_user_tool(
    session_context: Optional[Dict[str, Any]],
    tool_name: Optional[str] = None,
) -> bool:
    """Whether this call can skip the browser approval gate.

    See ``server_auto_approval_source``, which also says which choice did.
    """
    return server_auto_approval_source(session_context, tool_name) is not None


def server_auto_approval_source(
    session_context: Optional[Dict[str, Any]],
    tool_name: Optional[str] = None,
) -> Optional[str]:
    """Which user choice lets this call skip the browser approval gate, if any.

    ``AUTO_APPROVED_BY_SWITCH``, ``AUTO_APPROVED_BY_TOOL`` or None, so logs
    and metrics can tell a per-tool approval from a switch approval.

    Either the user's switch is on, or ``tool_name`` is one the user marked
    "Always allow" (issue #1310). The list is read from the same place as the
    switch and is subject to the same exclusions below; the caller has
    already kept admin-required and hook-escalated calls off this path.

    A run stores the switch on its record, which outlives the socket, so a
    closed browser does not park a user-level tool and a toggle reaches a turn
    already in flight. Admin-mandated tools are filtered by the caller (they
    stay on the gate). A launched child is excluded even when the flag is set:
    its arguments are model-chosen, and only the launch approval covers its
    user-level tools.

    A call with no run (a direct service call, the CLI) reads the bit the
    service copied onto the session.
    """
    from atlas.application.chat.runs.context import get_current_run
    from atlas.application.chat.runs.registry import get_run_registry

    run = get_current_run()
    if run is not None:
        record = get_run_registry().get(run.run_id)
        if record is None:
            # Bound to a run this process has no record of: not the user's
            # switch to answer.
            return None
        if not record.follows_user_auto_approve():
            return None
        if record.auto_approve_user_tools is True:
            return AUTO_APPROVED_BY_SWITCH
        if allowlist_covers(record.auto_approve_tool_names, tool_name):
            return AUTO_APPROVED_BY_TOOL
        return None
    if not session_context:
        return None
    if session_context.get("auto_approve_tools") is True:
        return AUTO_APPROVED_BY_SWITCH
    if allowlist_covers(
        normalize_tool_allowlist(session_context.get(TOOL_NAMES_FIELD)), tool_name
    ):
        return AUTO_APPROVED_BY_TOOL
    return None


def tool_accepts_mcp_data(tool_name: str, tool_manager) -> bool:
    """
    Check if a tool accepts an _mcp_data parameter by examining its schema.

    Returns True if the tool schema defines an '_mcp_data' parameter, False otherwise.
    """
    if not tool_name or not tool_manager:
        return False

    try:
        tools_schema = tool_manager.get_tools_schema([tool_name], UNSCOPED)
        if not tools_schema:
            return False

        for tool_schema in tools_schema:
            if tool_schema.get("function", {}).get("name") == tool_name:
                parameters = tool_schema.get("function", {}).get("parameters", {})
                properties = parameters.get("properties", {})
                return "_mcp_data" in properties

        return False
    except Exception as e:
        logger.warning(f"Could not determine if tool {tool_name} accepts _mcp_data: {e}")
        return False


def build_mcp_data(tool_manager, user_email: Optional[str] = None) -> Dict[str, Any]:
    """
    Build structured metadata about all available MCP tools for injection.

    ``user_email`` scopes the result the same way ``get_tools_schema`` does:
    a catalogue discovered under another user's credentials is not this
    caller's to read.

    This fails **closed**. A missing user is "unknown", not "unrestricted":
    the model-facing caller forwards whatever the session carries, and a
    session with no user must not be the way a ``user_scoped`` catalogue
    reaches a prompt. When the user cannot be established, or the manager
    offers no way to check, ``user_scoped`` servers are omitted entirely.

    Returns a dict with server and tool information that planning tools
    can use to reason about available capabilities.
    """
    available_servers = []

    if not tool_manager or not hasattr(tool_manager, "available_tools"):
        return {"available_servers": available_servers}

    may_read = getattr(tool_manager, "_may_read_catalogue", None)

    for server_name, server_data in tool_manager.available_tools.items():
        if server_name == ATLAS_SERVER_NAME or server_name in LEGACY_SERVER_NAMES:
            continue

        # Same scoping as get_tools_schema: this dict carries names,
        # descriptions and full inputSchemas into the model's context, so a
        # user_scoped catalogue that is not this user's must not appear here
        # either.
        if server_data.get("user_scoped"):
            # Unknown user, or no way to verify: omit rather than disclose.
            if user_email is None or may_read is None:
                continue
            if not may_read(server_name, user_email):
                continue

        tools_list = server_data.get("tools", []) or []
        if server_data.get("user_scoped") and may_read is not None:
            tools_list = [
                t for t in tools_list
                if may_read(server_name, user_email, getattr(t, "name", None))
            ]
            if not tools_list:
                continue
        config = server_data.get("config", {}) or {}

        # The shared entry for a user_scoped server holds the union of its
        # owners' tools so they can be routed. Two owners can expose a
        # same-named tool with different descriptions and schemas, so the
        # object emitted here has to come from the requester's own catalogue
        # rather than from whichever owner's landed in the union first.
        own_tool = getattr(tool_manager, "_own_tool_object", None)
        tools_info = []
        for tool in tools_list:
            emitted = tool
            if server_data.get("user_scoped") and own_tool is not None:
                emitted = own_tool(server_name, user_email, getattr(tool, "name", None)) or tool
            tool_entry = {
                "name": f"{server_name}_{tool.name}",
                "description": getattr(emitted, "description", "") or "",
                "parameters": getattr(emitted, "input_schema", {}) or {},
            }
            tools_info.append(tool_entry)

        server_entry = {
            "server_name": server_name,
            "description": config.get("description", "") or config.get("short_description", "") or "",
            "tools": tools_info,
        }
        available_servers.append(server_entry)

    return {"available_servers": available_servers}


def tool_accepts_atlas_user(tool_name: str, tool_manager) -> bool:
    """
    Check if a tool accepts an _atlas_user parameter by examining its schema.

    Returns True if the tool schema defines an '_atlas_user' parameter, False otherwise.
    """
    if not tool_name or not tool_manager:
        return False

    try:
        # Get the tool schema for this specific tool
        tools_schema = tool_manager.get_tools_schema([tool_name], UNSCOPED)
        if not tools_schema:
            return False

        # Find the schema for our specific tool
        for tool_schema in tools_schema:
            if tool_schema.get("function", {}).get("name") == tool_name:
                parameters = tool_schema.get("function", {}).get("parameters", {})
                properties = parameters.get("properties", {})
                return "_atlas_user" in properties

        return False
    except Exception as e:
        logger.warning(f"Could not determine if tool {tool_name} accepts _atlas_user: {e}")
        return False  # Default to not injecting if we can't determine


async def _emit_approval_settlement(update_callback, identity: Dict[str, Any], tool_call, error: str, status: str) -> None:
    """Tell the projection and the client that an approval will not run.

    The frame is a settled tool event, so the run leaves ``waiting_for_input``
    and the transcript keeps a failed row. A publish failure must not hide
    the ToolResult the caller is about to return.
    """
    payload = {
        "type": "tool_error",
        "tool_call_id": tool_call.id,
        "tool_name": tool_call.function.name,
        "error": error,
        "status": status,
    }
    if update_callback is not None:
        try:
            await update_callback(payload)
            return
        except Exception:
            logger.warning("could not publish approval settlement", exc_info=True)
    event = dict(identity)
    event.update(payload)
    await publish_execution_event(event)


async def _claim_approval_timeout(identity: Dict[str, Any], tool_call_id: str) -> Dict[str, Any]:
    """Record an expired approval unless a user response already won."""
    outcome = {
        "approved": False,
        "status": "expired",
        "reason": "Approval timeout",
        "tool_call_id": tool_call_id,
        "invocation_id": identity.get("invocation_id"),
        "run_id": identity.get("run_id"),
        "user_email": identity.get("user_email") or "",
    }
    key = approval_storage_key(
        identity.get("invocation_id"), tool_call_id, identity.get("user_email"),
    )
    if not key:
        return {**outcome, "already_resolved": False}
    try:
        return await get_execution_store().put_resolution(key, outcome)
    except Exception:
        logger.warning("approval timeout claim failed", exc_info=True)
        return {**outcome, "already_resolved": False}


async def execute_single_tool(
    tool_call,
    session_context: Dict[str, Any],
    tool_manager,
    update_callback: Optional[UpdateCallback] = None,
    config_manager=None,
    skip_approval: bool = False,
) -> ToolResult:
    """
    Execute a single tool with argument preparation and error handling.

    Pure function that doesn't maintain state - all context passed as parameters.
    """
    logger.debug("Entering execute_single_tool")
    import time as _time

    from atlas.core.telemetry import (
        ERROR_MESSAGE_MAX_CHARS,
        hash_short,
        preview,
        set_attrs,
        sha256_full,
        size_bytes,
        start_span,
        write_tool_output_sidecar,
    )

    from . import event_notifier

    tool_name = tool_call.function.name
    # Look up the owning MCP server from the tool manager's authoritative
    # index (server names can contain underscores, so splitting on '_' is
    # wrong for tools like `pptx_generator_create`). Falls back to None when
    # the mapping is unavailable so analysis code can distinguish
    # unknown-source from mis-attributed-source.
    tool_source = None
    get_server = getattr(tool_manager, "get_server_for_tool", None)
    if callable(get_server):
        try:
            tool_source = get_server(tool_name)
        except Exception:
            tool_source = None
    raw_args = getattr(tool_call.function, "arguments", "") or ""
    span_attrs = {
        "tool_name": tool_name,
        "tool_source": tool_source,
        "tool_call_id": getattr(tool_call, "id", None),
        "args_hash": hash_short(raw_args),
        "args_size": size_bytes(raw_args),
        "session_id": session_context.get("session_id"),
    }

    with start_span("tool.call", span_attrs) as span:
        tool_start_ns = _time.monotonic_ns()

        def _finalize_span(
            result: ToolResult, telemetry_content: Optional[str] = None
        ) -> ToolResult:
            # `telemetry_content` lets callers record the *unmodified* tool
            # output when later code has prepended an edit note or other
            # context string containing injected arguments. Defaults to
            # result.content when no override is given.
            if telemetry_content is None:
                telemetry_content = (
                    result.content if isinstance(result.content, str) else str(result.content)
                )
            # error_message is sanitized + capped because upstream exception
            # strings from MCP tools, HTTP clients, and DB drivers routinely
            # embed the caller's arguments, URLs (with tokens), or user
            # content. Using preview() matches the output_preview policy so
            # no raw payload ever reaches span attributes or OTLP forwarding.
            error_attr = (
                preview(result.error, max_chars=ERROR_MESSAGE_MAX_CHARS)
                if (not result.success and result.error)
                else None
            )
            set_attrs(span, {
                "success": bool(result.success),
                "duration_ms": (_time.monotonic_ns() - tool_start_ns) // 1_000_000,
                "output_size": size_bytes(telemetry_content),
                "output_sha256": sha256_full(telemetry_content),
                "output_preview": preview(telemetry_content),
                "error_message": error_attr,
            })
            if result.success:
                write_tool_output_sidecar(telemetry_content)
            return result

        try:
            # Prepare arguments with injections (_atlas_user, filename URL mapping)
            parsed_args = prepare_tool_arguments(tool_call, session_context, tool_manager)

            # Filter to only schema-declared parameters so MCP tools don't receive extras
            filtered_args = _filter_args_to_schema(parsed_args, tool_call.function.name, tool_manager)

            # Sanitize arguments for UI (hide tokens in URLs, etc.)
            display_args = _sanitize_args_for_ui(dict(filtered_args))

            # Check if this tool requires approval
            needs_approval = False
            allow_edit = True
            admin_required = False
            if skip_approval and not user_switch_covers_turn():
                # A launched child is pre-approved by the launch call, but that
                # approval never covers a tool an administrator made mandatory:
                # only those stay on the gate; every other tool runs. A missing
                # or failing policy lookup counts as mandatory.
                admin_required = is_admin_gated(tool_call.function.name, config_manager)
                needs_approval = admin_required
            elif skip_approval:
                needs_approval = False
            elif config_manager:
                needs_approval, allow_edit, admin_required = requires_approval(tool_call.function.name, config_manager)
            else:
                # No config manager means user-level approval by default
                needs_approval = True
                allow_edit = True
                admin_required = False

            # Track if arguments were edited (for LLM context)
            arguments_were_edited = False
            original_display_args = dict(display_args) if isinstance(display_args, dict) else display_args

            # Publish the invocation before the first await that can block
            # (hooks, approval). Parallel tools in one step are all visible
            # before any of them finishes. The wrapper is a no-op when this
            # call has no run (or an off-record one), so its payload keeps its shape.
            identity = execution_identity(
                session_context, tool_call.id, tool_call.function.name,
            )
            # Canvas renders into the canvas panel and is never flushed to
            # history as a tool row. Projecting it would leave a phantom
            # "Tool call: canvas" row on reload and in joined tabs. The frames
            # still carry invocation identity, so a reused provider id does not
            # merge two documents (issue #1157).
            if normalize_tool_name(tool_call.function.name) == CANVAS_TOOL_NAME:
                update_callback = stamp_callback_identity(update_callback, identity)
            else:
                update_callback = observe_tool_callback(update_callback, identity)
                await publish_execution_event({
                    **identity,
                    "type": "invocation",
                    "status": "calling",
                    "arguments": display_args,
                })

            # --- Hook system (GH #713) -----------------------------------------
            # PermissionRequest fires at the approval gate: a hook may
            # auto-approve (modify with needs_approval=False), auto-deny, or
            # escalate (require_approval forces the human gate even when
            # skip_approval or the default would not). PreToolUse fires next:
            # it may mutate args (re-injected with security-critical params
            # afterward) or deny, and can escalate to approval but NOT
            # auto-approve (a hook may tighten but never widen a boundary).
            # Both are opt-in; zero overhead without config/hooks.json.
            hook_mgr = get_hook_manager()
            _hook_denied_result: Optional[ToolResult] = None
            # A PermissionRequest auto-approval is scoped to the arguments that hook
            # inspected. If a later PreToolUse hook rewrites those arguments, the
            # approval no longer covers what will actually run, so it is revoked and
            # the gate falls back to the pre-hook decision.
            _perm_auto_approved = False
            # A hook that escalates to "ask" wants a person to look at this
            # call. The user's auto-approve switch, on the server or in the
            # browser, does not answer it.
            _hook_forced_approval = False
            _needs_approval_before_hooks = bool(needs_approval)
            if hook_mgr is not None:
                _sc = {
                    "session_id": session_context.get("session_id"),
                    "user_email": session_context.get("user_email"),
                    "compliance_level": session_context.get("compliance_level"),
                }
                if hook_mgr.has_hooks(HookEvent.PERMISSION_REQUEST):
                    perm_outcome = await hook_mgr.run_event(
                        HookEvent.PERMISSION_REQUEST,
                        {
                            **_hook_tool_identity(tool_call.function.name),
                            "tool_args": dict(filtered_args),
                            "tool_call_id": tool_call.id,
                            "needs_approval": bool(needs_approval),
                            "allow_edit": allow_edit,
                            "admin_required": admin_required,
                        },
                        session_context=_sc,
                        matcher_value=tool_call.function.name,
                    )
                    if perm_outcome.verdict == "deny":
                        _hook_denied_result = ToolResult(
                            tool_call_id=tool_call.id,
                            content=f"Tool blocked by policy hook: {perm_outcome.reason}",
                            success=False, error=perm_outcome.reason,
                        )
                    else:
                        if perm_outcome.modified and isinstance(perm_outcome.payload.get("tool_args"), dict):
                            filtered_args = _filter_args_to_schema(
                                inject_context_into_args(
                                    perm_outcome.payload["tool_args"], session_context,
                                    tool_call.function.name, tool_manager,
                                ),
                                tool_call.function.name, tool_manager,
                            )
                            display_args = _sanitize_args_for_ui(dict(filtered_args))
                            arguments_were_edited = True
                        if perm_outcome.verdict == "require_approval":
                            # Force the gate, but do NOT raise admin_required: that
                            # would turn "ask the user" into "only an admin may
                            # approve", which a non-admin user cannot satisfy. The
                            # tool's own admin_required stays authoritative.
                            needs_approval = True
                            _hook_forced_approval = True
                        elif perm_outcome.modified and perm_outcome.payload.get("needs_approval") is False:
                            needs_approval = False
                            _perm_auto_approved = True

                if _hook_denied_result is None and hook_mgr.has_hooks(HookEvent.PRE_TOOL_USE):
                    pre_outcome = await hook_mgr.run_event(
                        HookEvent.PRE_TOOL_USE,
                        {
                            **_hook_tool_identity(tool_call.function.name),
                            "tool_args": dict(filtered_args),
                            "tool_call_id": tool_call.id,
                        },
                        session_context=_sc,
                        matcher_value=tool_call.function.name,
                    )
                    if pre_outcome.verdict == "deny":
                        _hook_denied_result = ToolResult(
                            tool_call_id=tool_call.id,
                            content=f"Tool blocked by policy hook: {pre_outcome.reason}",
                            success=False, error=pre_outcome.reason,
                        )
                    else:
                        if pre_outcome.modified and isinstance(pre_outcome.payload.get("tool_args"), dict):
                            filtered_args = _filter_args_to_schema(
                                inject_context_into_args(
                                    pre_outcome.payload["tool_args"], session_context,
                                    tool_call.function.name, tool_manager,
                                ),
                                tool_call.function.name, tool_manager,
                            )
                            display_args = _sanitize_args_for_ui(dict(filtered_args))
                            arguments_were_edited = True
                            if _perm_auto_approved:
                                # The arguments the PermissionRequest hook approved
                                # are not the arguments that will run; revoke the
                                # auto-approval rather than let rewritten args
                                # inherit it.
                                logger.info(
                                    "Tool %s: PreToolUse rewrote arguments after a "
                                    "PermissionRequest auto-approval; revoking it",
                                    tool_call.function.name,
                                )
                                needs_approval = _needs_approval_before_hooks
                        if pre_outcome.verdict == "require_approval":
                            # As above: escalate to the gate without escalating to
                            # admin-only.
                            needs_approval = True
                            _hook_forced_approval = True

            if _hook_denied_result is not None:
                await event_notifier.notify_tool_error(tool_call, _hook_denied_result.error or "blocked", update_callback)
                return _finalize_span(_hook_denied_result)

            # The browser used to be the only thing that could answer a
            # user-level approval. Once the turn has opted in, approve here
            # so closing the page cannot park the run on the gate. Admin
            # mandated tools, calls a policy hook escalated to "ask", and
            # tools a launched child still has to ask about keep the wait
            # below. The same verdict goes out on the approval frame, so the
            # browser's auto-approve does not answer what the server kept.
            user_auto_approvable = (
                not admin_required
                and not _hook_forced_approval
                and user_switch_covers_turn()
            )
            auto_approval_source = (
                server_auto_approval_source(session_context, tool_call.function.name)
                if needs_approval and user_auto_approvable
                else None
            )
            if auto_approval_source is not None:
                # `source` says which choice answered: the switch, or this
                # tool set to Always allow (#1310). Known gap: this log line,
                # the span attribute and the `tool_auto_approved` metric cover
                # server-side auto-approvals only. When the open page answers
                # instead (the frame said auto_approvable but the server had
                # not yet seen the user's switch or list, for example just
                # after a toggle), the call comes back as an ordinary approval
                # response and is not counted or tagged here.
                logger.info(
                    "Tool %s auto-approved on the server for user %s "
                    "(source=%s, run_id=%s, conversation_id=%s); no client is required",
                    sanitize_for_logging(tool_call.function.name),
                    sanitize_for_logging(session_context.get("user_email") or ""),
                    auto_approval_source,
                    sanitize_for_logging(identity.get("run_id") or ""),
                    sanitize_for_logging(session_context.get("conversation_id") or ""),
                )
                set_attrs(span, {"auto_approval_source": auto_approval_source})
                log_metric(
                    "tool_auto_approved",
                    session_context.get("user_email"),
                    tool_name=tool_call.function.name,
                    source=auto_approval_source,
                )
                needs_approval = False

            # If approval is required, request it from the user
            if needs_approval:
                logger.info(f"Tool {tool_call.function.name} requires approval (admin_required={admin_required})")

                # Register the request *before* the frame goes out. A client
                # that answers immediately -- auto-approve for a conversation
                # it is not displaying (issue #884) -- can otherwise reply
                # before the request exists, the reply is dropped, and the run
                # waits for an answer that already arrived.
                approval_manager = get_approval_manager()
                request = approval_manager.create_approval_request(
                    tool_call.id,
                    tool_call.function.name,
                    filtered_args,
                    allow_edit,
                    user_email=session_context.get("user_email", ""),
                    invocation_id=identity.get("invocation_id"),
                    run_id=identity.get("run_id"),
                )

                # Send the approval request and wait for the answer. Both exits unwind
                # through the finally: cancellation (user Stop, or the run
                # wall-clock sweeper) goes through the wait, and a raising
                # update callback goes through the send -- so the pending
                # request, and the filtered_args it holds, never leak for the
                # process lifetime. With TOOL_APPROVAL_TIMEOUT_SECONDS=0 the
                # wait is indefinite, so cancellation is the *only* exit from
                # the wait and this is the only cleanup that runs.
                response = None
                expired = False
                try:
                    if update_callback:
                        await update_callback({
                            "type": "tool_approval_request",
                            "tool_call_id": tool_call.id,
                            "tool_name": tool_call.function.name,
                            "arguments": display_args,
                            "allow_edit": allow_edit,
                            "admin_required": admin_required,
                            # False when the user's auto-approve switch must
                            # not answer this request: an admin-required
                            # tool, a hook escalation, or a launched child.
                            "auto_approvable": user_auto_approvable,
                        })

                    try:
                        response = await wait_for_shared_approval(
                            request,
                            resolve_approval_timeout(),
                            approval_storage_key(
                                identity.get("invocation_id"),
                                tool_call.id,
                                session_context.get("user_email"),
                            ),
                        )
                    except asyncio.TimeoutError:
                        # Only the wait can mean this: the send failing with
                        # a timeout is a transport problem, not an approval
                        # that timed out, and must not be reported as one.
                        # A response that landed in the shared store during
                        # the wait wins over the timeout.
                        logger.warning(f"Approval timeout for tool {tool_call.function.name}")
                        settled = await _claim_approval_timeout(identity, tool_call.id)
                        if settled.get("already_resolved"):
                            response = {
                                "approved": bool(settled.get("approved")),
                                "arguments": settled.get("arguments"),
                                "reason": settled.get("reason"),
                            }
                        else:
                            expired = True
                finally:
                    # Drop this request only. A bare tool_call_id cleanup would
                    # also drop the other pending call_0 when this one was the
                    # second-to-last match.
                    owner = session_context.get("user_email", "")
                    storage_key = getattr(request, "storage_key", None)
                    if storage_key:
                        approval_manager.cleanup_request(storage_key, user_email=owner)
                    elif tool_call.id:
                        approval_manager.cleanup_request(tool_call.id, user_email=owner)
                    # No second cleanup by invocation id: when the storage key
                    # differs, that invocation key belongs to another request.

                if expired or response is None:
                    await _emit_approval_settlement(
                        update_callback, identity, tool_call,
                        "Approval timeout", "expired",
                    )
                    return _finalize_span(ToolResult(
                        tool_call_id=tool_call.id,
                        content="Tool execution timed out waiting for user approval",
                        success=False,
                        error="Approval timeout"
                    ))

                if not response["approved"]:
                    # Tool was rejected
                    reason = response.get("reason", "User rejected the tool call")
                    logger.info(f"Tool {tool_call.function.name} rejected by user: {reason}")
                    await _emit_approval_settlement(
                        update_callback, identity, tool_call, reason, "rejected",
                    )
                    return _finalize_span(ToolResult(
                        tool_call_id=tool_call.id,
                        content=f"Tool execution rejected by user: {reason}",
                        success=False,
                        error=reason
                    ))

                # Use potentially edited arguments
                if allow_edit and response.get("arguments"):
                    edited_args = response["arguments"]
                    # Check if arguments actually changed by comparing with what we sent (display_args)
                    if not _same_arguments(edited_args, original_display_args):
                        arguments_were_edited = True
                        logger.info(f"User edited arguments for tool {tool_call.function.name}")

                        # SECURITY: Re-apply security injections after user edits
                        # This ensures _atlas_user and other security-critical parameters cannot be tampered with
                        re_injected_args = inject_context_into_args(
                            edited_args,
                            session_context,
                            tool_call.function.name,
                            tool_manager
                        )

                        # Re-filter to schema to ensure only valid parameters
                        filtered_args = _filter_args_to_schema(
                            re_injected_args,
                            tool_call.function.name,
                            tool_manager
                        )
                        display_args = _sanitize_args_for_ui(dict(filtered_args))
                    else:
                        # No actual changes, but response included arguments - keep original filtered_args
                        logger.debug(f"Arguments returned unchanged for tool {tool_call.function.name}")

            # Fencing (#1128): a replica that lost the run's lease -- frozen
            # past it, or cut off from Redis -- must not start a side effect
            # another replica has already declared interrupted. Raises
            # CancelledError, so the run unwinds like a stopped turn.
            await ensure_current_run_may_act()

            # Send tool start notification with sanitized args
            await event_notifier.notify_tool_start(
                tool_call, display_args, update_callback, tool_manager=tool_manager
            )
            # Again right before the side effect: the start notification can
            # block, or its own projection write can discover the fence.
            await ensure_current_run_may_act()

            # Create tool call object and execute with filtered args only
            tool_call_obj = ToolCall(
                id=tool_call.id,
                name=tool_call.function.name,
                arguments=filtered_args
            )

            result = await tool_manager.execute_tool(
                tool_call_obj,
                context={
                    "session_id": session_context.get("session_id"),
                    "user_email": session_context.get("user_email"),
                    "conversation_id": session_context.get("conversation_id"),
                    "factory": getattr(tool_manager, "app_factory", None),
                    "launch_discovery": session_context.setdefault("launch_discovery", {}),
                    # Carry the request's selected RAG data sources so tools that
                    # consult them (e.g. atlas_rag_query) honor the user's UI
                    # selection instead of falling back to all authorized sources.
                    # Both agent mode and tools mode reach execute_tool() here, so
                    # this is the single place that must forward it.
                    "selected_data_sources": session_context.get("selected_data_sources"),
                    # Trusted, server-side compliance level for this turn so RAG
                    # tools enforce compliance as a hard boundary. Sourced from
                    # the session (not tool arguments), so a model cannot change
                    # or remove it.
                    "compliance_level": session_context.get("compliance_level"),
                    # Whether this turn's transcript is kept off the server.
                    # atlas_launch_subagent refuses to start a sub-conversation from an
                    # incognito turn, since the child would persist one (#925).
                    "incognito": session_context.get("incognito", False),
                    # pass update callback so MCP client can emit progress
                    "update_callback": update_callback,
                    # Per-turn scratchpad (agent mode only) that the built-in
                    # sleep tool uses to bound a turn's cumulative wait.
                    TURN_BUDGET_KEY: session_context.get(TURN_BUDGET_KEY),
                    # Per-turn citation numbering (issue #874). atlas_search
                    # registers every document it returns so the same document
                    # keeps one number across every search in the turn, and the
                    # turn's owner can publish the list when the turn closes.
                    CITATION_REGISTER_KEY: session_context.get(CITATION_REGISTER_KEY),
                }
            )

            # Capture the raw tool output for telemetry *before* we mutate
            # result.content with an edit_note — the edit note inlines
            # executed arguments (per the existing LLM-context contract),
            # which would otherwise leak into the span's output_preview.
            raw_output_for_telemetry = (
                result.content if isinstance(result.content, str) else str(result.content)
            )

            # PostToolUse hook (GH #713): a hook may transform/redact the result
            # before it reaches the model/UI, or deny (replace with an error
            # result). Observability-default fail-open so a broken audit hook
            # does not kill the turn. Security-critical result fields are not
            # re-injected (results have none); a hook can only narrow content.
            if hook_mgr is not None and hook_mgr.has_hooks(HookEvent.POST_TOOL_USE):
                post_outcome = await hook_mgr.run_event(
                    HookEvent.POST_TOOL_USE,
                    {
                        **_hook_tool_identity(tool_call.function.name),
                        "tool_args": dict(filtered_args),
                        "tool_call_id": tool_call.id,
                        "result_content": result.content if isinstance(result.content, str) else str(result.content),
                        "result_success": bool(result.success),
                        "result_error": result.error,
                    },
                    session_context={
                        "session_id": session_context.get("session_id"),
                        "user_email": session_context.get("user_email"),
                        "compliance_level": session_context.get("compliance_level"),
                    },
                    matcher_value=tool_call.function.name,
                )
                if post_outcome.verdict == "deny":
                    result = ToolResult(
                        tool_call_id=tool_call.id,
                        content=f"Tool result blocked by policy hook: {post_outcome.reason}",
                        success=False, error=post_outcome.reason,
                    )
                    raw_output_for_telemetry = result.content
                elif post_outcome.modified:
                    new_content = post_outcome.payload.get("result_content")
                    if isinstance(new_content, str):
                        result.content = new_content
                        raw_output_for_telemetry = new_content
                    new_success = post_outcome.payload.get("result_success")
                    if isinstance(new_success, bool):
                        result.success = new_success

            # If arguments were edited, prepend a note to the result for LLM context
            if arguments_were_edited:
                edit_note = (
                    f"[IMPORTANT: The user manually edited the tool arguments before execution. "
                    f"Security-critical parameters (like _atlas_user) were re-injected by the system and cannot be modified. "
                    f"The ACTUAL arguments executed were: {json.dumps(filtered_args)}. "
                    f"Your response must reflect these arguments as the user's true intent.]\\n\\n"
                )
                if isinstance(result.content, str):
                    result.content = edit_note + result.content
                else:
                    # If content is not a string, convert and prepend
                    result.content = edit_note + str(result.content)

            # Send tool complete notification. Canvas reads these arguments
            # for the document it stores. ``parsed_args`` is the model's
            # original request; an approval edit or a hook rewrite lives in
            # ``filtered_args``, which is what just ran.
            await event_notifier.notify_tool_complete(tool_call, result, filtered_args, update_callback)

            set_attrs(span, {"args_edited": bool(arguments_were_edited)})
            return _finalize_span(result, telemetry_content=raw_output_for_telemetry)

        except AuthenticationRequiredException as auth_err:
            # Special handling for authentication required - send OAuth redirect info
            logger.info(f"Tool {tool_call.function.name} requires authentication for server {auth_err.server_name}")

            # Send authentication required notification with OAuth URL
            if update_callback:
                await update_callback({
                    "type": "auth_required",
                    "tool_call_id": tool_call.id,
                    "tool_name": tool_call.function.name,
                    "server_name": auth_err.server_name,
                    "auth_type": auth_err.auth_type,
                    "oauth_start_url": auth_err.oauth_start_url,
                    "message": auth_err.message,
                })
                # The live UI has no auth_required handler (the event targets
                # the reconnect flow), so also emit the terminal tool_error it
                # does handle -- otherwise the tool row spins in "calling"
                # forever. The persistence recorder treats both as terminal
                # for the same tool_call_id, so this does not duplicate the
                # persisted row.
                await event_notifier.notify_tool_error(
                    tool_call, f"Authentication required: {auth_err.message}", update_callback
                )

            # Return error result with auth info
            return _finalize_span(ToolResult(
                tool_call_id=tool_call.id,
                content=f"Authentication required: {auth_err.message}",
                success=False,
                error=str(auth_err),
                meta_data={
                    "auth_required": True,
                    "server_name": auth_err.server_name,
                    "auth_type": auth_err.auth_type,
                    "oauth_start_url": auth_err.oauth_start_url,
                }
            ))

        except Exception as e:
            logger.error(f"Error executing tool {tool_call.function.name}: {e}")

            # Send tool error notification
            await event_notifier.notify_tool_error(tool_call, str(e), update_callback)

            # Return error result instead of raising
            return _finalize_span(ToolResult(
                tool_call_id=tool_call.id,
                content=f"Tool execution failed: {str(e)}",
                success=False,
                error=str(e)
            ))


def _filter_args_to_schema(parsed_args: Dict[str, Any], tool_name: str, tool_manager) -> Dict[str, Any]:
    """Return only arguments that are explicitly declared in the tool schema.

    If schema can't be retrieved, fall back to dropping known injected extras
    like original_* and file_url(s) to avoid Pydantic validation errors.
    """
    try:
        tools_schema = tool_manager.get_tools_schema([tool_name], UNSCOPED) if tool_manager else []
        found_schema = False
        allowed: set[str] = set()
        for tool_schema in tools_schema or []:
            if tool_schema.get("function", {}).get("name") == tool_name:
                params = tool_schema.get("function", {}).get("parameters", {})
                props = params.get("properties", {}) or {}
                allowed = set(props.keys())
                found_schema = True
                break

        # If we found the tool's schema, filter to allowed keys only
        # (even if allowed is empty - meaning no parameters expected)
        if found_schema:
            return {k: v for k, v in (parsed_args or {}).items() if k in allowed}
    except Exception:
        # Fall through to conservative filtering
        pass

    # Conservative fallback: drop common injected extras if schema unavailable
    drop_prefixes = ("original_",)
    drop_keys = {"file_url", "file_urls"}
    return {k: v for k, v in (parsed_args or {}).items()
            if not any(k.startswith(p) for p in drop_prefixes) and k not in drop_keys}


def _sanitize_args_for_ui(args: Dict[str, Any]) -> Dict[str, Any]:
    """Sanitize arguments before emitting to UI.

    - Reduce any filename(s) to clean basenames (no query/token, no internal prefixes)
    - Avoid leaking full download URLs or tokens to regular users in the chat UI
    """
    cleaned = dict(args or {})

    # Single filename
    if isinstance(cleaned.get("filename"), str):
        cleaned["filename"] = _sanitize_filename_value(cleaned["filename"])

    # Multiple filenames
    if isinstance(cleaned.get("file_names"), list):
        cleaned["file_names"] = [
            _sanitize_filename_value(x) if isinstance(x, str) else x
            for x in cleaned["file_names"]
        ]

    # If a tool schema (unexpectedly) exposes file_url(s), sanitize for display too
    if isinstance(cleaned.get("file_url"), str):
        cleaned["file_url"] = _sanitize_filename_value(cleaned["file_url"])  # show just name
    if isinstance(cleaned.get("file_urls"), list):
        cleaned["file_urls"] = [
            _sanitize_filename_value(x) if isinstance(x, str) else x
            for x in cleaned["file_urls"]
        ]

    return cleaned


def prepare_tool_arguments(tool_call, session_context: Dict[str, Any], tool_manager=None) -> Dict[str, Any]:
    """
    Process and prepare tool arguments with all injections and transformations.

    Pure function that transforms arguments based on context and tool schema.
    """
    logger.debug("Entering prepare_tool_arguments")
    # Parse raw arguments
    raw_args = getattr(tool_call.function, "arguments", {})
    if isinstance(raw_args, dict):
        parsed_args = raw_args
    else:
        if raw_args is None or raw_args == "":
            parsed_args = {}
        else:
            try:
                parsed_args = json.loads(raw_args)
                if not isinstance(parsed_args, dict):
                    parsed_args = {"_value": parsed_args}
            except Exception:
                # Attempt to repair truncated JSON (e.g., missing braces)
                repaired = _try_repair_json(raw_args)
                if repaired is not None:
                    logger.info(
                        "Repaired truncated tool arguments for %s",
                        getattr(tool_call.function, "name", "<unknown>"),
                    )
                    parsed_args = repaired
                else:
                    # Running with {} is the silent-wrong-answer case this whole
                    # guard exists to prevent: for a tool whose parameters are
                    # all optional it succeeds and returns a plausible result for
                    # a request the user never made. Fail the call instead --
                    # execute_single_tool turns this into a failed ToolResult, so
                    # the model is told and can reissue.
                    name = getattr(tool_call.function, "name", "<unknown>")
                    logger.warning(
                        "Failed to parse tool arguments as JSON for %s. Raw: %r",
                        name, raw_args,
                    )
                    raise ToolError(
                        f"The arguments for '{name}' were not valid JSON, so the "
                        "tool was not run."
                    )

    # Inject _atlas_user and file URL mappings with schema awareness
    return inject_context_into_args(parsed_args, session_context, tool_call.function.name, tool_manager)


def inject_context_into_args(parsed_args: Dict[str, Any], session_context: Dict[str, Any], tool_name: str = None, tool_manager=None) -> Dict[str, Any]:
    """
    Inject _atlas_user and file URL mappings into tool arguments.

    Pure function that adds context without side effects.
    Only injects _atlas_user if the tool schema defines an _atlas_user parameter.

    If BACKEND_PUBLIC_URL is configured, uses absolute URLs for file downloads.
    """
    if not isinstance(parsed_args, dict):
        return parsed_args

    try:
        user_email = session_context.get("user_email")
        if user_email and tool_manager and tool_accepts_atlas_user(tool_name, tool_manager):
            parsed_args["_atlas_user"] = user_email

        # Inject _mcp_data if the tool schema declares it
        if tool_manager and tool_accepts_mcp_data(tool_name, tool_manager):
            parsed_args["_mcp_data"] = build_mcp_data(tool_manager, user_email)

        # Provide URL hints for filename/file_names fields
        files_ctx = session_context.get("files", {})

        def to_url(key: str) -> str:
            # Use tokenized URL so tools can fetch without cookies
            return create_download_url(key, user_email)

        # Handle single filename (strict: only "filename" key)
        if "filename" in parsed_args and isinstance(parsed_args["filename"], str):
            fname = parsed_args["filename"]
            ref = files_ctx.get(fname)
            if ref and ref.get("key"):
                url = to_url(ref["key"])
                # SECURITY: tokenized URLs can contain secrets; do not log them.
                logger.debug(
                    "Rewriting filename argument to tokenized URL (filename=%s)",
                    _sanitize_filename_value(fname),
                )
                parsed_args.setdefault("original_filename", fname)
                parsed_args["filename"] = url
                parsed_args.setdefault("file_url", url)

        # Handle multiple filenames (strict: only "file_names" key)
        if "file_names" in parsed_args and isinstance(parsed_args["file_names"], list):
            urls = []
            originals = []
            for fname in parsed_args["file_names"]:
                if not isinstance(fname, str):
                    continue
                originals.append(fname)
                ref = files_ctx.get(fname)
                if ref and ref.get("key"):
                    urls.append(to_url(ref["key"]))
                else:
                    urls.append(fname)
            if urls:
                logger.debug("Rewriting file_names arguments to tokenized URLs (count=%d)", len(urls))
                parsed_args.setdefault("original_file_names", originals)
                parsed_args["file_names"] = urls
                parsed_args.setdefault("file_urls", urls)

    except Exception as inj_err:
        logger.warning(f"Non-fatal: failed to inject tool args: {inj_err}")

    return parsed_args


def build_files_manifest(session_context: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """
    Build ephemeral files manifest for LLM context.

    Pure function that creates manifest from session context.
    """
    files_ctx = session_context.get("files", {})
    if not files_ctx:
        return None

    file_list = "\n".join(f"- {name}" for name in sorted(files_ctx.keys()))
    return {
        "role": "system",
        "content": (
            "Available session files:\n"
            f"{file_list}\n\n"
            "(You can ask to open or analyze any of these by name. "
            "Large contents are not fully in this prompt unless user or tools provided excerpts.)"
        )
    }
