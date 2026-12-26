"""The ``atlas_launch_subagent`` built-in tool: a conversation starting conversations (#925).

ATLAS already had the two hard halves of subagents. Issue #884 gave it a run
registry that owns several concurrent runs on one connection, and #915 made
run-scoped event tagging a single authority, so a run's output routes back to
its own conversation instead of whichever one is on screen. What was missing
was a way for the *model* to start one. This module is that way.

The contract, decided on the issue:

* **Three inputs.** ``workspace``, ``model``, ``prompt``. The workspace is the
  child's whole capability surface -- its tools *and* its data sources -- so
  the thing that decides what a sub-conversation may touch is something the
  user already configures and can audit, not a list the model assembles.
* **A handle, not an answer.** ``atlas_launch_subagent`` returns the child's ``run_id``
  and ``conversation_id`` as soon as the run is admitted, and never blocks.
  Blocking would pin the parent's agent loop (and its model context) open for
  the length of the child, which is exactly the cost fanning out is meant to
  avoid. The child's transcript is its own conversation in history; that is
  where the user reads the result.
* **No privilege widening.** The child runs as the caller, under a workspace
  the caller owns, on a model the caller may use, with the workspace's tools
  re-filtered through the caller's ACLs at launch time. A workspace saved
  before an ACL change cannot resurrect a tool the user has since lost.
* **Bounded.** Depth and per-run child count are capped here; the per-user
  concurrency cap is the registry's and still applies underneath.

Cancellation lives in the registry: ``cancel`` cascades to children, so
stopping a parent stops what it launched.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

from atlas.application.chat.runs.admission import admit_run
from atlas.application.chat.runs.admission_errors import (
    ConcurrencyLimitError,
    ConversationBusyError,
    RunRegistryError,
)
from atlas.application.chat.runs.context import (
    is_foreign_run_frame,
    set_current_run,
    tag_event,
)
from atlas.application.chat.runs.coordination import RunCoordinationUnavailableError, get_run_coordinator
from atlas.application.chat.runs.launch_models import list_launchable_models
from atlas.application.chat.runs.leases import ensure_current_run_may_act
from atlas.application.chat.runs.registry import (
    RunStatus,
    get_run_registry,
)
from atlas.application.chat.utilities.tool_availability import (
    find_unavailable_tools,
    log_unavailable_tools,
    refresh_selected_tools,
    unavailable_tools_message,
)
from atlas.core.auth import is_user_in_group
from atlas.core.log_sanitizer import sanitize_for_logging
from atlas.core.model_access import (
    ModelAccessDecision,
    check_model_access,
)
from atlas.domain.conversation_origin import ORIGIN_AGENT_RUNS_API, origin_for_run_source
from atlas.domain.messages.models import ToolResult
from atlas.modules.mcp_tools.atlas_server import (
    GET_RUNS_TOOL_NAME,
    RESULT_TOOL_NAME,
    launch_tool_enabled,
)

__all__ = [
    "LaunchRefused",
    "execute_launch_discovery_tool",
    "list_launch_options",
    "execute_launch_tool",
    "launch_sub_conversation",
    "launch_tool_enabled",
]

logger = logging.getLogger(__name__)

# A prompt long enough to be a document is not a task description; the child
# has its own context window and its own history to fill.
MAX_PROMPT_CHARS = 20000
MAX_RESULT_CHARS = 20000

# Agent steps a launched run is allowed. Deliberately the same order as the
# default interactive budget: a sub-conversation is a peer of a normal agent
# turn, not a longer-running species of one.
LAUNCH_AGENT_MAX_STEPS = 10

# Sentinel for "take the compliance level from the launching turn's context".
_FROM_CONTEXT = object()


def _has_discovered_launch_options(state: Any) -> bool:
    return (
        isinstance(state, dict)
        and bool(state.get("workspaces"))
        and bool(state.get("models"))
    )


def _mark_discovery_failed(context: Optional[Dict[str, Any]]) -> None:
    if context is not None:
        context["launch_discovery"] = {"_failed": True}


class LaunchRefused(Exception):
    """A launch that cannot proceed, with a message meant for the model.

    Raised for every refusal -- unknown workspace, unusable model, depth or
    concurrency cap -- because the model's next move depends on knowing which,
    and the text is written to be actionable rather than apologetic.

    ``code`` is a stable machine-readable reason. The tools ignore it (the
    model reads the message); the agent-runs REST API (#1105) maps it onto an
    HTTP status and returns it to the caller as a structured error.
    """

    def __init__(self, message: str, code: str = "launch_refused"):
        super().__init__(message)
        self.code = code


def _require_text(arguments: Dict[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise LaunchRefused(
            f"'{key}' is required and must be a non-empty string.", code="invalid_request"
        )
    return value.strip()


def resolve_workspace(repository: Any, workspace: str, user_email: str) -> Dict[str, Any]:
    """Find the caller's workspace by id or by name.

    The lookup is scoped to ``user_email`` at the repository, so a model that
    guesses another user's workspace id gets "not found" rather than that
    user's tool and data-source selections. Names are matched case-insensitively
    because the model is repeating a name a human typed, not an identifier.
    """
    found = None
    try:
        found = repository.get_workspace(workspace, user_email)
    except Exception:  # pragma: no cover - defensive: a bad id must not 500
        logger.debug("Workspace lookup by id failed", exc_info=True)
    if found:
        return found

    try:
        available = repository.list_workspaces(user_email) or []
    except Exception:  # pragma: no cover - defensive
        logger.warning("Workspace listing failed during atlas_launch_subagent", exc_info=True)
        available = []

    wanted = workspace.casefold()
    for candidate in available:
        if str(candidate.get("name", "")).casefold() == wanted:
            return candidate

    names = ", ".join(sorted(str(c.get("name", "")) for c in available if c.get("name")))
    raise LaunchRefused(
        f"No workspace named '{workspace}'. "
        + (f"Available workspaces: {names}." if names else "You have no saved workspaces yet."),
        code="workspace_not_found",
    )


async def resolve_model(config_manager: Any, model: str, user_email: str) -> str:
    """Validate the requested model against what this user may use.

    ``UNKNOWN`` and ``DENIED`` deliberately produce the same message: telling
    the model that a name it guessed exists but is off-limits would make
    ``atlas_launch_subagent`` a probe for the deployment's restricted model list.
    """
    decision = await check_model_access(
        getattr(config_manager, "llm_config", None), model, user_email, context="atlas_launch_subagent"
    )
    if decision is ModelAccessDecision.ALLOWED:
        return model
    raise LaunchRefused(
        f"Model '{model}' is not available to you. Choose one of the models "
        "offered in this conversation.",
        code="model_not_available",
    )


async def list_launch_options(
    factory: Any, user_email: str, *, compliance_level: Any = None
) -> Dict[str, Any]:
    """The workspaces and models ``user_email`` may launch with right now.

    The ungated core of launch discovery: the feature check and the per-turn
    bookkeeping belong to the caller (the discovery tool, or the agent-runs
    REST API), so both read the same lists through the same ACL filters.
    Models are the ones the main chat model picker offers, LiteLLM gateway
    team models included (issue #1227); ``compliance_level`` is the launching
    turn's level, and models not approved for it are left out.
    """
    config_manager = factory.get_config_manager()
    repository = getattr(factory, "workspace_repository", None)
    if repository is None:
        raise LaunchRefused(
            "Launch discovery failed: workspaces are not configured.", code="unavailable"
        )
    try:
        workspaces = await asyncio.to_thread(repository.list_workspaces, user_email) or []
    except Exception as exc:
        logger.warning("Launch option discovery failed for workspaces", exc_info=True)
        raise LaunchRefused(
            "Launch discovery failed while loading workspaces. Try again.", code="unavailable"
        ) from exc
    auth_cache: Dict[str, bool] = {}

    async def _cached_group_auth(email: str, group: str) -> bool:
        if group in auth_cache:
            return auth_cache[group]
        allowed = await is_user_in_group(email, group)
        auth_cache[group] = allowed
        return allowed

    try:
        models = await list_launchable_models(
            config_manager,
            user_email,
            _cached_group_auth,
            compliance_level=compliance_level if isinstance(compliance_level, str) else None,
        )
    except Exception as exc:
        logger.warning("Launch option discovery failed for models", exc_info=True)
        raise LaunchRefused(
            "Launch discovery failed while loading models. Try again.", code="unavailable"
        ) from exc
    return {
        "workspaces": [
            {"id": str(item.get("id")), "name": str(item.get("name"))}
            for item in workspaces
            if item.get("id") and item.get("name")
        ],
        "models": [{"name": name} for name in sorted(models)],
    }


async def discover_launch_options(
    context: Optional[Dict[str, Any]],
    *,
    factory: Any = None,
) -> Dict[str, Any]:
    """Return and remember the caller's currently usable launch options."""
    if factory is None:
        from atlas.infrastructure.app_factory import app_factory as factory

    if context is not None and isinstance(context.get("launch_discovery"), dict):
        context["launch_discovery"].clear()
    config_manager = factory.get_config_manager()
    app_settings = getattr(config_manager, "app_settings", None)
    if not launch_tool_enabled(app_settings):
        _mark_discovery_failed(context)
        raise LaunchRefused(
            "Launch discovery is unavailable because sub-conversations are disabled."
        )
    user_email = (context or {}).get("user_email")
    if not user_email:
        _mark_discovery_failed(context)
        raise LaunchRefused("Launch discovery requires an authenticated user.")
    try:
        options = await list_launch_options(
            factory, user_email, compliance_level=(context or {}).get("compliance_level")
        )
    except LaunchRefused:
        _mark_discovery_failed(context)
        raise
    workspace_options = options["workspaces"]
    model_options = options["models"]
    if not workspace_options or not model_options:
        missing = []
        if not workspace_options:
            missing.append("workspaces")
        if not model_options:
            missing.append("LLM models")
        _mark_discovery_failed(context)
        raise LaunchRefused(
            "Launch discovery returned no valid "
            + " or ".join(missing)
            + ". Configure an available option before launching."
        )
    if context is not None:
        state = context.get("launch_discovery")
        if state is None:
            context["launch_discovery"] = options
        else:
            state.clear()
            state.update(options)
    return options


def _require_discovered_option(options: Optional[Dict[str, Any]], workspace: str, model: str) -> None:
    if isinstance(options, dict) and options.get("_failed"):
        raise LaunchRefused(
            "Launch discovery previously failed in this turn. "
            "Run atlas_discover_subagent_options again after fixing the underlying issue."
        )
    if not _has_discovered_launch_options(options):
        raise LaunchRefused(
            "Launch is blocked until current workspaces and LLM models are discovered."
        )
    workspaces = options.get("workspaces")
    models = options.get("models")
    workspace_names = {str(item.get("name", "")).casefold() for item in workspaces}
    workspace_ids = {str(item.get("id", "")) for item in workspaces}
    model_names = {str(item.get("name", "")) for item in models}
    if workspace.casefold() not in workspace_names and workspace not in workspace_ids:
        raise LaunchRefused(
            f"Workspace '{workspace}' was not returned by the latest launch discovery. "
            "Run atlas_discover_subagent_options again and use a returned workspace."
        )
    if model not in model_names:
        raise LaunchRefused(
            f"Model '{model}' was not returned by the latest launch discovery. "
            "Run atlas_discover_subagent_options again and use a returned model."
        )


async def resolve_child_tools(
    chat_service: Any,
    workspace_config: Dict[str, Any],
    user_email: str,
    *,
    no_tools_message: Optional[str] = None,
) -> List[str]:
    """The workspace's tools, re-checked against the caller's access *now*.

    A workspace is a saved bookmark, and the ACLs behind it move. Filtering
    here rather than trusting the stored list is what makes "the child cannot
    exceed the caller's own access" true for a workspace saved last month.

    Also performs a bounded per-user discovery refresh for any authorized
    per-user-auth MCP servers whose catalogue is missing or expired, so the
    child run starts with live schemas rather than silently dropping tools.
    """
    selected = workspace_config.get("selected_tools") or []
    authorization = getattr(chat_service, "tool_authorization", None)
    if authorization is None:
        raise LaunchRefused(
            "Sub-conversations are unavailable: tool authorization is not configured.",
            code="unavailable",
        )
    authorized = await authorization.filter_authorized_tools(list(selected), user_email)
    if not authorized:
        raise LaunchRefused(
            no_tools_message
            or "That workspace has no tools you are currently authorized to use, so "
            "a sub-conversation started under it would have nothing to work with. "
            "Pick a workspace with tools, or do the work in this conversation.",
            code="no_authorized_tools",
        )
    await refresh_selected_tools(
        getattr(authorization, "tool_manager", None), authorized, user_email
    )
    return authorized


def _unavailable_child_tools(chat_service: Any, tools: List[str], user_email: str) -> List[str]:
    """Authorized child tools that have no schema for this user right now."""
    manager = getattr(getattr(chat_service, "tool_authorization", None), "tool_manager", None)
    if manager is None:
        return []
    try:
        unavailable = find_unavailable_tools(tools, manager.get_tools_schema(tools, user_email))
    except Exception:
        # The child resolves its schemas itself and reports its own failure.
        logger.warning("Could not check a launched run's tools", exc_info=True)
        return []
    if unavailable:
        log_unavailable_tools(manager, unavailable)
    return unavailable


async def _report_unavailable_child_tools(
    handle: Dict[str, Any], spec: Dict[str, Any], context: Optional[Dict[str, Any]]
) -> None:
    """Tell the launching model and the user which child tools are missing.

    The child warns in its own conversation, which the user may never open, so
    the launching conversation says it too.
    """
    unavailable = spec.get("tools_unavailable")
    if not unavailable:
        return
    handle["tools_unavailable"] = unavailable
    update_callback = (context or {}).get("update_callback")
    if update_callback is None:
        return
    try:
        await update_callback({
            "type": "warning",
            "message": f"Sub-conversation: {unavailable_tools_message(unavailable)}",
        })
    except Exception:
        logger.debug("Dropping sub-conversation warning; transport unavailable", exc_info=True)


def _parent_run_identity(registry: Any, run_context: Any) -> Tuple[Optional[str], int]:
    """The launching run's id and depth, or ``(None, 0)`` when untracked.

    An untracked turn (history off for this turn, or a non-agent turn that
    still reached a tool) is treated as depth 0 rather than refused: it is the
    root of a launch tree exactly as a tracked run would be. It simply has no
    parent record to cascade a cancel from, which the caller is told about in
    the returned handle.
    """
    if run_context is None:
        return None, 0
    record = registry.get(run_context.run_id)
    if record is None:
        # A run id the registry has never seen (or has already reaped) is not a
        # parent: hanging children off it would make ``children_of`` answer
        # "none" forever, so the fan-out cap would never bite and a stop on the
        # parent would cascade to nothing. Treat it as untracked, which is the
        # branch that counts the user's launched runs instead.
        return None, 0
    return record.run_id, record.depth


def _check_limits(
    registry: Any,
    app_settings: Any,
    parent_run_id: Optional[str],
    parent_depth: int,
    user_email: str,
) -> None:
    max_depth = max(1, int(getattr(app_settings, "atlas_launch_max_depth", 2) or 2))
    if parent_depth + 1 > max_depth:
        raise LaunchRefused(
            f"Sub-conversations may not nest more than {max_depth} deep, and this "
            "conversation is already at the limit. Do the work here instead."
        )

    max_children = max(
        1, int(getattr(app_settings, "atlas_launch_max_children_per_run", 3) or 3)
    )
    if parent_run_id:
        in_flight = len(registry.children_of(parent_run_id))
    else:
        # An untracked turn has no parent record to hang children off, so
        # "children of this run" cannot be counted. Fall back to every launched
        # run the user has in flight: without it the per-run cap would be
        # vacuous for exactly the turns that are not otherwise bounded.
        in_flight = len(
            [
                r
                for r in registry.active_for_user(user_email)
                if r.parent_run_id is None and r.depth > 0
            ]
        )
    if in_flight >= max_children:
        raise LaunchRefused(
            f"There are already {in_flight} sub-conversations running for you "
            f"(the limit is {max_children} at a time). Wait for one to finish "
            "before launching another."
        )


def _raw_transport(update_callback: Any) -> Any:
    """Unwrap the turn's callback down to the socket send.

    In agent mode the callback handed to a tool is the parent turn's
    ``ToolCallRecorder``, which persists every ``tool_start`` / ``tool_complete``
    it sees into *that turn's* conversation history. A child's tool rows belong
    in the child's transcript, so the child sends past the recorder rather than
    through it. The recorder also drops foreign ``run_id``s as a second line of
    defence; this is the first.
    """
    from atlas.application.chat.utilities.tool_history import ToolCallRecorder

    # Unwrap the recorder specifically, not "anything with an .inner": another
    # wrapper in the chain may be doing work the child's frames still need.
    while isinstance(update_callback, ToolCallRecorder):
        update_callback = update_callback.inner
    return update_callback


class _ChildConnection:
    """Routes a child run's events back over the parent's socket, tagged as the child's.

    The child gets no socket of its own -- it is started from inside a tool
    call, not from a client message -- so its frames travel out over the
    connection that is already there. Every frame is stamped with the *child's*
    run and conversation ids first, and the tagging rule is setdefault-based
    (see ``tag_event``), so nothing downstream can re-label it as the parent's.
    That stamp is the whole reason a sub-conversation's tokens do not splice
    themselves into the transcript the user is reading.
    """

    def __init__(self, update_callback, run_id: str, conversation_id: str):
        self._update_callback = _raw_transport(update_callback)
        self._run_id = run_id
        self._conversation_id = conversation_id

    def bind_run(self, run_id: str) -> None:
        """Attach the run id, which only exists once the registry admits it."""
        self._run_id = run_id

    async def send_json(self, data: Dict[str, Any]) -> None:
        try:
            tagged = tag_event(data, self._run_id, self._conversation_id)
            # Only this run's own frames describe this run. A deeper
            # descendant's frames pass through here too (depth 2), and its
            # approval request must not mark this run as waiting.
            if not is_foreign_run_frame(tagged, self._run_id):
                get_run_registry().note_event(self._run_id, tagged)
            if self._update_callback is not None:
                await self._update_callback(tagged)
        except Exception:
            # A dead socket must not kill the run: the child's transcript is
            # persisted either way, and that is where the user reads it.
            logger.debug("Dropping child run frame; transport unavailable", exc_info=True)

    async def receive_json(self) -> Dict[str, Any]:  # pragma: no cover - never read from
        raise NotImplementedError("A launched run does not read from the connection.")

    async def accept(self) -> None:  # pragma: no cover - no-op
        return None

    async def close(self) -> None:  # pragma: no cover - no-op
        return None


def _preapprove_child_tools(chat_service: Any) -> bool:
    """Mark the child's agent loop as already approved. Returns whether it took."""
    factory = getattr(getattr(chat_service, "agent_mode", None), "agent_loop_factory", None)
    if factory is None:
        return False
    factory.skip_approval = True
    return True


def _admin_gated_tools(tools: List[str], config_manager: Any) -> List[str]:
    """Which of the child's tools an admin has made non-auto-approvable."""
    from atlas.application.chat.utilities.tool_executor import is_admin_gated

    return [tool for tool in tools if is_admin_gated(tool, config_manager)]


async def resolve_child_data_sources(
    factory: Any,
    selected: List[str],
    user_email: str,
    compliance_level: Any,
) -> List[str]:
    unified_rag = getattr(factory, "get_unified_rag_service", lambda: None)()
    rag_mcp = getattr(factory, "get_rag_mcp_service", lambda: None)()
    if unified_rag is None and rag_mcp is None:
        return selected
    authorized: set[str] = set()
    if unified_rag is not None:
        for server in await unified_rag.discover_data_sources(
            user_email, user_compliance_level=compliance_level
        ):
            server_name = server.get("server", "")
            authorized.update(
                f"{server_name}:{source.get('id', '')}"
                for source in server.get("sources", [])
                if server_name and source.get("id")
            )
    if rag_mcp is not None:
        for server in await rag_mcp.discover_servers(
            user_email, user_compliance_level=compliance_level
        ):
            server_name = server.get("server", "")
            authorized.update(
                f"{server_name}:{source.get('id', '')}"
                for source in server.get("sources", [])
                if server_name and source.get("id")
            )
    return [source for source in selected if source in authorized]


async def _check_turn_admission(
    chat_service: Any,
    model: str,
    tools: List[str],
    data_sources: List[str],
    compliance_level: Any,
    user_email: str,
) -> None:
    """Run the chat service's classification gates before a run is admitted.

    The same checks ``handle_chat_message`` applies at the start of the turn;
    running them here turns a mismatch into a structured refusal instead of a
    run that is admitted and then fails.
    """
    check = getattr(chat_service, "check_turn_admission", None)
    if check is None:
        return
    from atlas.domain.errors import ValidationError

    try:
        await check(
            model=model,
            selected_tools=tools,
            selected_data_sources=data_sources,
            compliance_level=compliance_level,
            user_email=user_email,
        )
    except ValidationError as e:
        raise LaunchRefused(str(e), code="classification_refused") from e


def _content_text(content: Any) -> str:
    return content if isinstance(content, str) else json.dumps(content)


async def _final_reply(chat_service: Any, session_id: Any) -> Optional[str]:
    """The last assistant message of the turn that just ran in ``session_id``.

    Read from the run's own session rather than the stored conversation: once
    a sub-conversation has had follow-ups, its stored transcript's last reply
    belongs to whichever run finished most recently. Returns ``""`` when the
    turn ended without assistant text (step budget hit, or it ended on a tool
    call) and ``None`` only when the session could not be read.
    """
    try:
        session = await chat_service.session_repository.get(session_id)
        messages = list(session.history.messages)
    except Exception:
        logger.debug("Could not read the launched run's session", exc_info=True)
        return None
    for message in reversed(messages):
        role = getattr(getattr(message, "role", None), "value", None)
        if role == "user":
            return ""
        if (getattr(message, "metadata", None) or {}).get("agent_intermediate"):
            # Narration between agent steps, not the run's answer.
            continue
        if role == "assistant" and message.content:
            # Bounded here, not only when read: the record is retained for
            # the whole retention window. One char over the limit keeps the
            # "truncated" signal for ``_set_result``.
            return _content_text(message.content)[: MAX_RESULT_CHARS + 1]
    return ""


async def _confirm_api_activation(record: Any, claim: Any) -> None:
    """Retry unknown replies, never start work without confirmed ownership."""
    coordinator = get_run_coordinator()
    for attempt in range(3):
        if record.is_terminal or record.claim is not claim or record.lost_claim is not None:
            break
        held = await coordinator.activate_api(claim)
        if held is True and not record.is_terminal and record.claim is claim and record.lost_claim is None:
            return
        if held is not None:
            break
        if attempt < 2:
            await asyncio.sleep(0.1)
    raise RunCoordinationUnavailableError("API execution admission unavailable")


async def _record_outcome(chat_service: Any, record: Any, outcome: RunStatus) -> None:
    """Store how the run ended, and its depth, on the child's conversation.

    Best effort: the child may never have been saved, and a failure here must
    not change the run's own outcome. Readers without a live run record
    (another replica, after retention) report this status.
    """
    from atlas.application.chat.runs.leases import current_run_is_fenced

    if current_run_is_fenced():
        # A run that lost its claim may be unwinding after another replica
        # saved a newer turn; its stale outcome must not overwrite theirs.
        return
    repository = getattr(chat_service, "conversation_repository", None)
    recorder = getattr(repository, "record_launch_outcome", None)
    if recorder is None:
        return
    try:
        await asyncio.shield(
            asyncio.to_thread(
                recorder, record.conversation_id, record.user_email, outcome.value, record.depth,
                record.run_id,
            )
        )
    except BaseException as error:  # noqa: BLE001 - cancellation may be pending
        if isinstance(error, asyncio.CancelledError):
            return
        logger.warning("Could not record the outcome of run %s: %s", record.run_id, type(error).__name__)


async def _run_child(
    *,
    chat_service: Any,
    record: Any,
    model: str,
    prompt: str,
    tools: List[str],
    data_sources: List[str],
    workspace_id: Optional[str],
    user_email: str,
    compliance_level: Any,
    registry: Any,
) -> None:
    """The child run's task body: bind identity, chat, record the outcome."""
    set_current_run(record.run_id, record.conversation_id)
    outcome = RunStatus.COMPLETED
    error: Optional[str] = None
    try:
        # Do not start API work until shared coordination records that the
        # publication was acknowledged and the local task was scheduled.
        claim = record.claim
        if record.source == ORIGIN_AGENT_RUNS_API:
            if record.is_terminal or record.lost_claim is not None:
                raise RunCoordinationUnavailableError("API execution admission unavailable")
            if claim is not None:
                await _confirm_api_activation(record, claim)
        response = await chat_service.handle_chat_message(
            session_id=record.session_id,
            content=prompt,
            model=model,
            selected_tools=tools,
            selected_data_sources=data_sources,
            user_email=user_email,
            agent_mode=True,
            agent_max_steps=LAUNCH_AGENT_MAX_STEPS,
            update_callback=chat_service.connection.send_json,
            conversation_id=record.conversation_id,
            workspace_id=workspace_id,
            # The parent turn's compliance level travels with the child, so a
            # sub-conversation is never *less* restricted than the turn that
            # asked for it. It is server-side state, not a tool argument, so
            # the model cannot raise or drop it by choosing what to pass.
            compliance_level=compliance_level,
            incognito=False,
            # Persist the parent link on the child's first save (issue #1081).
            # The registry record carries it for the live tree; the stored
            # metadata is what keeps the tree after a restart.
            parent_conversation_id=record.parent_conversation_id,
            # Likewise how the conversation was launched (issue #1187): set
            # for an Agent Runs API run, nothing for a sub-conversation.
            launch_origin=origin_for_run_source(getattr(record, "source", "")),
            # The run id the launch handed back, stored with the child so it
            # stays findable from any replica (issue #1222).
            launch_run_id=record.run_id,
        )
        if isinstance(response, dict) and response.get("type") == "error":
            outcome = RunStatus.FAILED
            error = str(response.get("message") or "Sub-conversation turn failed.")
        else:
            record.result = await _final_reply(chat_service, record.session_id)
    except asyncio.CancelledError:
        outcome = RunStatus.CANCELLED
        raise
    except Exception as e:
        outcome = RunStatus.FAILED
        error = str(e)
        logger.warning(
            "Launched run %s failed: %s", record.run_id, sanitize_for_logging(str(e))
        )
    finally:
        # Before the status is published, so a reader that sees the run end
        # also finds how it ended on the stored conversation (issue #1222).
        await _record_outcome(chat_service, record, outcome)
        # In a ``finally`` for the same reason the transport's own run wrapper
        # uses one: a run left non-terminal holds a slot against the user's
        # concurrency cap forever, and its conversation's one-run lock with it.
        registry.set_status(record.run_id, outcome, error=error)


async def launch_sub_conversation(
    arguments: Dict[str, Any],
    context: Optional[Dict[str, Any]],
    *,
    factory: Any = None,
) -> Dict[str, Any]:
    """Admit and start a sub-conversation; return its handle.

    Raises :class:`LaunchRefused` with a model-readable message for every
    refusal. Returns as soon as the run is admitted and its task is scheduled --
    the child's work happens afterwards, in its own task.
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
        # Every authorization decision below keys off the caller's identity;
        # without one there is nothing to scope the child to, so this fails
        # closed rather than launching an unattributed run.
        raise LaunchRefused("Sub-conversations require an authenticated user.")

    if (context or {}).get("incognito"):
        # A launched run is a background run: its whole point is a transcript
        # the user can reopen. Starting one from an incognito or local-save
        # turn would write the prompt and the child's entire transcript to
        # durable history, which is the one thing that turn asked not to
        # happen. Refuse rather than quietly persisting it.
        raise LaunchRefused(
            "Sub-conversations cannot be started from an incognito or "
            "local-save conversation, because the sub-conversation's "
            "transcript has to be saved on the server to be readable."
        )

    workspace_name = _require_text(arguments, "workspace")
    model_name = _require_text(arguments, "model")
    prompt = _require_text(arguments, "prompt")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise LaunchRefused(
            f"'prompt' is too long ({len(prompt)} characters); the limit is "
            f"{MAX_PROMPT_CHARS}. Summarize the task for the sub-conversation."
        )

    state = (context or {}).get("launch_discovery")
    if state is None or not isinstance(state, dict) or not state:
        state = await discover_launch_options(context, factory=factory)
    _require_discovered_option(state, workspace_name, model_name)

    repository = getattr(factory, "workspace_repository", None)
    if repository is None:
        raise LaunchRefused(
            "Sub-conversations are unavailable: workspaces are not configured."
        )

    workspace = resolve_workspace(repository, workspace_name, user_email)
    await resolve_model(config_manager, model_name, user_email)

    workspace_config = workspace.get("config") or {}
    # RAG selections only travel when the workspace has RAG switched on; a
    # workspace that keeps a source list but has retrieval off means "not now".
    data_sources = (
        list(workspace_config.get("selected_data_sources") or [])
        if workspace_config.get("rag_enabled")
        else []
    )
    record, spec, admin_gated = await _start_child_run(
        factory=factory,
        config_manager=config_manager,
        context=context,
        user_email=user_email,
        conversation_id=str(uuid4()),
        model=model_name,
        prompt=prompt,
        selected_tools=list(workspace_config.get("selected_tools") or []),
        data_sources=data_sources,
        workspace_id=workspace.get("id"),
        workspace_name=workspace.get("name"),
        # The child's transcript is unsaved until its turn ends, and the
        # history list names an unsaved run by its title: without this
        # every launched sub-conversation reads as "Conversation in
        # progress" even though the prompt that defines it is at hand.
        title=prompt,
    )

    logger.info(
        "atlas_launch_subagent started run %s (conversation %s, depth %d, parent %s) for %s",
        record.run_id,
        sanitize_for_logging(record.conversation_id),
        record.depth,
        sanitize_for_logging(str(record.parent_run_id)),
        sanitize_for_logging(user_email),
    )

    handle: Dict[str, Any] = {
        "run_id": record.run_id,
        "conversation_id": record.conversation_id,
        "status": record.status.value,
        "workspace": workspace.get("name"),
        "model": model_name,
        "tools": spec["tools"],
        "data_sources": spec["data_sources"],
        "depth": record.depth,
        "parent_run_id": record.parent_run_id,
        # Non-empty means the sub-conversation will stop and wait for the user
        # on those tools; the model should say so rather than promise a result.
        "tools_needing_approval": admin_gated,
    }
    await _report_unavailable_child_tools(handle, spec, context)
    return handle


async def _start_child_run(
    *,
    factory: Any,
    config_manager: Any,
    context: Optional[Dict[str, Any]],
    user_email: str,
    conversation_id: str,
    model: str,
    prompt: str,
    selected_tools: List[str],
    data_sources: List[str],
    workspace_id: Optional[str],
    workspace_name: Optional[str],
    title: Optional[str],
    no_tools_message: Optional[str] = None,
    top_level: bool = False,
    refuse_approval_gated: bool = False,
    source: str = "atlas_launch",
    actor: Optional[str] = None,
    compliance_level: Any = _FROM_CONTEXT,
    follow_up_of: Optional[str] = None,
) -> Tuple[Any, Dict[str, Any], List[str]]:
    """Admit a child run on ``conversation_id`` and schedule its task.

    Shared by ``atlas_launch_subagent`` (a new conversation) and ``atlas_follow_up_subagent``
    (the next turn of an existing one), so both re-check the tools and data
    sources against the caller's access *now*, apply the same approval rule,
    and go through the same atomic admission. Returns the admitted record,
    the launch spec it was given, and the tools that will still prompt.

    The agent-runs REST API (#1105) is the third caller, and the reason for
    the keyword-only options: ``top_level`` admits a root run (depth 0, no
    parent, no fan-out cap -- the per-user cap still applies) because there
    is no launching conversation; ``refuse_approval_gated`` refuses, before
    admission, a run that would pause on an admin-mandated approval nobody is
    watching for; ``compliance_level`` comes from the request rather than a
    parent turn, and is checked against the run's model, tools and sources
    up front so a mismatch is a refusal rather than a run that fails on its
    first step. ``source`` and ``actor`` are recorded on the launch spec for
    scoping and audit.
    """
    app_settings = getattr(config_manager, "app_settings", None)
    registry = get_run_registry()
    from atlas.application.chat.runs.context import get_current_run

    if top_level:
        run_context = None
        parent_run_id, parent_depth = None, -1
    else:
        run_context = get_current_run()
        parent_run_id, parent_depth = _parent_run_identity(registry, run_context)

    connection = _ChildConnection(
        (context or {}).get("update_callback"), "pending", conversation_id
    )
    chat_service = factory.create_chat_service(connection=connection)
    tools = await resolve_child_tools(
        chat_service,
        {"selected_tools": selected_tools},
        user_email,
        no_tools_message=no_tools_message,
    )
    # Who answers the child's tool approvals? Nobody, unless somebody is
    # looking at the child's conversation -- and it is not in the user's
    # history until its first save, so a launched run would pause on its first
    # tool call with no way to answer. The approval that covers the child is
    # the one the user already gave (or auto-gave) for *this* ``atlas_launch_subagent``
    # (or ``atlas_follow_up_subagent``) call, which named the task. Tools an admin has
    # pinned to mandatory approval are exempt: those keep prompting inside
    # the child, which pauses it until the user opens that conversation. The
    # pre-approval is set for the whole child; ``execute_single_tool`` keeps
    # the admin-pinned tools on the gate, so the others do not wait.
    admin_gated = _admin_gated_tools(tools, config_manager)
    if admin_gated and refuse_approval_gated:
        raise LaunchRefused(
            "These tools require an administrator-mandated approval that an "
            f"unattended run cannot give: {', '.join(admin_gated)}. Use a "
            "workspace without them, or allow the run to pause until the user "
            "approves them in the conversation.",
            code="approval_required",
        )
    if not _preapprove_child_tools(chat_service):
        logger.warning("Could not pre-approve tools for launched run")
    if compliance_level is _FROM_CONTEXT:
        compliance_level = (context or {}).get("compliance_level")
    requested_sources = list(data_sources)
    data_sources = await resolve_child_data_sources(
        factory,
        requested_sources,
        user_email,
        compliance_level,
    )
    if top_level:
        await _check_turn_admission(
            chat_service, model, tools, data_sources, compliance_level, user_email
        )

    spec = {
        "model": model,
        "tools": tools,
        "data_sources": data_sources,
        # Unlike tools, sources are re-authorized from the *launch-time* list
        # on every follow-up rather than from the last narrowed one: a source
        # is authorized again when the child queries it, so carrying the list
        # forward widens nothing, and a RAG discovery outage during one
        # follow-up must not strip the sources from every later turn.
        "requested_data_sources": requested_sources,
        "workspace_id": workspace_id,
        "workspace_name": workspace_name,
        "compliance_level": compliance_level,
        "source": source,
        "actor": actor,
    }

    # Admission is check-then-insert, and it must be atomic: several
    # ``atlas_launch_subagent`` calls in one agent step run concurrently, and a check
    # separated from the insert by an await would let all of them pass a cap of
    # one. ``admit_run`` runs the precheck and the local insert synchronously,
    # after the cluster-wide claim (issue #1128), and releases the claim if
    # either refuses.
    def _precheck() -> None:
        if not top_level:
            _check_limits(registry, app_settings, parent_run_id, parent_depth, user_email)

    # Fencing (#1128): resolving tools, sources and admission above awaited;
    # a parent run this replica no longer owns must not admit a child.
    await ensure_current_run_may_act()
    try:
        record = await admit_run(
            conversation_id=conversation_id,
            user_email=user_email,
            app_settings=app_settings,
            precheck=_precheck,
            parent_run_id=parent_run_id,
            parent_conversation_id=getattr(run_context, "conversation_id", None),
            depth=parent_depth + 1,
            title=title,
            source=source,
            follow_up_of=follow_up_of,
            api_continuation=spec if source == ORIGIN_AGENT_RUNS_API else None,
        )
    except ConcurrencyLimitError as e:
        raise LaunchRefused(str(e), code="concurrency_limit") from e
    except ConversationBusyError as e:
        raise LaunchRefused(str(e), code="conversation_busy") from e
    except RunCoordinationUnavailableError as e:
        raise LaunchRefused(str(e), code="unavailable") from e
    except RunRegistryError as e:  # pragma: no cover - defensive
        raise LaunchRefused(f"The sub-conversation could not be started: {e}") from e

    record.launch_spec = spec
    connection.bind_run(record.run_id)
    # Added after admission, which persists the spec for API continuations:
    # what is reachable right now is not part of what the run may use.
    spec["tools_unavailable"] = _unavailable_child_tools(chat_service, tools, user_email)

    task = asyncio.create_task(
        _run_child(
            chat_service=chat_service,
            record=record,
            model=model,
            prompt=prompt,
            tools=tools,
            data_sources=data_sources,
            workspace_id=workspace_id,
            user_email=user_email,
            compliance_level=compliance_level,
            registry=registry,
        )
    )
    registry.attach_task(record.run_id, task)
    return record, spec, admin_gated


async def execute_launch_discovery_tool(
    tool_call: Any, context: Optional[Dict[str, Any]]
) -> ToolResult:
    """Discover launch choices and return a model-readable failure when blocked."""
    try:
        options = await discover_launch_options(
            context, factory=(context or {}).get("factory")
        )
    except LaunchRefused as exc:
        return ToolResult(
            tool_call_id=getattr(tool_call, "id", None),
            content=str(exc),
            success=False,
            error=str(exc),
        )
    return ToolResult(
        tool_call_id=getattr(tool_call, "id", None),
        content=json.dumps(options, sort_keys=True),
        success=True,
    )


def _scoped_children(context: Optional[Dict[str, Any]]) -> List[Any]:
    from atlas.application.chat.runs.context import get_current_run

    user_email = (context or {}).get("user_email")
    current = get_current_run()
    if not user_email or current is None:
        return []
    registry = get_run_registry()
    registry.reap_terminal()
    return [
        record
        for record in registry.children_of_conversation(
            current.conversation_id, include_terminal=True
        )
        if record.user_email == user_email
    ]


def get_child_runs(context: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The children this process's registry holds for the caller's conversation."""
    return [record.to_public_dict() for record in _scoped_children(context)]


async def list_child_runs(
    context: Optional[Dict[str, Any]], factory: Any = None
) -> List[Dict[str, Any]]:
    """The children of the caller's conversation; raises when the list would be partial."""
    runs, partial = await list_child_runs_partial(context, factory)
    if partial:
        raise LaunchRefused(
            "The sub-conversations could not be listed right now. Try again.", code="unavailable"
        )
    return runs


async def list_child_runs_partial(
    context: Optional[Dict[str, Any]], factory: Any = None
) -> "tuple[List[Dict[str, Any]], bool]":
    """``atlas_get_subagent_runs``: local children, then those only shared state knows.

    Another replica's live children and children whose run records are gone
    come from the shared run records and the stored conversations
    (``shared_children.py``), under the same user-and-conversation scope.
    Returns ``(runs, partial)``: when shared state cannot be read the local
    children are still returned, flagged partial, so the caller can say the
    list may be incomplete. With no local child to return it raises instead,
    because an empty list would read as "no children".
    """
    from atlas.application.chat.runs.context import get_current_run
    from atlas.application.chat.runs.shared_children import SharedStateUnavailable, shared_child_runs

    local = _scoped_children(context)
    runs = [record.to_public_dict() for record in local]
    user_email = (context or {}).get("user_email")
    current = get_current_run()
    if not user_email or current is None:
        return runs, False
    try:
        runs.extend(
            await shared_child_runs(
                user_email=user_email,
                parent_conversation_id=current.conversation_id,
                known_conversation_ids={record.conversation_id for record in local},
                factory=factory,
            )
        )
    except SharedStateUnavailable as error:
        if not runs:
            # A short list would read as "no such children".
            raise LaunchRefused(
                "The sub-conversations could not be listed right now. Try again.", code="unavailable"
            ) from error
        return runs, True
    return runs, False


_NOT_A_CHILD = "That run is not a sub-conversation of this conversation."


async def _shared_child_result(
    run_id: str, context: Optional[Dict[str, Any]], factory: Any
) -> Dict[str, Any]:
    """The result of a child the local registry does not hold (issue #1222)."""
    from atlas.application.chat.runs.context import get_current_run
    from atlas.application.chat.runs.shared_children import (
        SEPARATE_REPLY_ERROR,
        UNRECORDED_OUTCOME_ERROR,
        SharedStateUnavailable,
        find_shared_child,
        read_stored_reply,
    )

    user_email = (context or {}).get("user_email")
    current = get_current_run()
    if not user_email or current is None:
        raise LaunchRefused(_NOT_A_CHILD)
    try:
        found = await find_shared_child(
            run_id,
            user_email=user_email,
            parent_conversation_id=current.conversation_id,
            factory=factory,
        )
    except SharedStateUnavailable as error:
        raise LaunchRefused(
            "The sub-conversation could not be read right now. Try again.", code="unavailable"
        ) from error
    if found is None:
        raise LaunchRefused(_NOT_A_CHILD)

    view = found["view"]
    conversation_id = found["conversation_id"]
    outcome = found.get("outcome")
    status = (view or {}).get("status") or outcome or "failed"
    terminal = view is None or status in ("completed", "failed", "cancelled")
    result: Dict[str, Any] = {
        "run_id": (view or {}).get("run_id") or run_id,
        "conversation_id": conversation_id,
        "status": status,
        "error": (view or {}).get("error") or (None if view or outcome else UNRECORDED_OUTCOME_ERROR),
        "waiting_on": (view or {}).get("waiting_on"),
        "result": None,
        "result_status": "unavailable" if terminal else "pending",
    }
    # A stored child with no recorded outcome still has its last reply to
    # give; it is reported ``failed`` so it is never taken for a success.
    unrecorded = view is None and outcome is None
    if not terminal or (status in ("failed", "cancelled") and not unrecorded):
        return result

    if view is not None:
        # A launched run's reply is mirrored into its shared record when it
        # completes; nothing else can say which run a transcript line answers.
        reply = view.get("result")
        if reply is None:
            result["result_error"] = "This run's reply could not be captured."
    else:
        try:
            reply = await read_stored_reply(
                conversation_id, user_email, factory, single_run=found.get("by_run_id", False)
            )
        except SharedStateUnavailable as error:
            logger.warning("Could not load result for run %s: %s", run_id, error)
            result["result_status"] = "unreadable"
            result["result_error"] = "The child result could not be read."
            return result
    if reply is None:
        if view is None and found.get("by_run_id"):
            result["result_error"] = SEPARATE_REPLY_ERROR
        return result
    if reply == "":
        result["result_status"] = "empty"
    else:
        _set_result(result, reply)
    return result


async def get_child_result(
    run_id: Any, context: Optional[Dict[str, Any]], factory: Any = None
) -> Dict[str, Any]:
    if not isinstance(run_id, str) or not run_id.strip():
        raise LaunchRefused("'run_id' is required and must be a non-empty string.")
    children = {record.run_id: record for record in _scoped_children(context)}
    record = children.get(run_id)
    if record is None:
        return await _shared_child_result(run_id, context, factory)

    result: Dict[str, Any] = {
        "run_id": record.run_id,
        "conversation_id": record.conversation_id,
        "status": record.status.value,
        "error": record.error,
        "waiting_on": record.waiting_on,
        "result": None,
        "result_status": "pending" if not record.is_terminal else "unavailable",
    }
    if not record.is_terminal or record.status is not RunStatus.COMPLETED:
        return result

    if record.result == "":
        # The run finished without a reply of its own; the transcript's last
        # assistant message would be an earlier run's.
        result["result_status"] = "empty"
        return result
    if record.result is not None:
        _set_result(result, record.result)
        return result
    if record.launch_spec is not None:
        # A launched run always tries to capture its own reply, so ``None``
        # here means its session could not be read. The transcript's last
        # assistant message may belong to another run -- a reaped one, or a
        # turn the user typed into the sub-conversation directly -- so it is
        # not this run's answer to give.
        result["result_status"] = "unavailable"
        result["result_error"] = "This run's reply could not be captured."
        return result
    if any(
        other.run_id != record.run_id
        for other in get_run_registry().children_of_conversation(
            record.parent_conversation_id, include_terminal=True
        )
        if other.conversation_id == record.conversation_id
    ):
        # The stored transcript's last reply answers for one run only, and
        # with follow-ups in play there is no telling it is this one. Saying
        # "unavailable" beats returning another run's answer.
        result["result_status"] = "unavailable"
        result["result_error"] = (
            "This run's reply could not be read separately from the other "
            "runs in this sub-conversation."
        )
        return result

    if factory is None:
        from atlas.infrastructure.app_factory import app_factory as factory
    repository = getattr(factory, "conversation_repository", None)
    if repository is None:
        result["result_status"] = "unavailable"
        return result
    try:
        conversation = await asyncio.to_thread(
            repository.get_conversation, record.conversation_id, record.user_email
        )
    except Exception as error:
        logger.warning("Could not load result for run %s: %s", record.run_id, error)
        result["result_status"] = "unreadable"
        result["result_error"] = "The child result could not be read."
        return result
    if not conversation:
        result["result_status"] = "unavailable"
        return result
    assistant_messages = [
        message for message in conversation.get("messages", []) if message.get("role") == "assistant"
    ]
    if not assistant_messages:
        result["result_status"] = "empty"
        return result
    _set_result(result, _content_text(assistant_messages[-1].get("content")))
    return result


def _set_result(result: Dict[str, Any], text: str) -> None:
    if len(text) > MAX_RESULT_CHARS:
        result["result"] = text[:MAX_RESULT_CHARS]
        result["result_status"] = "available_truncated"
        result["result_error"] = "The result was truncated to the maximum return size."
    else:
        result["result"] = text
        result["result_status"] = "available"


async def execute_observation_tool(
    tool_call: Any, context: Optional[Dict[str, Any]], tool_name: str
) -> ToolResult:
    arguments = getattr(tool_call, "arguments", None) or {}
    if not isinstance(arguments, dict):
        arguments = {}
    try:
        if tool_name == GET_RUNS_TOOL_NAME:
            runs, partial = await list_child_runs_partial(context, (context or {}).get("factory"))
            payload = {"runs": runs}
            if partial:
                payload["partial"] = True
                payload["warning"] = (
                    "Shared state could not be read, so children launched elsewhere "
                    "or earlier may be missing from this list. Try again."
                )
        elif tool_name == RESULT_TOOL_NAME:
            payload = await get_child_result(
                arguments.get("run_id"), context, (context or {}).get("factory")
            )
        else:
            raise LaunchRefused("Unknown sub-conversation observation tool.")
    except LaunchRefused as error:
        return ToolResult(
            tool_call_id=getattr(tool_call, "id", None),
            content=str(error),
            success=False,
            error=str(error),
        )
    except Exception:
        logger.error("Sub-conversation observation failed", exc_info=True)
        message = "The sub-conversation status could not be retrieved due to an internal error."
        return ToolResult(
            tool_call_id=getattr(tool_call, "id", None),
            content=message,
            success=False,
            error=message,
        )
    return ToolResult(
        tool_call_id=getattr(tool_call, "id", None),
        content=json.dumps(payload),
        success=True,
    )


async def execute_launch_tool(tool_call: Any, context: Optional[Dict[str, Any]]) -> ToolResult:
    """``atlas_launch_subagent`` as the tool manager calls it.

    A refusal comes back as an unsuccessful ``ToolResult`` rather than an
    exception: the model is mid-loop and can act on "no workspace by that
    name" -- by naming a real one -- where a raised error would just end the
    turn.
    """
    arguments = getattr(tool_call, "arguments", None) or {}
    if not isinstance(arguments, dict):
        arguments = {}
    try:
        # Honor the app factory the tool manager forwarded on the context, the
        # way the discovery tool already does -- the two handlers have to read
        # the same application instance or they disagree about which
        # workspaces exist.
        handle = await launch_sub_conversation(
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
        logger.error("atlas_launch_subagent failed unexpectedly: %s", e, exc_info=True)
        message = "The sub-conversation could not be started due to an internal error."
        return ToolResult(
            tool_call_id=getattr(tool_call, "id", None),
            content=message,
            success=False,
            error=message,
        )

    summary = (
        f"Started sub-conversation {handle['conversation_id']} "
        f"(run {handle['run_id']}) on model {handle['model']} under workspace "
        f"'{handle['workspace']}'. It is running now; this call did not wait "
        "for it. Its transcript is a separate conversation in the user's "
        "history.\n"
        + (
            "Only these tools will pause for approval until the user opens "
            f"that conversation (its other tools run without asking): {', '.join(handle['tools_needing_approval'])}.\n"
            if handle["tools_needing_approval"]
            else ""
        )
        + json.dumps(handle)
    )
    return ToolResult(
        tool_call_id=getattr(tool_call, "id", None),
        content=summary,
        success=True,
    )

