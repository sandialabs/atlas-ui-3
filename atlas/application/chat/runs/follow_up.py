"""The ``atlas_follow_up_subagent`` built-in tool: talking back to a sub-conversation.

``atlas_launch_subagent`` starts a sub-conversation and hands back a handle; the
observation tools (``atlas_get_subagent_runs``, ``atlas_get_subagent_result``) let the launching
conversation read what it said. This closes the loop: the launching
conversation can send the sub-conversation its next message -- a correction,
a clarifying question, the next step -- without starting over in a fresh child
that has forgotten everything.

A follow-up is a new run on the child's *existing* conversation id. The chat
service hydrates that conversation's stored history before the turn, so the
child sees its whole transcript, and the reply lands in the same conversation
in the user's history. Everything else is the launch path, shared through
``_start_child_run``: the same re-authorization, approval rule, limits and
atomic admission.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

from atlas.application.chat.runs.launcher import (
    MAX_PROMPT_CHARS,
    LaunchRefused,
    _report_unavailable_child_tools,
    _require_text,
    _scoped_children,
    _start_child_run,
    resolve_model,
)
from atlas.application.chat.runs.registry import RunStatus, get_run_registry
from atlas.core.log_sanitizer import sanitize_for_logging
from atlas.domain.messages.models import ToolResult
from atlas.modules.mcp_tools.atlas_server import launch_tool_enabled

__all__ = ["execute_follow_up_tool", "follow_up_sub_conversation"]

logger = logging.getLogger(__name__)


def _revalidate_saved_workspace(
    factory: Any, spec: Dict[str, Any], user_email: str
) -> Dict[str, Any]:
    """The child's saved workspace, resolved against the caller's access *now*.

    A follow-up runs on the workspace the child was launched under -- the model
    never re-chooses one -- so the saved id is re-resolved here the way
    ``atlas_launch_subagent`` resolves the workspace it is handed: scoped to the caller
    at the repository, so a workspace deleted, revoked, or reassigned since the
    launch is simply not found. Unlike the launch lookup there is no name
    fallback: a follow-up continues the child under its saved workspace or not
    at all, and a workspace deleted and recreated under the same name is a
    *different* workspace (a different id) that must not be picked up silently.

    Only the resolved identity is returned. The workspace's current *config* is
    deliberately not read: the follow-up's tools and data sources come from the
    saved launch spec, re-filtered through the caller's access, so selections
    added to the workspace since the launch cannot widen the child.
    """
    repository = getattr(factory, "workspace_repository", None)
    if repository is None:
        raise LaunchRefused(
            "Sub-conversations are unavailable: workspaces are not configured.",
            code="unavailable",
        )
    workspace_id = spec.get("workspace_id")
    if not isinstance(workspace_id, str) or not workspace_id.strip():
        # Every launch records the workspace id, so a spec without one cannot
        # have this guarantee checked -- fail closed rather than continue on an
        # unverifiable workspace.
        raise LaunchRefused(
            "That sub-conversation cannot be continued: the workspace it was "
            "launched under is no longer known. Launch a new sub-conversation "
            "instead.",
            code="not_continuable",
        )
    saved_name = spec.get("workspace_name") or workspace_id
    try:
        workspace = repository.get_workspace(workspace_id, user_email)
    except Exception:
        logger.warning(
            "Workspace re-validation failed during atlas_follow_up_subagent", exc_info=True
        )
        raise LaunchRefused(
            f"The workspace '{saved_name}' that sub-conversation was launched "
            "under could not be checked just now, so it cannot be continued. "
            "Try again, or launch a new sub-conversation.",
            code="unavailable",
        )
    if workspace is None:
        # The saved name is not a leak: it is in the launch/follow-up handle
        # the caller already saw, and the lookup is scoped to this caller, so
        # "not found" covers deleted, revoked, and reassigned alike without
        # revealing which.
        raise LaunchRefused(
            f"The workspace '{saved_name}' that sub-conversation was launched "
            "under is no longer available to you -- it was deleted, or its "
            "access was revoked, since the launch -- so the sub-conversation "
            "cannot be continued. Launch a new sub-conversation with a "
            "workspace you can currently access (atlas_discover_subagent_options "
            "lists them).",
            code="workspace_not_found",
        )
    return workspace


async def follow_up_sub_conversation(
    arguments: Dict[str, Any],
    context: Optional[Dict[str, Any]],
    *,
    factory: Any = None,
) -> Dict[str, Any]:
    """Send the next user turn to a sub-conversation; return the new run's handle.

    The follow-up is a new run on the child's *existing* conversation id, so
    the chat service hydrates the child's stored history before the turn and
    the reply lands in the same transcript. It runs on the launch spec the
    child was started with -- the model never re-chooses the workspace or
    model -- but every part of that spec is re-checked against the caller's
    access now, exactly as a launch would be: a follow-up can only narrow
    what the sub-conversation may touch, never widen it.

    Like ``atlas_launch_subagent`` it returns as soon as the run is admitted.
    """
    if factory is None:
        from atlas.infrastructure.app_factory import app_factory as factory

    config_manager = factory.get_config_manager()
    app_settings = getattr(config_manager, "app_settings", None)
    if not launch_tool_enabled(app_settings):
        raise LaunchRefused(
            "Sub-conversations are disabled in this deployment "
            "(FEATURE_ATLAS_LAUNCH_ENABLED)."
        )

    user_email = (context or {}).get("user_email")
    if not user_email:
        raise LaunchRefused("Sub-conversations require an authenticated user.")

    if (context or {}).get("incognito"):
        # Same reason a launch is refused: the follow-up and its reply are
        # written to the sub-conversation's saved transcript.
        raise LaunchRefused(
            "Sub-conversations cannot be continued from an incognito or "
            "local-save conversation, because the sub-conversation's "
            "transcript has to be saved on the server."
        )

    run_id = _require_text(arguments, "run_id")
    message = _require_text(arguments, "message")
    if len(message) > MAX_PROMPT_CHARS:
        raise LaunchRefused(
            f"'message' is too long ({len(message)} characters); the limit is "
            f"{MAX_PROMPT_CHARS}. Summarize it for the sub-conversation."
        )

    # Scoped exactly like ``atlas_get_subagent_result``: only direct children of this
    # conversation, owned by this user. A guessed or foreign run id gets the
    # same answer as an unknown one.
    children = _scoped_children(context)
    addressed = next((record for record in children if record.run_id == run_id), None)
    if addressed is None:
        raise LaunchRefused(
            "That run is not a sub-conversation of this conversation, or it "
            "has expired (sub-conversations are kept for about 30 minutes "
            "after they finish). Use a current run_id from atlas_get_subagent_runs, or "
            "launch a new sub-conversation."
        )
    # Continue from the sub-conversation's *latest* run, whichever of its run
    # ids was passed: the latest carries the narrowest spec, and an older run
    # id must not resurrect a tool an earlier follow-up already dropped.
    target = max(
        (r for r in children if r.conversation_id == addressed.conversation_id),
        key=lambda r: r.created_at,
    )

    registry = get_run_registry()
    active = registry.active_for_conversation(target.conversation_id, user_email)
    if active is not None and active.status is RunStatus.WAITING_FOR_INPUT:
        # Polling would never end: the child is paused on the *user*, not on
        # its own work.
        raise LaunchRefused(
            f"Sub-conversation {active.conversation_id} is waiting for the user "
            f"({active.waiting_on or 'input'}) and cannot take a follow-up until "
            "they answer it in that conversation. Tell the user, rather than "
            "waiting for it."
        )
    if active is not None:
        raise LaunchRefused(
            f"Sub-conversation {target.conversation_id} is still working (run "
            f"{active.run_id}, status {active.status.value}). Wait for it with "
            "atlas_sleep and check atlas_get_subagent_result before sending a follow-up."
        )

    if not any(
        r.status is RunStatus.COMPLETED
        for r in children
        if r.conversation_id == target.conversation_id
    ):
        # Failed or cancelled before its first save: there is no transcript
        # to continue, so a follow-up would start an empty conversation with
        # neither the launch prompt nor a prior reply.
        raise LaunchRefused(
            "That sub-conversation never completed a turn, so there is nothing "
            "to follow up on. Launch a new sub-conversation instead."
        )

    spec = target.launch_spec
    if not spec:
        raise LaunchRefused(
            "That sub-conversation cannot be continued: what it was launched "
            "with is no longer known. Launch a new one instead."
        )

    compliance_level = (context or {}).get("compliance_level")
    if compliance_level != spec.get("compliance_level"):
        # The child's conversation was recorded under the level it was
        # launched at, and the chat service refuses a turn at any other level.
        # Saying so here beats a run that fails on its first step.
        raise LaunchRefused(
            "This conversation's compliance level has changed since that "
            "sub-conversation was launched, so it cannot be continued from "
            "here. Launch a new sub-conversation instead."
        )

    model_name = spec["model"]
    # The workspace is the one part of the launch spec nothing downstream
    # re-checks (the chat service treats ``workspace_id`` as advisory), so the
    # saved id is resolved against the caller's access *now* -- the same
    # caller-scoped lookup a launch goes through. It is the capability surface
    # the child continues to run under, and it must still exist and still be
    # this user's; otherwise the follow-up is refused here, before anything is
    # admitted.
    workspace = _revalidate_saved_workspace(factory, spec, user_email)
    await resolve_model(config_manager, model_name, user_email)

    record, new_spec, admin_gated = await _start_child_run(
        factory=factory,
        config_manager=config_manager,
        context=context,
        user_email=user_email,
        conversation_id=target.conversation_id,
        model=model_name,
        prompt=message,
        selected_tools=list(spec.get("tools") or []),
        data_sources=list(
            spec.get("requested_data_sources", spec.get("data_sources")) or []
        ),
        workspace_id=workspace.get("id") or spec.get("workspace_id"),
        workspace_name=workspace.get("name") or spec.get("workspace_name"),
        # The conversation keeps the name its launch prompt gave it.
        title=target.title,
        no_tools_message=(
            "None of the tools that sub-conversation was launched with are "
            "still available to you, so it cannot be continued. Launch a new "
            "sub-conversation with a workspace that has tools, or do the work "
            "in this conversation."
        ),
    )

    logger.info(
        "atlas_follow_up_subagent started run %s on conversation %s (after run %s) for %s",
        record.run_id,
        sanitize_for_logging(record.conversation_id),
        sanitize_for_logging(target.run_id),
        sanitize_for_logging(user_email),
    )

    handle: Dict[str, Any] = {
        "run_id": record.run_id,
        "conversation_id": record.conversation_id,
        "previous_run_id": target.run_id,
        "status": record.status.value,
        "workspace": new_spec["workspace_name"],
        "model": model_name,
        "tools": new_spec["tools"],
        "data_sources": new_spec["data_sources"],
        # Sources the sub-conversation was launched with that this turn could
        # not authorize -- access lost, or discovery unavailable right now.
        # Each later follow-up retries them.
        "data_sources_unavailable": [
            source
            for source in new_spec["requested_data_sources"]
            if source not in new_spec["data_sources"]
        ],
        "depth": record.depth,
        "parent_run_id": record.parent_run_id,
        "tools_needing_approval": admin_gated,
    }
    await _report_unavailable_child_tools(handle, new_spec, context)
    return handle


async def execute_follow_up_tool(
    tool_call: Any, context: Optional[Dict[str, Any]]
) -> ToolResult:
    """``atlas_follow_up_subagent`` as the tool manager calls it.

    Refusals come back as unsuccessful results, as for ``atlas_launch_subagent``: "still
    working" or "not one of yours" is something the model can act on.
    """
    arguments = getattr(tool_call, "arguments", None) or {}
    if not isinstance(arguments, dict):
        arguments = {}
    try:
        handle = await follow_up_sub_conversation(
            arguments, context, factory=(context or {}).get("factory")
        )
    except LaunchRefused as e:
        return ToolResult(
            tool_call_id=getattr(tool_call, "id", None),
            content=str(e),
            success=False,
            error=str(e),
        )
    except Exception as e:  # pragma: no cover - defensive
        logger.error("atlas_follow_up_subagent failed unexpectedly: %s", e, exc_info=True)
        message = "The follow-up could not be sent due to an internal error."
        return ToolResult(
            tool_call_id=getattr(tool_call, "id", None),
            content=message,
            success=False,
            error=message,
        )

    summary = (
        f"Sent the follow-up to sub-conversation {handle['conversation_id']}; "
        f"it is answering as run {handle['run_id']}. This call did not wait "
        "for the reply -- read it with atlas_get_subagent_result using that run_id.\n"
        + (
            "Only these tools will pause for approval until the user opens "
            f"that conversation (its other tools run without asking): {', '.join(handle['tools_needing_approval'])}.\n"
            if handle["tools_needing_approval"]
            else ""
        )
        + (
            "These data sources could not be authorized for this turn: "
            f"{', '.join(handle['data_sources_unavailable'])}.\n"
            if handle["data_sources_unavailable"]
            else ""
        )
        + json.dumps(handle)
    )
    return ToolResult(
        tool_call_id=getattr(tool_call, "id", None),
        content=summary,
        success=True,
    )
