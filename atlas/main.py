"""
Basic chat backend implementing the modular architecture.
Focuses on essential chat functionality only.
"""

# Suppress LiteLLM verbose logging BEFORE any transitive import of litellm.
# litellm._logging reads LITELLM_LOG at import time and defaults to DEBUG.
# This must happen before any other imports that might load litellm.
import os
from pathlib import Path as _Path

from dotenv import dotenv_values as _dotenv_values

from atlas.core.dotenv_policy import dotenv_loading_disabled as _dotenv_loading_disabled

# Load .env values without setting them in os.environ yet (just to read feature flag).
# PYTHON_DOTENV_DISABLED (python-dotenv's own opt-out, set by the test harness)
# skips the read, exactly as it makes the load_dotenv() call below a no-op.
_env_path = _Path(__file__).parent.parent / ".env"
_env_values = (
    _dotenv_values(_env_path) if _env_path.exists() and not _dotenv_loading_disabled() else {}
)

# Check feature flag: FEATURE_SUPPRESS_LITELLM_LOGGING (default: true)
_suppress_litellm = _env_values.get("FEATURE_SUPPRESS_LITELLM_LOGGING", "true").lower() in ("true", "1", "yes")

if _suppress_litellm and "LITELLM_LOG" not in os.environ:
    os.environ["LITELLM_LOG"] = "ERROR"

# Clean up temporary imports
del _Path, _dotenv_values, _dotenv_loading_disabled, _env_path, _env_values, _suppress_litellm

# Standard imports follow - must come after LiteLLM logging suppression above
# ruff: noqa: E402
import asyncio
import contextvars
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, TypeVar
from uuid import UUID, uuid4

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, WebSocketException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.websockets import WebSocketState

from atlas.application.chat.agent.steering import SteeringChannel
from atlas.application.chat.runs import (
    ConcurrencyLimitError,
    ConversationBusyError,
    RunRegistryError,
    RunStatus,
    get_run_registry,
)
from atlas.application.chat.runs.admission import (
    admit_run,
    apply_run_limit,
    stop_lease_heartbeat,
)
from atlas.application.chat.runs.commands import (
    nudge_approval,
    set_auto_approve,
    steer_addressed_run,
    steer_retry_for_named_run,
    stop_addressed_run,
)
from atlas.application.chat.runs.context import set_current_run, tag_event
from atlas.application.chat.runs.coordination import (
    RunCoordinationUnavailableError,
    drain_pending_releases,
)
from atlas.application.chat.runs.eligibility import (
    turn_is_eligible_for_background_run,
    turn_is_off_record,
)
from atlas.application.chat.runs.registry import (
    STEER_QUEUE_FULL,
    STEER_QUEUED,
    busy_message_for,
)
from atlas.application.chat.runs.remote_run_frames import steer_finished_frame
from atlas.application.chat.service import UNSET, DownloadError
from atlas.core.auth import resolve_user_from_auth_header_async
from atlas.core.auth_mode import validate_auth_modes
from atlas.core.domain_whitelist_middleware import DomainWhitelistMiddleware
from atlas.core.log_sanitizer import sanitize_for_logging, summarize_tool_approval_response_for_logging
from atlas.core.metrics_logger import log_metric

# Import from atlas.core (only essential middleware and config)
from atlas.core.middleware import AuthMiddleware
from atlas.core.otel_config import setup_opentelemetry
from atlas.core.rate_limit_middleware import RateLimitMiddleware
from atlas.core.security_headers_middleware import SecurityHeadersMiddleware
from atlas.core.session_middleware import SessionMiddleware
from atlas.core.spa_index import render_spa_index
from atlas.core.user_identity import normalize_user_email
from atlas.core.websocket_origin import origin_is_allowed, parse_allowed_hosts

# Import domain errors
from atlas.domain.conversation_classification import ERROR_CODE as CONVERSATION_CLASSIFICATION_ERROR
from atlas.domain.conversation_prompt_pin import PromptPinConflictError, public_pin_fields
from atlas.domain.errors import (
    AuthorizationError,
    ContextWindowExceededError,
    DomainError,
    LLMAuthenticationError,
    LLMBadRequestError,
    LLMBudgetExceededError,
    LLMMalformedToolCallError,
    LLMTimeoutError,
    RateLimitError,
    SessionStoreUnavailableError,
    ValidationError,
)
from atlas.domain.tool_auto_approval import allowlist_from_frame

# Import from atlas.infrastructure
from atlas.infrastructure.app_factory import app_factory
from atlas.infrastructure.replica_lifecycle import (
    coordination_tick,
    interrupt_runs_for_shutdown,
    on_replica_started,
)
from atlas.infrastructure.sessions.codec import decode_session, encode_session
from atlas.infrastructure.transport.websocket_connection_adapter import WebSocketConnectionAdapter
from atlas.modules.config.settings import agent_mode_available, warn_removed_agent_portal_settings
from atlas.modules.file_storage.manager import FileManager
from atlas.modules.help.help_config import report_help_config_problem, resolve_help_config
from atlas.routes.admin_routes import admin_router
from atlas.routes.agent_run_routes import router as agent_run_router
from atlas.routes.audio_routes import audio_router

# Import essential routes
from atlas.routes.capture_routes import capture_router
from atlas.routes.config_routes import router as config_router
from atlas.routes.conversation_routes import router as conversation_router
from atlas.routes.coordination_routes import coordination_router
from atlas.routes.feedback_routes import feedback_router
from atlas.routes.files_routes import (
    find_oversized_inline_file,
    get_file_upload_limit_config,
    mcp_files_router,
)
from atlas.routes.files_routes import (
    router as files_router,
)
from atlas.routes.globus_auth_routes import api_router as globus_api_router
from atlas.routes.globus_auth_routes import browser_router as globus_browser_router
from atlas.routes.health_routes import router as health_router
from atlas.routes.help_routes import router as help_router
from atlas.routes.litellm_gateway_routes import default_model_router as llm_default_model_router
from atlas.routes.litellm_gateway_routes import router as litellm_gateway_router
from atlas.routes.llm_auth_routes import router as llm_auth_router
from atlas.routes.mcp_auth_routes import router as mcp_auth_router
from atlas.routes.oidc_auth_routes import api_router as oidc_api_router
from atlas.routes.oidc_auth_routes import browser_router as oidc_browser_router
from atlas.routes.persona_routes import router as persona_router
from atlas.routes.prompt_library_routes import router as prompt_library_router
from atlas.routes.session_check_routes import router as session_check_router
from atlas.routes.suggestion_routes import suggestion_router
from atlas.routes.telemetry_routes import telemetry_router
from atlas.routes.user_prompt_routes import router as user_prompt_router
from atlas.routes.workspace_routes import router as workspace_router
from atlas.version import VERSION

# Load environment variables from the parent directory. A no-op when
# PYTHON_DOTENV_DISABLED is set (see atlas/core/dotenv_policy.py).
load_dotenv(dotenv_path="../.env")

# Surface (and ignore) any removed Agent Portal settings left in .env / the env
warn_removed_agent_portal_settings()

# Setup OpenTelemetry logging
otel_config = setup_opentelemetry("atlas-ui-3-backend", "1.0.0")

logger = logging.getLogger(__name__)


async def websocket_update_callback(websocket: WebSocket, message: dict):
    """
    Callback function to handle websocket updates with logging.

    Drops the message if the socket is no longer connected.  Producers deep in
    the chat pipeline (file ingest, canvas updates, tool notifications) call
    this on every update; without the guard a client that disconnects mid-turn
    turns each one into a raised WebSocketDisconnect that either spams the log
    with tracebacks or aborts an in-progress operation partway through.
    """
    if websocket.client_state != WebSocketState.CONNECTED:
        logger.debug("Dropping %s update; websocket not connected", message.get("type"))
        return
    try:
        mtype = message.get("type")
        if mtype == "intermediate_update":
            utype = message.get("update_type") or message.get("data", {}).get("update_type")
            # Handle specific update types (canvas_files, files_update)
            # Logging disabled for these message types - see git history if needed
            if utype in ("canvas_files", "files_update"):
                pass
        elif mtype == "canvas_content":
            content = message.get("content")
            clen = len(content) if isinstance(content, str) else "obj"
            logger.debug("WS SEND: canvas_content length=%s", clen)
        else:
            logger.debug("WS SEND: %s", mtype)
    except Exception:
        # Non-fatal logging error; continue to send
        pass
    try:
        await websocket.send_json(message)
    except (WebSocketDisconnect, RuntimeError) as e:
        # The socket closed between the state check above and the send (or the
        # server already sent its close frame).  Nothing to deliver -- the
        # disconnect handler owns cleanup.
        logger.debug("Websocket closed before update could be sent: %s", e)


T = TypeVar("T")


def tag_run_event(message: T, run_id: str, conversation_id: str) -> T:
    """Stamp an outbound event with the run that produced it (issue #884).

    Delegates to the single tagging authority (issue #915); copies because the
    event belongs to the caller. Inherits that authority's non-dict
    passthrough, while preserving the input type through ``T``. See
    :func:`tag_event` for the rule itself.
    """
    return tag_event(message, run_id, conversation_id, copy=True)


def _stream_replay_frame(record) -> Optional[Dict[str, Any]]:
    """The frame that re-attaches a reopened client to a run's open segment.

    Issue #957: a client that left a streaming conversation dropped every
    frame since; the registry holds that segment's text, and this is the frame
    that replays it. ``None`` when there is nothing to replay -- no run on the
    conversation, or nothing open in its buffer.

    The frame reuses the ``token_stream`` shape, tagged with the run's ids, so
    the client routes it like any other event of that conversation and drops
    it if it has already navigated away again. ``replay`` tells the client to
    *define* the bubble rather than append to it: the transcript it loaded may
    already hold an earlier snapshot of this same segment.

    The snapshot races the run's own sends by design: a token recorded between
    this read and the send is erased by the client's replace and lost from the
    view. The window is a single send, the erased tokens are replaced by the
    run-end reload's stored transcript, and serializing with the run's task
    would put bookkeeping into its hot path -- so the race is accepted rather
    than papered over with a replay cursor (issue #760 owns live re-attach).
    """
    if record is None or record.off_record:
        return None
    text = record.stream.text()
    if not text:
        return None
    return tag_run_event(
        {
            "type": "token_stream",
            "token": text,
            "is_first": True,
            "is_last": False,
            "replay": True,
        },
        record.run_id,
        record.conversation_id,
    )


async def _merge_run_session_files(
    chat_service, run_session_id, connection_session_id, conversation_id=None
) -> None:
    """Copy a finished run's file map back onto the connection session.

    The mirror of :func:`_seed_run_session_files` (issue #953). Tool artifacts
    are registered into the *run's* session, and that session is deleted the
    moment the run ends, so without this the only session that ever knew about
    a just-produced file is gone by the time the user clicks download.

    A name collision must not cost the run its artifact: the two entries are
    different files that happen to share a label, and dropping either one makes
    it unreachable even for a client that sends the right storage key. The
    connection's own entry keeps the plain name (it is the live one for files
    the user attached) and the run's is filed under a suffixed name as well as
    being reachable by key.

    The collision handling deliberately differs from
    :func:`file_processor._merge_without_displacing`, which the artifact
    ingest path uses: that one keys on ``original_filename`` and *replaces* the
    entry it matches, which here would let a finished run displace a file the
    user attached. The suffix helper and key format are shared with it
    (:meth:`FileManager.unique_key`); only the precedence differs.
    """
    if run_session_id is None or run_session_id == connection_session_id:
        return
    files = None
    try:
        run_session = await chat_service.session_repository.get(run_session_id)
        files = run_session.context.get("files") if run_session else None
        if not files:
            return
        connection_session = await chat_service.session_repository.get(
            connection_session_id
        )
        if connection_session is None:
            # The socket closed while a detached run kept going, and the
            # session went with it. Nothing here outlives the run, so the
            # artifacts are reachable only through the File Library -- say so,
            # rather than losing them silently.
            logger.warning(
                "Run %s produced %d file(s) but its connection session %s is "
                "gone; they remain downloadable from the File Library only",
                sanitize_for_logging(str(run_session_id)),
                len(files),
                sanitize_for_logging(str(connection_session_id)),
            )
            return
        if not _same_conversation(connection_session, conversation_id):
            # The connection moved on -- New Chat, or a restore of a different
            # conversation -- before this run's files came home. They belong to
            # the conversation the run ran in, and dropping them into the one
            # on screen would put them in front of the model and its tools
            # there, and seed them into its runs.
            logger.info(
                "Not merging %d file(s) from run %s: the connection has moved "
                "to another conversation; they remain downloadable from the "
                "File Library",
                len(files),
                sanitize_for_logging(str(run_session_id)),
            )
            return
        if not getattr(connection_session, "active", True):
            # Inactive is ambiguous: the socket may have closed, but New Chat
            # and conversation restore also end the session and immediately
            # re-create it under the same id, so this window happens on a live
            # connection too. Merge anyway -- writing into a session nobody
            # reads costs nothing, while skipping would drop artifacts the user
            # can still see on screen -- and record the ambiguity.
            logger.info(
                "Merging %d file(s) from run %s into inactive connection "
                "session %s; if the socket has closed they remain "
                "downloadable from the File Library",
                len(files),
                sanitize_for_logging(str(run_session_id)),
                sanitize_for_logging(str(connection_session_id)),
            )
        index = _FileIndex(connection_session.context.setdefault("files", {}))
        for name, meta in files.items():
            _merge_one_file(index, name, meta, run_session_id)

        # ``handle_reset_session`` ends the session and then installs a *new*
        # Session object under the same id. A merge that interleaved with that
        # just wrote into the discarded object, so re-fetch and, if the object
        # changed under us, apply the same merge to its replacement -- but only
        # when it is still the same conversation. New Chat replaces the session
        # *and* the conversation, and replaying there would drop a finished
        # run's files into an unrelated conversation, where they would then be
        # seeded into its runs.
        current = await chat_service.session_repository.get(connection_session_id)
        if (
            current is not None
            and current is not connection_session
            and _same_conversation(current, conversation_id)
            and current.context.get("conversation_id")
            == connection_session.context.get("conversation_id")
        ):
            # Replay the *result* map, not the raw run map: it already has
            # each entry's provenance settled, and re-deciding it here would
            # stamp the user's seeded attachments as run output.
            replacement = _FileIndex(current.context.setdefault("files", {}))
            for name, meta in list(index.target.items()):
                _merge_one_file(
                    replacement, name, meta, run_session_id, preserve=True
                )
        target = current if current is not None else connection_session
        is_live_here = getattr(chat_service.session_repository, "is_live_here", None)
        if not callable(is_live_here) or is_live_here(target.id) or not target.active:
            # Publish when this replica drives the session, or when nobody
            # does (its socket closed): a later resume must find the run's
            # files, and the versioned write refuses it if a resume races it.
            # A copy of a session another replica has resumed (active, not
            # live here) is left alone; writing it would bump the version
            # under that replica and make its next turn's write lose.
            await _persist_session(chat_service, target)
    except Exception as e:
        # Losing the merge costs a download, not the run's result -- but this
        # is the branch that fires on unexpected artifact loss, so it carries
        # everything a user's report would have to be matched against.
        logger.warning(
            "Could not merge files from run %s into connection session %s "
            "(%s file(s) affected): %s",
            sanitize_for_logging(str(run_session_id)),
            sanitize_for_logging(str(connection_session_id)),
            len(files) if isinstance(files, dict) else "unknown",
            sanitize_for_logging(str(e)),
        )


# Stamped onto every entry the merge writes, so a later merge can tell its own
# earlier output from a file the user attached. Only the merge's own entries
# take part in advertised-name matching: a run artifact that merely shares an
# advertised name with an attachment is a different file, and must not take
# over the slot the attachment holds.
_MERGED_FROM_RUN = "_merged_from_run"

# Stamped onto the copies ``_seed_run_session_files`` puts into a run's map, so
# the merge can tell the connection's own files -- riding back out of a run
# that did not produce them -- from what the run actually produced. Deciding
# that from the target map instead would misread them whenever the target is
# empty, e.g. when the session object was replaced before the merge ran.
_SEEDED_FROM_CONNECTION = "_seeded_from_connection"
_PROVENANCE_MARKERS = (_MERGED_FROM_RUN, _SEEDED_FROM_CONNECTION)


def _same_conversation(session, conversation_id) -> bool:
    """Whether ``session`` is still on the conversation a run belonged to.

    A connection is "still there" if the run's conversation is one it started a
    run in and has not navigated away from since -- see ``_RUN_CONVERSATIONS``.
    That record, not the session's own ``conversation_id``, is what answers for
    a tracked run: only a turn running against the connection session writes
    that field, and a tracked run never does, so it holds whatever the last New
    Chat minted and would read a connection sitting on this very conversation as
    one that had moved away.

    Unknown on either side cannot prove a mismatch, so it does not block --
    ``create_session`` does not set a ``conversation_id``, and denying there
    would drop the artifacts of a first turn that never left its conversation.
    It is logged, because an unprovable check is worth seeing in the record.
    """
    if conversation_id and conversation_id in session.context.get(
        _RUN_CONVERSATIONS, []
    ):
        return True
    current = session.context.get("conversation_id")
    if not conversation_id or not current:
        logger.warning(
            "Cannot confirm the connection is still on run conversation %s "
            "(session records %s); merging without the isolation check",
            sanitize_for_logging(str(conversation_id)),
            sanitize_for_logging(str(current)),
        )
        return True
    return str(current) == str(conversation_id)


def _signature(meta):
    """A hashable stand-in for an entry, ignoring the provenance stamp.

    Equality is one of the three identity signals, and the connection map is
    unbounded, so comparing entry-by-entry would make every miss a full scan
    with a dict copy per comparison. Hash the content once instead.
    """
    bare = _strip_provenance(meta)
    try:
        return json.dumps(bare, sort_keys=True, default=str)
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return repr(bare)


def _strip_provenance(meta):
    """An entry as it read before the merge or the seed marked it."""
    if isinstance(meta, dict) and any(m in meta for m in _PROVENANCE_MARKERS):
        return {k: v for k, v in meta.items() if k not in _PROVENANCE_MARKERS}
    return meta


class _FileIndex:
    """A connection file map, indexed for repeated same-file lookups.

    The map grows for the life of the socket and every merge asks the same two
    questions of it, so scanning it per artifact makes a merge quadratic. Build
    the indexes once and keep them current as entries land.
    """

    def __init__(self, target: dict):
        self.target = target
        self.by_key = {}
        self.by_advertised = {}
        self.by_signature = {}
        for name, meta in target.items():
            self._index(name, meta)

    def _index(self, name, meta) -> None:
        self.by_signature.setdefault(_signature(meta), name)
        if not isinstance(meta, dict):
            return
        key = meta.get("key")
        if key:
            self.by_key.setdefault(key, name)
        advertised = meta.get("original_filename")
        if advertised and meta.get(_MERGED_FROM_RUN):
            self.by_advertised.setdefault(advertised, name)

    def find(self, meta, by_advertised_name=True):
        """The name under which this same file is already held, if it is.

        ``by_advertised_name`` is off for an entry this connection seeded: it
        is the user's own file riding back out of a run that did not produce
        it, and must never take over an artifact's slot by advertising the
        same name.

        Order matters. A shared storage key is proof. Then plain equality --
        the copy this connection seeded coming home -- which must be asked
        *before* the advertised name: ``_seed_run_session_files`` copies the
        user's attachments into every run map, and an attachment that merely
        advertises the same name as some earlier artifact would otherwise take
        that artifact's slot. Matching itself by equality first means an
        incoming entry only ever reaches advertised-name matching when it is
        genuinely new to this map, i.e. run output.
        """
        if isinstance(meta, dict):
            key = meta.get("key")
            if key and key in self.by_key:
                return self.by_key[key]
        held_name = self.by_signature.get(_signature(meta))
        if held_name is not None:
            return held_name
        if by_advertised_name and isinstance(meta, dict):
            advertised = meta.get("original_filename")
            if advertised and advertised in self.by_advertised:
                return self.by_advertised[advertised]
        return None

    def put(self, name, meta) -> None:
        """Install ``meta`` at ``name``, retiring whatever it replaces.

        The outgoing entry's key and advertised name must leave the indexes
        with it. Leaving a superseded key indexed would make a later artifact
        in the same run map look like this already-updated name and be dropped
        instead of filed.
        """
        outgoing = self.target.get(name)
        if name in self.target:
            signature = _signature(outgoing)
            if self.by_signature.get(signature) == name:
                del self.by_signature[signature]
        if isinstance(outgoing, dict):
            key = outgoing.get("key")
            if key and self.by_key.get(key) == name:
                del self.by_key[key]
            advertised = outgoing.get("original_filename")
            if advertised and self.by_advertised.get(advertised) == name:
                del self.by_advertised[advertised]
        self.target[name] = meta
        self._index(name, meta)

    def is_from_run(self, name) -> bool:
        """Whether the entry at ``name`` was written by a merge."""
        held = self.target.get(name)
        return isinstance(held, dict) and bool(held.get(_MERGED_FROM_RUN))


def _merge_one_file(
    index: _FileIndex, name: str, meta, run_session_id=None, preserve=False
) -> None:
    """Add one run artifact to a file map without displacing another file.

    Some slot already holds *this* file: refresh it in place, wherever it ended
    up -- which keeps the seed/merge round trip idempotent and stops a tool
    that re-emits its output every turn from piling up a copy per turn. The
    scan comes first, before the name is even checked: an artifact that already
    sits under a suffixed key must not also take the plain name, or
    ``_resolve_session_file`` sees one file twice and reports it missing.

    Otherwise the name is free and it is taken, or two different files want one
    label and neither may be dropped: the slot's occupant keeps the plain name
    and the newcomer takes a suffixed key from the same helper the artifact
    ingest path uses, so session keys stay in one format that
    ``sanitize_filename`` round-trips.

    ``preserve`` copies each entry's provenance verbatim instead of deciding
    it, for replaying an already-merged map onto a replacement session.

    Provenance comes from the seed marker the entry carries, not from the map
    it is landing in. Every file the connection owns is seeded into each run
    and merged back, and reading provenance off the target would mark those
    copies as run output whenever the target cannot contradict it -- an empty
    one, say, because the session object was replaced. They would then join
    advertised-name matching, and the next same-named artifact would take the
    attachment's slot, which is exactly what the stamp exists to prevent.
    """
    from_run = not (
        isinstance(meta, dict) and meta.get(_SEEDED_FROM_CONNECTION)
    )
    held_name = index.find(meta, by_advertised_name=from_run)
    if held_name is not None:
        # The key may have moved (the ingest path re-uploads a re-emitted
        # artifact), so take the newer ref rather than keeping one that points
        # at superseded bytes. A file the connection seeded keeps whatever
        # provenance the slot already had.
        if preserve:
            refreshed = meta
        elif from_run:
            refreshed = _stamp(meta, True)
        else:
            refreshed = _stamp(meta, index.is_from_run(held_name))
        index.put(held_name, refreshed)
        return
    if name not in index.target:
        index.put(name, meta if preserve else _stamp(meta, from_run))
        return
    assigned = FileManager.unique_key(index.target, name)
    # The one merge outcome that changes what the user sees, and the
    # ``files_update`` frame announcing it is deferred -- so leave a trace.
    logger.info(
        "Run %s produced %s, which collides with a different file already in "
        "the session; filed it under %s",
        sanitize_for_logging(str(run_session_id)),
        sanitize_for_logging(name),
        sanitize_for_logging(assigned),
    )
    index.put(assigned, meta if preserve else _stamp(meta, from_run))


def _stamp(meta, from_run: bool):
    """``meta`` marked as run output, or explicitly not.

    The seed marker never survives into the connection map; it only ever
    described the copy's trip through a run session.
    """
    bare = _strip_provenance(meta)
    if not isinstance(bare, dict) or not from_run:
        return bare
    return {**bare, _MERGED_FROM_RUN: True}


async def _release_conversation_mcp_sessions(chat_service, conversation_id, user_email) -> None:
    """Release a conversation's MCP sessions on the manager that serves chat.

    Issue #1013: this used to import a package-level ``mcp_tool_manager``
    singleton -- a second ``MCPToolManager`` no client was ever served by -- so
    releasing here cleared the wrong instance's state and the live manager's
    sessions and per-user clients leaked. Every release path now goes through
    the DI-managed runtime manager this chat service was built with, the same
    one ``handle_reset_session`` releases on.
    """
    release_sessions = getattr(chat_service.tool_manager, "release_sessions", None)
    if release_sessions is not None:
        await release_sessions(conversation_id, user_email=user_email)


async def _release_finished_run(
    chat_service,
    run_registry,
    run_id,
    session_id,
    conversation_id,
    user_email,
    *,
    connection_session_id,
):
    """Free what a finished run owned (issue #884).

    Every tracked run gets its own ``Session``, so without this each completed
    run leaves an entry behind in the process-wide session repository -- a slow
    leak that a long-lived server would never recover from. The conversation's
    MCP sessions go too, but only once no *other* run still owns that
    conversation: the whole point of the earlier changes is that navigation and
    disconnect no longer tear those down while work is in flight, and this must
    not reintroduce that by the back door.

    That per-run release is deliberate (issue #1013 made it real): a
    conversation's MCP sessions and per-user clients are treated as owned by
    the runs executing against it, not by the wall-clock lifetime of the tab.
    A stateful MCP server therefore starts each turn with fresh sessions
    whenever the previous turn's run was the last one in that conversation;
    state that must survive across turns belongs in the server's own durable
    store keyed by the conversation, not in the MCP session handle. Stateless
    servers are unaffected. The next turn reopens sessions transparently, so
    only server-side state carried in the session itself is lost.

    Never raises: this runs in the cleanup path of a task that may already be
    unwinding from a cancellation, and a failure to tidy up must not replace
    the outcome the user is waiting to see.
    """
    try:
        if session_id is not None:
            # Before the session goes: hand its file map back to the
            # connection, which outlives the run and is what a download frame
            # searches first (issue #953).
            if connection_session_id is not None:
                await _merge_run_session_files(
                    chat_service, session_id, connection_session_id, conversation_id
                )
            await chat_service.end_session(session_id)
            # end_session only marks the session inactive. For a connection's
            # session that is right -- it is reused for the life of the socket
            # -- but a run's session is single-use: every run gets a fresh id,
            # so nothing can ever reach this one again and leaving the record
            # behind grows the repository by one entry per run, forever.
            delete = getattr(chat_service.session_repository, "delete", None)
            if delete is not None:
                await delete(session_id)
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("Error ending session for run %s: %s", run_id, e)

    try:
        if conversation_id and run_registry.active_for_conversation(
            conversation_id, user_email
        ) is None:
            await _release_conversation_mcp_sessions(chat_service, conversation_id, user_email)
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("Error releasing MCP sessions for run %s: %s", run_id, e)


# Seconds to wait for a cancelled plain turn to unwind.
SUPERSEDED_TURN_CANCEL_TIMEOUT = 5.0


@dataclass
class _ConnectionWork:
    """Work that belongs to this socket's own session rather than to a run.

    A manual compaction rewrites the connection session's history. The tasks of
    plain turns are kept here too, because a Stop marks the run terminal and
    drops the registry's reference to its task while the task is still
    committing the interrupted turn; reset and compaction must still wait for
    it. ``stragglers`` are the ones a bounded wait gave up on.
    """

    compaction: Optional["asyncio.Task"] = None
    turns: List["asyncio.Task"] = field(default_factory=list)
    stragglers: List["asyncio.Task"] = field(default_factory=list)

    def track(self, task: "asyncio.Task") -> None:
        self.turns = [t for t in self.turns if not t.done()]
        self.turns.append(task)

    def live_turns(self) -> List["asyncio.Task"]:
        self.turns = [t for t in self.turns if not t.done()]
        return list(self.turns)

    def compacting(self) -> bool:
        return self.compaction is not None and not self.compaction.done()

    def cancel_stragglers(self) -> int:
        """Cancel cancelled turns that did not unwind in time; drop finished ones."""
        self.stragglers = [t for t in self.stragglers if not t.done()]
        for task in self.stragglers:
            task.cancel()
        return len(self.stragglers)

    def busy(self) -> bool:
        return self.compacting() or bool(self.live_turns())


async def _cancel_connection_turns(registry, session_id, user_email, work, *, include_compaction=False) -> bool:
    """Cancel the plain turns running on this connection's session, and wait.

    Two turns must not share one session: a chat frame for another conversation
    used to start beside the running one, leaving it executing with nothing
    pointing at it. Cancel it and wait for it to unwind so its session hold is
    released before the new turn opens one. This includes a turn a Stop already
    cancelled but that is still committing. Runs with their own session are
    never touched, so a background run in another conversation keeps going.

    Returns True when a turn was running or still unwinding.
    """
    work.cancel_stragglers()
    for record in registry.active_bound_to(session_id):
        registry.cancel(record.run_id, user_email)
    tasks = work.live_turns()
    for task in tasks:
        task.cancel()
    if include_compaction and work.compacting():
        work.compaction.cancel()
        tasks.append(work.compaction)
    if not tasks:
        return False
    # ``wait`` reports completion without re-raising the task's own
    # CancelledError into this coroutine. Bounded: a tool that resists
    # cancellation must not hold this connection's receive loop, and with
    # it every later chat, Stop and approval frame.
    _done, pending = await asyncio.wait(tasks, timeout=SUPERSEDED_TURN_CANCEL_TIMEOUT)
    if pending:
        # Keep them reachable: Stop, reset and the disconnect cleanup cancel
        # them again, so a late unwinding is still driven by this connection.
        logger.warning("A cancelled turn did not unwind within %ss; continuing", SUPERSEDED_TURN_CANCEL_TIMEOUT)
        work.stragglers.extend(pending)
    return True


async def _connection_conversation_id(chat_service, session_id) -> str:
    """The conversation a turn without an id runs in: the one its session holds.

    ``handle_chat_message`` binds the same value, so the run and the saved
    conversation are keyed by one id. A session that has none yet is keyed by
    its own id, as the service does.
    """
    try:
        session = await chat_service.session_repository.get(session_id)
        current = session.context.get("conversation_id") if session else None
    except Exception:
        current = None
    return current if isinstance(current, str) and current else str(session_id)


def _conversation_access_error(chat_service, conversation_id, user_email):
    """The error frame refusing a client-supplied conversation id, or None.

    Issue #958: this runs *before* a run is admitted, because the service's
    own check (the same method) only fires once the turn is already executing
    -- too late to keep ``run_started`` from announcing a run that then dies
    on authorization. The frame carries the message and error type the
    service would have raised, so the refusal reads the same to a client;
    it additionally carries the refused conversation id (the other
    admission refusals -- run limit, busy conversation -- do the same), and
    the difference from the service path is that no run record exists
    around it.

    A conversation that is not stored yet is allowed through (a minted id,
    or a run still in flight); the in-flight variant -- claiming a
    conversation another user's run is executing under -- is addressed
    separately in PR #956.

    A lookup that *raises* (the chat-history store unreachable or locked)
    must not tear down the socket the way it would from the receive loop:
    inside the turn it used to be contained as the per-turn ``unexpected``
    error. The question is equally unanswerable either way, so the failure
    is refused too -- the same fail-closed answer the check gives a repo
    that cannot answer at all -- and the exception is logged because the
    frame deliberately says nothing about what broke.
    """
    try:
        chat_service.validate_conversation_id_owner(conversation_id, user_email)
    except AuthorizationError as e:
        return {
            "type": "error",
            "message": str(e.message if hasattr(e, "message") else e),
            "error_type": "authorization",
            "conversation_id": conversation_id,
        }
    except Exception:
        logger.error(
            "Conversation ownership check failed for %s; refusing before "
            "run admission",
            sanitize_for_logging(str(conversation_id)),
            exc_info=True,
        )
        return {
            "type": "error",
            "message": (
                "Conversation access could not be verified. "
                "Please try again."
            ),
            "error_type": "unexpected",
            "conversation_id": conversation_id,
        }
    return None


def _download_session_candidates(run_registry, session_id, user_email: str, data: dict):
    """Sessions to search for a downloadable file, most likely first.

    The connection session comes first. After it come the sessions of this
    user's runs -- the run the frame names, if it names one, then the rest --
    because a file a background run produced is registered on the run's own
    session. Every candidate is a run owned by ``user_email`` (the registry
    lookups are ownership-checked) and ``handle_download_file`` re-checks the
    user against the file itself, so widening the search does not widen access.
    """
    candidates = [session_id]

    def _add(record):
        if record is not None and record.session_id not in candidates:
            candidates.append(record.session_id)

    _add(run_registry.get_for_user(data.get("run_id"), user_email))
    _add(run_registry.active_for_conversation(data.get("conversation_id"), user_email))
    for record in run_registry.records_for_user(user_email or ""):
        _add(record)
    return candidates


# Download failures, most worth showing the user first. One download frame is
# tried against several candidate sessions, and the reply the user sees should
# be the one that says something about *their* file: a candidate session that
# no longer exists says nothing at all, so it must never mask a real lookup or
# storage failure from another candidate (issue #953). Ranking on the
# machine-readable code rather than the display text keeps this independent of
# how the messages are worded.
# ``None`` is the slot an unrecognised code takes: it may name a real problem,
# but not one we can claim is about this file, so it sorts below every known
# answer and above "no session". Giving it a rank of its own (rather than
# sharing one) keeps the choice independent of the order candidates are tried.
_DOWNLOAD_ERROR_PRIORITY = (
    DownloadError.BAD_REQUEST.value,
    DownloadError.NOT_FOUND.value,
    DownloadError.STORAGE.value,
    None,
    DownloadError.NO_SESSION.value,
)
_DOWNLOAD_UNKNOWN_RANK = _DOWNLOAD_ERROR_PRIORITY.index(None)


def _download_error_rank(response: dict) -> int:
    """Rank a failed download reply; lower is more worth showing the user."""
    code = response.get("error_code") or ""
    try:
        return _DOWNLOAD_ERROR_PRIORITY.index(code)
    except ValueError:
        return _DOWNLOAD_UNKNOWN_RANK


async def _resolve_download(chat_service, candidates, filename, user_email, s3_key):
    """Try each candidate session for one file; return the best reply.

    Stops at the first success. When every candidate fails, returns the most
    informative failure rather than whichever happened to come last -- the loop
    used to keep the last, so a reaped run session's "no session" overwrote the
    connection session's accurate "file not found".
    """
    best = None
    for candidate_session_id in candidates:
        attempt = await chat_service.handle_download_file(
            session_id=candidate_session_id,
            filename=filename,
            user_email=user_email,
            s3_key=s3_key,
        )
        if not attempt.get("error"):
            return attempt
        if best is None or _download_error_rank(attempt) < _download_error_rank(best):
            best = attempt
    return best


# Conversations whose tracked runs this connection started, since the last time
# the user navigated. A run's artifacts come home only if its conversation is
# still one of them, and New Chat / conversation restore clear the record. A
# single ``conversation_id`` cannot stand in for this: the connection session's
# own id is written only by a turn that runs *against* it, which a tracked run
# never does, and overwriting it per run would make two runs in two
# conversations last-writer-wins -- the earlier one's artifacts dropped.
_RUN_CONVERSATIONS = "run_conversations"

# A connection cannot navigate faster than it can start runs, so this only ever
# has to hold the conversations of runs in flight plus a little history. The cap
# is what keeps a long-lived socket from growing the list without bound.
_MAX_RUN_CONVERSATIONS = 64

# ``create_session`` overwrites whatever is stored under the id, so two runs
# starting at once on a connection with no session yet would each install one
# and the loser's merge would write into a discarded object. The get-or-create
# below is short and never blocks on I/O, so one lock for the process costs
# nothing and removes the window.
_connection_session_lock = asyncio.Lock()


async def _persist_session(chat_service, session) -> None:
    """Publish ``session`` to a shared store (issue #1091); a no-op without one."""
    persist = getattr(chat_service, "persist_session", None)
    if session is not None and callable(persist):
        await persist(session)


def _usable_request_id(data):
    """The client's navigation ``request_id`` when it is a short string, else None."""
    request_id = data.get("request_id") if isinstance(data, dict) else None
    if isinstance(request_id, str) and 0 < len(request_id) <= 64:
        return request_id
    return None


def _echo_request_id(data, response) -> None:
    """Copy the client's ``request_id`` onto the reply to a navigation frame.

    ``reset_session`` and ``restore_conversation`` are answered with
    ``session_reset`` / ``conversation_restored``, or an ``error`` that names
    nothing. A client that holds such a frame until it is acknowledged (issue
    #1223) sends a ``request_id`` and matches the reply by it. Absent or
    oversized ids are not echoed, so older clients see no change.
    """
    request_id = _usable_request_id(data)
    if request_id is not None and isinstance(response, dict):
        response["request_id"] = request_id


# Marks a tracked run's own session, which belongs to the run rather than to a
# connection and so can never be resumed by one.
_RUN_SESSION_MARKER = "tracked_run_session"

# Query parameter a reconnecting client uses to name its previous session.
RESUME_SESSION_PARAM = "resume_session"


# How long the resume waits for the conversation store to say whether the
# conversation a session carries is stored. A store that does not answer counts
# as "stored" (fail closed).
_STORE_LOOKUP_TIMEOUT_SECONDS = 5.0
# The lookup runs on its own small pool, not the loop's default executor: a
# lookup that outlives its wait keeps its thread (and pooled connection), so a
# store that hangs parks at most this many per process and does not stall other
# ``to_thread`` work. The pool lives as long as the process and is deliberately
# never shut down.
_STORE_LOOKUP_MAX_THREADS = 4
_STORE_LOOKUP_EXECUTOR = ThreadPoolExecutor(
    max_workers=_STORE_LOOKUP_MAX_THREADS, thread_name_prefix="atlas-resume-lookup"
)
# Lookups running or queued. A lookup past this limit is not submitted and is
# answered fail closed, so reconnects against a hung store cannot pile up work.
_STORE_LOOKUP_MAX_PENDING = 64
_store_lookups_pending = 0
_store_lookups_pending_lock = threading.Lock()


def _admit_store_lookup() -> bool:
    global _store_lookups_pending
    with _store_lookups_pending_lock:
        if _store_lookups_pending >= _STORE_LOOKUP_MAX_PENDING:
            return False
        _store_lookups_pending += 1
        return True


def _run_admitted_store_lookup(lookup, conversation_id, deadline) -> bool:
    global _store_lookups_pending
    try:
        if time.monotonic() >= deadline:
            # Its caller stopped waiting while it was queued: skip the query.
            return True
        return lookup(conversation_id) is not None
    except Exception:
        logger.warning("Could not check whether a resumed conversation is stored", exc_info=True)
        return True
    finally:
        with _store_lookups_pending_lock:
            _store_lookups_pending -= 1


async def _conversation_may_be_stored(chat_service, conversation_id) -> bool:
    """Whether writing into ``conversation_id`` could overwrite a stored record.

    Answered fail closed. False only when there is nothing to overwrite: no
    conversation store at all, or a store that answers and has no record. A
    record of any owner, a failing lookup and a store that cannot answer
    ownership questions all count as "may be stored". Failing closed is cheap:
    the only effect is that the resumed session's next chat starts in a fresh
    conversation, while a wrong "not stored" risks saving over a real one.
    """
    repository = getattr(chat_service, "conversation_repository", None)
    if repository is None or not conversation_id:
        return False
    lookup = getattr(repository, "get_conversation_owner", None)
    if not callable(lookup):
        return True
    if not _admit_store_lookup():
        logger.warning("Too many resumed-conversation checks are waiting on the store; assuming it is stored")
        return True
    try:
        # Synchronous store query: keep it off the event loop, and do not let a
        # hung store hold the handshake (the thread itself cannot be cancelled).
        # Shielded so a lookup whose caller timed out keeps its place in the
        # pending count until it leaves the pool.
        lookup_done = asyncio.get_running_loop().run_in_executor(
            _STORE_LOOKUP_EXECUTOR,
            contextvars.copy_context().run,
            _run_admitted_store_lookup,
            lookup,
            str(conversation_id),
            time.monotonic() + _STORE_LOOKUP_TIMEOUT_SECONDS,
        )
        return await asyncio.wait_for(asyncio.shield(lookup_done), _STORE_LOOKUP_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        logger.warning("Checking whether a resumed conversation is stored timed out; assuming it is")
        return True
    except Exception:
        # The place is not given back here: a submission can fail after the
        # lookup is queued, and the worker that takes it gives the place back.
        # One that fails before queuing (pool shut down, at process exit) keeps it.
        logger.warning("Could not start checking whether a resumed conversation is stored", exc_info=True)
        return True


async def _resume_connection_session(chat_service, requested, user_email):
    """Take over the session a reconnecting client names, or return None.

    Issue #1091: a client whose socket dropped reconnects -- possibly to
    another replica behind the load balancer -- and names the session it had.
    With a shared session store that session's history, file map, conversation
    and classification bindings come back; with the process-local store only a
    reconnect to the same process finds it.

    The session must belong to the authenticated user and must be a
    connection's session (never a tracked run's). Taking it over stamps this
    connection as its owner and writes it, so the old connection's late
    teardown sees it was superseded, and a stale copy elsewhere can no longer
    overwrite it (the shared store versions every write). Any failure -- an
    unknown id, another user's session, an unreachable store, a lost write
    race -- returns None and the connection starts a fresh session, exactly
    as every connection did before.
    """
    if not requested or not isinstance(requested, str):
        return None
    try:
        session_id = UUID(requested.strip())
    except ValueError:
        return None
    try:
        session = await chat_service.session_repository.get(session_id)
    except SessionStoreUnavailableError:
        logger.warning("Session store unavailable; starting a fresh session instead of resuming")
        return None
    if session is None:
        return None
    if not user_email or session.user_email != user_email:
        logger.warning(
            "Refused to resume session %s: it belongs to another user",
            sanitize_for_logging(str(session_id)),
        )
        return None
    if session.context.get(_RUN_SESSION_MARKER):
        return None
    if session.active:
        # The previous connection has not finished tearing down -- its socket
        # may not have been noticed closing yet, or its turn is still
        # unwinding. Taking over now would race that teardown for the same
        # session, so this connection starts fresh, as it always used to.
        logger.info(
            "Not resuming session %s: its previous connection is still active",
            sanitize_for_logging(str(session_id)),
        )
        return None
    # Work on a detached copy: a turn of the old connection that is still
    # unwinding holds the stored object and must not see this connection's
    # changes, nor make its late writes through it.
    session = decode_session(encode_session(session), session.store_version)
    session.active = True
    session.connection_owner = chat_service.connection_id
    # Issue #1217: the client may have started a new chat while it was
    # disconnected, and its reset_session frame went nowhere. The session
    # still names the conversation the previous connection was in, so decide
    # here, once, that the next chat is a new conversation. A client that is
    # continuing the old one names it on its frames and is hydrated from the
    # store as always. The decision is part of the adopted snapshot: there is
    # no per-frame state to arm, consume or lose on a refused or failed frame.
    carried_conversation = session.context.get("conversation_id")
    if await _conversation_may_be_stored(chat_service, carried_conversation):
        new_conversation = chat_service.rebind_to_new_conversation(session)
        # A tracked run of the abandoned conversation may still be going; its
        # artifacts must not come home to the new one (as for New Chat).
        forget_run_conversations(session)
        logger.info(
            "Resumed session %s: rebound from conversation %s to new conversation %s",
            sanitize_for_logging(str(session_id)),
            sanitize_for_logging(str(carried_conversation)),
            sanitize_for_logging(new_conversation),
        )
    if not await chat_service.persist_session(session, adopt=True):
        return None
    chat_service.restore_connection_state(session)
    logger.info(
        "Resumed session %s for user %s on a new connection",
        sanitize_for_logging(str(session_id)),
        sanitize_for_logging(user_email),
    )
    return session


def _superseded_connection(chat_service, session) -> bool:
    """True when another connection has resumed ``session`` since this one made it."""
    owner = getattr(session, "connection_owner", None)
    mine = getattr(chat_service, "connection_id", None)
    return isinstance(owner, str) and isinstance(mine, str) and owner != mine


async def _ensure_connection_session(chat_service, connection_session_id, user_email):
    """The connection's session, created if this connection has none yet.

    A session is otherwise created lazily, by the first turn that runs against
    it -- and on a connection whose every turn is a tracked run there is no such
    turn, because a tracked run executes against its own session. Nothing shows
    until the run ends and :func:`_merge_run_session_files` looks for somewhere
    to put the artifacts, finds no session, and reads the absence as a closed
    socket (issue #953 follow-up): the artifacts are dropped, and the download
    answers "Session or file manager not available" because the first candidate
    session it tries is that same missing one.

    Returns ``None`` if the session could not be created -- a ``SessionStart``
    hook may deny it. That costs the merge, not the run: the caller carries on
    and seeds the run session regardless.
    """
    async with _connection_session_lock:
        session = await chat_service.session_repository.get(connection_session_id)
        if session is not None:
            return session
        try:
            return await chat_service.create_session(
                connection_session_id, user_email
            )
        except Exception as e:
            logger.warning(
                "Could not create connection session %s; a tracked run's files "
                "will not be merged back: %s",
                sanitize_for_logging(str(connection_session_id)),
                sanitize_for_logging(str(e)),
            )
            return None


def _record_run_conversation(connection_session, conversation_id) -> None:
    """Note that this connection started a run in ``conversation_id``."""
    if connection_session is None or not conversation_id:
        return
    known = connection_session.context.setdefault(_RUN_CONVERSATIONS, [])
    if conversation_id in known:
        return
    known.append(conversation_id)
    if len(known) > _MAX_RUN_CONVERSATIONS:
        del known[:-_MAX_RUN_CONVERSATIONS]


def _compaction_refused(conversation_id: Optional[str]) -> dict:
    """Ends a client's pending manual compaction after a refusal (issue #877).

    ``silent``: the error frame sent alongside already tells the user why.
    """
    return {
        "type": "context_compaction",
        "status": "failed",
        "trigger": "manual",
        "silent": True,
        "conversation_id": conversation_id,
    }


def _normalize_conversation_id(raw: Any) -> Optional[str]:
    """The client's conversation id as every check on the chat path sees it.

    Whitespace is stripped and anything that is not a non-empty string is
    treated as absent, so a padded or malformed id cannot read as one value
    to the ownership guard and another to run admission.
    """
    if not isinstance(raw, str):
        return None
    return raw.strip() or None


def _run_title_from_frame(data: dict) -> Optional[str]:
    """The run's title from the chat frame that admitted it.

    Plain-text turns carry their prompt as ``content``; a multimodal turn
    carries a list of parts, whose first text item names the run. Anything
    else yields no title rather than raising at admission.
    """
    content = data.get("content")
    if isinstance(content, str):
        return content.strip() or None
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str) and text.strip():
                    return text.strip() or None
    return None


def forget_run_conversations(session) -> None:
    """Drop the record when the user navigates away.

    New Chat and conversation restore are the two things that move a connection
    off the conversations its runs belong to. New Chat installs a fresh Session
    (so the record goes with the old one); restore keeps the object, so it has
    to be cleared by hand.
    """
    if session is not None:
        session.context.pop(_RUN_CONVERSATIONS, None)


async def _seed_run_session_files(
    chat_service,
    connection_session_id,
    run_session_id,
    user_email: str,
    *,
    conversation_id: Optional[str] = None,
) -> None:
    """Give a tracked run's session the files attached to the connection.

    ``attach_file`` writes into the connection session's ``context["files"]``.
    A tracked run executes against its own Session (so two conversations never
    share one history object), which would otherwise start with no file map at
    all, making a just-attached file invisible to the very turn that was sent
    to act on it.

    Also creates the connection session when this connection has none yet, and
    records the conversation the run belongs to, so that the merge at the end of
    the run has somewhere to put the artifacts and can tell it is still the
    right place to put them.
    """
    if run_session_id == connection_session_id:
        return
    connection_session = await _ensure_connection_session(
        chat_service, connection_session_id, user_email
    )
    try:
        _record_run_conversation(connection_session, conversation_id)
        files = connection_session.context.get("files") if connection_session else None
        run_session = await chat_service.session_repository.get(run_session_id)
        if run_session is None:
            run_session = await chat_service.create_session(run_session_id, user_email)
        if not run_session.context.get(_RUN_SESSION_MARKER):
            run_session.context[_RUN_SESSION_MARKER] = True
            # Stored now, not at the run's first commit, so no connection can
            # resume the run's session in the meantime.
            await _persist_session(chat_service, run_session)
        if files:
            run_session.context.setdefault("files", {}).update({
                name: (
                    {**meta, _SEEDED_FROM_CONNECTION: True}
                    if isinstance(meta, dict) else meta
                )
                for name, meta in files.items()
            })
    except Exception as e:  # pragma: no cover - defensive
        # A missing file map must not stop the run from starting; the turn
        # simply behaves as it did before this seeding existed.
        logger.warning("Could not seed run session files: %s", e)


def _resume_waiting_run(run_registry, user_email: str, data: dict) -> None:
    """Move a run back to ``running`` after the input it was waiting on arrives.

    The response frame may name its run; when it does not (older clients, and
    MCP elicitations that only carry an elicitation id) fall back to the user's
    single waiting run. Falling back only when exactly one run is waiting keeps
    the guess safe: with two paused runs the status simply stays as it is until
    the run itself reports progress, rather than clearing the wrong one.
    """
    record = run_registry.get_for_user(data.get("run_id"), user_email)
    if record is None:
        record = run_registry.active_for_conversation(
            data.get("conversation_id"), user_email
        )
    if record is None and (data.get("run_id") or data.get("conversation_id")):
        # The response named its run and that run is not on this replica.
        # Guessing the user's one waiting run here would answer a different
        # conversation's request that happens to share call_0 (issue #1122).
        return
    if record is None:
        waiting = [
            r
            for r in run_registry.active_for_user(user_email)
            if r.status == RunStatus.WAITING_FOR_INPUT
        ]
        if len(waiting) != 1:
            return
        record = waiting[0]
    if record.status == RunStatus.WAITING_FOR_INPUT:
        # Resume only the request that was answered. With several tools
        # paused in parallel -- one agent step, several approval-gated
        # calls -- the others still need their answers: going straight back
        # to ``running`` would drop their replayable requests and hide the
        # "Needs approval" marker while their executors sit blocked.
        run_registry.answer_pending_request(
            record.run_id,
            tool_call_id=data.get("tool_call_id"),
            elicitation_id=data.get("elicitation_id"),
        )


async def cleanup_disconnected_session(
    chat_service,
    session_id,
    user_email,
    work,
    connection_run_ids=None,
):
    """Tear down a session whose websocket has closed.

    Cancels the plain turns running on this socket's session before releasing
    resources: without this the background chat task keeps streaming tokens,
    calling tools and holding MCP sessions against a session that end_session()
    is about to tear down -- work nobody can receive.  Mirrors the
    stop_streaming/reset_session paths.

    Runs with their own session (issue #884) are the deliberate exception. A
    run owns its own Session, its own conversation and its own MCP sessions,
    and it is not owned by this socket: closing the tab must not stop the
    agent. Those runs are marked detached and left executing, and this function
    must not release resources belonging to a conversation one of them still
    owns -- otherwise the run would keep going with its MCP clients pulled out
    from under it.
    """
    registry = get_run_registry()
    for record in registry.active_bound_to(session_id):
        logger.info("Cancelling run %s (client disconnected)", record.run_id)
        registry.cancel(record.run_id, user_email or "")
    surviving = [
        r for r in registry.active_for_user(user_email or "")
        if connection_run_ids is None or r.run_id in connection_run_ids
    ]
    for record in surviving:
        registry.mark_detached(record.run_id)
    if surviving:
        logger.info(
            "Client disconnected; leaving %d run(s) executing in the background",
            len(surviving),
        )

    work.cancel_stragglers()
    for task in work.live_turns():
        task.cancel()
    if work.compacting():
        logger.info("Cancelling compaction (client disconnected)")
        work.compaction.cancel()

    # Release MCP sessions for this conversation, unless a surviving run still
    # owns that conversation.
    try:
        session = await chat_service.session_repository.get(session_id)
    except SessionStoreUnavailableError:
        # Redis is down and this replica holds no copy: there is nothing to
        # release by conversation, but the session's per-connection state
        # must still be torn down below.
        session = None
    if session is not None and _superseded_connection(chat_service, session):
        # The client reconnected and resumed this session on a new connection
        # (issue #1091). Its MCP sessions and the session itself now belong to
        # that connection; tearing them down here would pull them out from
        # under it.
        logger.info(
            "WebSocket for session %s closed after another connection resumed it; "
            "leaving the session to that connection",
            sanitize_for_logging(str(session_id)),
        )
        return
    if session:
        conv_id = session.context.get("conversation_id", str(session_id))
        # Ask the registry, not this connection's run set: a run started in
        # another tab owns this conversation just as much, and closing *this*
        # tab must not pull its MCP sessions out from under it. `surviving`
        # is connection-scoped and would be empty in exactly that case.
        still_owned = (
            registry.active_for_conversation(conv_id, user_email or "") is not None
        )
        if still_owned:
            logger.info(
                "Keeping MCP sessions for conversation %s; a run still owns it",
                sanitize_for_logging(str(conv_id)),
            )
        else:
            try:
                await _release_conversation_mcp_sessions(chat_service, conv_id, user_email)
            except Exception as e:
                logger.warning("Error releasing MCP sessions on disconnect: %s", e)
    await chat_service.end_session(session_id)
    logger.info(f"WebSocket connection closed for session {session_id}")


def _ensure_feedback_directory():
    """Ensure feedback storage directory exists at startup."""
    config = app_factory.get_config_manager()
    if config.app_settings.runtime_feedback_dir:
        feedback_dir = Path(config.app_settings.runtime_feedback_dir)
    else:
        project_root = Path(__file__).resolve().parents[1]
        feedback_dir = project_root / "runtime" / "feedback"
    try:
        feedback_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"Feedback directory ready: {feedback_dir}")
    except Exception as e:
        logger.warning(f"Could not create feedback directory {feedback_dir}: {e}")


# How often the run sweeper checks for over-budget runs. A run's wall-clock
# limit is measured in minutes to hours, so a coarse tick is plenty and keeps
# an idle server genuinely idle.
RUN_SWEEP_INTERVAL_SECONDS = 30


async def _run_limit_sweeper(config):
    """Enforce the per-run wall-clock limit and reap old run records (#884)."""
    registry = get_run_registry()
    while True:
        try:
            await asyncio.sleep(RUN_SWEEP_INTERVAL_SECONDS)
            registry.enforce_wall_clock(config.app_settings.max_run_wall_clock_seconds)
            registry.reap_terminal()
            # Dependency probes and the [COORD] summary line (issue #1129).
            await coordination_tick(app_factory)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - the sweeper must never die
            logger.warning("Run limit sweeper iteration failed", exc_info=True)


def _log_help_configuration() -> None:
    """Log how the Help page gets its content (issue #1107).

    A remote mode without a usable URL is a configuration error, and the
    operator has to see it in the log even if nobody opens the Help page.
    """
    config = resolve_help_config(app_factory.get_config_manager().app_settings)
    if config.error:
        report_help_config_problem(config)
        return
    if config.is_external_link:
        logger.info("Help page: external documentation link -> %s", config.content_url)
    elif config.is_remote_markdown:
        logger.info("Help page: remotely hosted Markdown from %s", config.content_url)
    else:
        logger.info("Help page: local Markdown")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    logger.info("Starting Chat UI Backend with modular architecture")

    # Initialize configuration
    config = app_factory.get_config_manager()

    from atlas.core.security_config import (
        resolve_bind_host,
        validate_capability_secret,
        validate_debug_configuration,
    )
    validate_debug_configuration(config.app_settings, resolve_bind_host())
    validate_capability_secret(config.app_settings.capability_token_secret)

    # CONFIG: Validate the MCP token encryption key at startup.
    #
    # The key is only resolved lazily, inside request handlers such as
    # GET /api/config. Without this check a server started with a missing
    # key (or with the .env.example placeholder still in place) boots
    # "healthy" — /api/health and /api/config/shell both return 200 — and
    # then answers /api/config with a bare 500 whose cause is invisible to
    # the frontend. Fail here instead, with the actionable message.
    from atlas.modules.mcp_tools.token_storage import resolve_encryption_key
    try:
        resolve_encryption_key(app_settings=config.app_settings)
    except RuntimeError as e:
        logger.error("STARTUP FAILED: %s", e)
        raise

    # Compliance levels without a required level leave "All Levels" turns
    # unchecked except for the RAG model floor (docs/admin/compliance.md).
    if (
        getattr(config.app_settings, "feature_compliance_levels_enabled", False) is True
        and getattr(config.app_settings, "compliance_level_required_effective", False) is not True
    ):
        logger.warning(
            "Compliance levels are enabled but not required: turns sent with no level "
            "skip the per-component classification checks. Set "
            "FEATURE_COMPLIANCE_LEVEL_REQUIRED=true to require a level on every turn."
        )

    # SECURITY WARNING: Check for missing proxy secret in production
    # Without header auth no identity header is trusted, so there is nothing
    # for the proxy secret to protect.
    if not config.app_settings.debug_mode and config.app_settings.feature_header_auth_enabled:
        if not config.app_settings.feature_proxy_secret_enabled:
            logger.warning(
                "SECURITY WARNING: Proxy secret validation is DISABLED in production. "
                "Without it, anyone with direct backend access can spoof the %s header. "
                "Set FEATURE_PROXY_SECRET_ENABLED=true and PROXY_SECRET to enable, "
                "or ensure the backend is only reachable through a trusted reverse proxy.",
                config.app_settings.auth_user_header
            )
        elif not config.app_settings.proxy_secret:
            logger.error(
                "SECURITY ERROR: Proxy secret is ENABLED but PROXY_SECRET is not set. "
                "All requests will be rejected (fail-closed). "
                "Set PROXY_SECRET to a strong random value in .env."
            )

    # SECURITY: Validate Globus session secret (runtime check, complements module-level gate)
    if config.app_settings.feature_globus_auth_enabled:
        _globus_secret = config.app_settings.globus_session_secret
        _GLOBUS_PLACEHOLDER = "atlas-globus-session-change-me"
        if not _globus_secret or _globus_secret == _GLOBUS_PLACEHOLDER:
            logger.error(
                "SECURITY ERROR: Globus auth is enabled but GLOBUS_SESSION_SECRET "
                "is not set (or is still the old placeholder value). "
                "Globus auth routes will reject requests. "
                "Set GLOBUS_SESSION_SECRET to a strong random value in .env."
            )

    # Shared infrastructure (issue #1091). A replica configured for Redis
    # sessions must not start without Redis: it would serve users from a
    # process-local store other replicas cannot see.
    try:
        await app_factory.start_shared_infrastructure()
    except Exception as e:
        logger.error("STARTUP FAILED: %s", e)
        await app_factory.stop_shared_infrastructure()
        raise

    logger.info(
        "Backend initialized with %d static LLM models and %d LiteLLM gateway(s)",
        len(config.llm_config.models),
        len(config.llm_config.litellm_gateways),
    )
    logger.info(f"MCP servers configured: {len(config.mcp_config.servers)}")

    # Report how the Help page gets its content (issue #1107). A
    # misconfiguration is an error the operator has to see, so it is logged
    # once at startup rather than only when somebody opens the Help page.
    _log_help_configuration()

    # Ensure feedback directory exists
    _ensure_feedback_directory()

    # Initialize MCP tools manager
    logger.info("Initializing MCP tools manager...")
    mcp_manager = app_factory.get_mcp_manager()

    try:
        logger.info("Step 1: Initializing MCP clients...")
        await mcp_manager.initialize_clients()
        logger.info("Step 1 complete: MCP clients initialized")

        logger.info("Step 2: Discovering tools...")
        await mcp_manager.discover_tools()
        logger.info("Step 2 complete: Tool discovery finished")

        logger.info("Step 3: Discovering prompts...")
        await mcp_manager.discover_prompts()
        logger.info("Step 3 complete: Prompt discovery finished")

        logger.info("MCP tools manager initialization complete")

        # Start auto-reconnect background task if enabled
        logger.info("Step 4: Starting MCP auto-reconnect (if enabled)...")
        await mcp_manager.start_auto_reconnect()
        logger.info("Step 4 complete: Auto-reconnect task started (if enabled)")

    except Exception as e:
        logger.error(f"Error during MCP initialization: {e}", exc_info=True)
        # Continue startup even if MCP fails
        logger.warning("Continuing startup without MCP tools")

    # The user-client cache sweeper must run even when MCP discovery
    # failed above: any per-user HTTP clients created later (e.g. on
    # reconnect or partial init) still need bounded eviction, otherwise
    # the leak guard this PR adds is silently disabled in degraded
    # startup.
    try:
        logger.info("Step 5: Starting MCP user client cache sweeper...")
        await mcp_manager.start_user_client_cache_sweeper()
        logger.info("Step 5 complete: User client cache sweeper started")
    except Exception as e:
        logger.error(f"Failed to start MCP user client cache sweeper: {e}", exc_info=True)

    # Preconfigured personas (issue #880): read the markdown folder once here so
    # a malformed file surfaces in the startup log rather than on a user's first
    # request, and so listing them never touches the filesystem per request.
    # ``reload()`` prints one clear line per persona for every misconfiguration
    # it detects (bad frontmatter, an unknown allowed_data_classifications
    # entry, ...) and logs the loaded count itself.
    try:
        from atlas.modules.prompts.persona_library import get_persona_library

        get_persona_library().reload()
    except Exception as e:
        logger.error(f"Failed to load preconfigured personas: {e}", exc_info=True)

    # Issue #884: runs outlive the socket that started them, so nothing else
    # would ever stop a detached run whose agent loop never terminates. This
    # sweeper is the wall-clock backstop, and it also reaps run records that
    # have aged past their retention window.
    run_reaper_task = asyncio.create_task(_run_limit_sweeper(config))
    # Issue #1128: the cap applies from the first request, whatever transport
    # it arrives on (admission re-applies it, so admin changes still land).
    apply_run_limit(config.app_settings)

    # Issue #1128: execute stop, steer and approval commands other replicas
    # route to the runs this one owns. A no-op without shared Redis.
    from atlas.application.chat.runs.run_control import start_run_control

    # One connectionless service answers every routed steer's classification
    # check, built on first use rather than per command.
    steering_checker = {}

    async def _steering_refusal(session_id, compliance_level):
        if "service" not in steering_checker:
            steering_checker["service"] = app_factory.create_chat_service()
        return await steering_checker["service"].steering_classification_refusal(
            session_id, compliance_level
        )

    start_run_control(_steering_refusal)
    on_replica_started(config.app_settings)

    yield

    logger.info("Shutting down Chat UI Backend")
    run_reaper_task.cancel()
    # Runs still live would die with this process anyway: refuse new ones,
    # record them interrupted (issue #1129), stop them, and only then free
    # their conversations and slots, so no other replica admits a run while
    # one of ours is still executing. The heartbeat keeps renewing until
    # then. Bounded, and never allowed to skip the cleanup below.
    try:
        await asyncio.wait_for(interrupt_runs_for_shutdown(), timeout=15)
    except (Exception, asyncio.CancelledError):
        logger.warning("Shutdown: reporting interrupted runs failed", exc_info=True)
    await stop_lease_heartbeat()
    # Releases scheduled by runs that just ended must reach Redis before the
    # pool closes, or their slots stay held until the lease expires.
    try:
        await asyncio.wait_for(drain_pending_releases(), timeout=5)
    except Exception:  # pragma: no cover - shutdown must not raise
        logger.warning("Some run claim releases did not complete before shutdown")
    # Stop auto-reconnect task
    await mcp_manager.stop_auto_reconnect()
    # Cleanup MCP clients
    await mcp_manager.cleanup()
    await app_factory.stop_shared_infrastructure()


# Create FastAPI app with minimal setup
app = FastAPI(
    title="Chat UI Backend",
    description="Basic chat backend with modular architecture",
    version=VERSION,
    lifespan=lifespan,
)

# Get config for middleware
config = app_factory.get_config_manager()

"""Security: enforce rate limiting and auth middleware.
RateLimit first to cheaply throttle abusive traffic before heavier logic.
"""
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RateLimitMiddleware)
# Security: refuse to enable Globus auth with a missing/placeholder session secret
_GLOBUS_PLACEHOLDER_SECRET = "atlas-globus-session-change-me"
if config.app_settings.feature_globus_auth_enabled:
    _globus_secret = config.app_settings.globus_session_secret
    if not _globus_secret or _globus_secret == _GLOBUS_PLACEHOLDER_SECRET:
        logger.error(
            "SECURITY: Globus auth DISABLED — GLOBUS_SESSION_SECRET is not set "
            "(or is the old placeholder). Set a strong random value in .env."
        )
        config.app_settings.feature_globus_auth_enabled = False

# Security: OIDC login needs a signed session cookie to carry the opaque
# session id and the in-flight PKCE state. Refuse to enable it without one.
_oidc_auth_requested = config.app_settings.feature_oidc_auth_enabled
if config.app_settings.feature_oidc_auth_enabled:
    if not config.app_settings.oidc_session_secret:
        logger.error(
            "SECURITY: OIDC auth DISABLED — OIDC_SESSION_SECRET is not set. "
            "Set a strong random value in .env."
        )
        config.app_settings.feature_oidc_auth_enabled = False
    elif not config.app_settings.oidc_issuer or not config.app_settings.oidc_client_id:
        logger.error(
            "OIDC auth DISABLED — OIDC_ISSUER and OIDC_CLIENT_ID are both required."
        )
        config.app_settings.feature_oidc_auth_enabled = False
# OIDC-only mode (header auth off) cannot run once OIDC itself is unavailable:
# refuse to start rather than serve an app nobody can sign in to.
validate_auth_modes(config.app_settings, oidc_requested=_oidc_auth_requested)
# Domain whitelist check (if enabled) - add before Auth so it runs after
if config.app_settings.feature_domain_whitelist_enabled:
    app.add_middleware(
        DomainWhitelistMiddleware,
        auth_redirect_url=config.app_settings.auth_redirect_url
    )
app.add_middleware(
    AuthMiddleware,
    debug_mode=config.app_settings.debug_mode,
    auth_header_name=config.app_settings.auth_user_header,
    auth_header_type=config.app_settings.auth_user_header_type,
    auth_aws_expected_alb_arn=config.app_settings.auth_aws_expected_alb_arn,
    auth_aws_region=config.app_settings.auth_aws_region,
    proxy_secret_enabled=config.app_settings.feature_proxy_secret_enabled,
    proxy_secret_header=config.app_settings.proxy_secret_header,
    proxy_secret=config.app_settings.proxy_secret,
    auth_redirect_url=config.app_settings.auth_redirect_url,
    oidc_enabled=config.app_settings.feature_oidc_auth_enabled,
    header_auth_enabled=config.app_settings.feature_header_auth_enabled,
)

# Session middleware backing the Globus OAuth state, the OIDC login session,
# and the in-flight state of the MCP OAuth authorization flow.
#
# Registered *after* AuthMiddleware on purpose: Starlette runs the most
# recently added middleware outermost, so this ordering is what makes
# ``request.session`` populated by the time AuthMiddleware looks for an OIDC
# login session. Registering it earlier (as the Globus-only version did) left
# the session unavailable to authentication and readable only inside routes
# that skip auth entirely.
_session_secret = None
if config.app_settings.feature_oidc_auth_enabled:
    _session_secret = config.app_settings.oidc_session_secret
elif config.app_settings.feature_globus_auth_enabled:
    _session_secret = config.app_settings.globus_session_secret
# The MCP OAuth connect flow needs a browser session to hold its PKCE verifier
# and single-use state, and it is independent of how users log in to Atlas. A
# deployment using header auth with an OAuth-protected MCP server would
# otherwise have no session at all, so a dedicated secret can supply one.
if not _session_secret:
    _session_secret = config.app_settings.mcp_oauth_session_secret
if _session_secret:
    # The session cookie is the login credential in OIDC mode, so it must carry
    # Secure on any https deployment: a hostname with an http listener (an
    # http-to-https redirect, typically) would otherwise leak it in plaintext
    # before the redirect fires. Derived from the configured redirect URI so the
    # common cases need no extra setting, with OIDC_COOKIE_SECURE to override --
    # a hard "on" would break local http development.
    _cookie_secure = config.app_settings.oidc_cookie_secure
    if _cookie_secure is None:
        # Every https URL that identifies this deployment counts, not just the
        # OIDC one. The MCP OAuth flow puts CSRF state in this cookie on
        # header-auth deployments, where oidc_redirect_uri is unset -- deriving
        # the flag from that alone would ship the cookie without Secure over
        # https for exactly the deployment this feature enables.
        _secure_candidates = (
            config.app_settings.oidc_redirect_uri,
            config.app_settings.mcp_oauth_redirect_base_url,
            config.app_settings.backend_public_url,
        )
        _cookie_secure = any(
            (candidate or "").startswith("https://") for candidate in _secure_candidates
        )
    app.add_middleware(
        SessionMiddleware,
        secret_key=_session_secret,
        https_only=_cookie_secure,
        same_site="lax",
        max_age=config.app_settings.oidc_session_max_age_seconds,
    )

# Include essential routes (add files API)
app.include_router(config_router)
app.include_router(help_router)
app.include_router(admin_router)
app.include_router(telemetry_router)
app.include_router(coordination_router)
app.include_router(files_router)
app.include_router(mcp_files_router)
app.include_router(health_router)
app.include_router(session_check_router)
app.include_router(feedback_router)
app.include_router(capture_router)
app.include_router(llm_auth_router)
app.include_router(litellm_gateway_router)
app.include_router(llm_default_model_router)
app.include_router(mcp_auth_router)
app.include_router(conversation_router)
app.include_router(agent_run_router)
app.include_router(user_prompt_router)
app.include_router(prompt_library_router)
app.include_router(persona_router)
app.include_router(workspace_router)
app.include_router(suggestion_router)
app.include_router(audio_router)
# Globus OAuth routes (browser-facing login/callback + JSON API)
app.include_router(globus_browser_router)
app.include_router(globus_api_router)
# OIDC login routes (browser-facing login/callback/logout + JSON status API)
app.include_router(oidc_browser_router)
app.include_router(oidc_api_router)

# Serve frontend build (Vite)
# PyPI package bundles frontend into atlas/static/; local dev uses frontend/dist/
_package_static = Path(__file__).resolve().parent / "static"
_dev_static = Path(__file__).resolve().parents[1] / "frontend" / "dist"
static_dir = _package_static if _package_static.exists() else _dev_static


def _spa_index_response() -> HTMLResponse:
    """index.html with the live retro-themes flag for the first-paint bootstrap."""
    settings = app_factory.get_config_manager().app_settings
    # This HTML embeds live administrator theme policy and must never be
    # replayed from a browser or intermediary cache after a revocation. The
    # policy governs presentation only; it is not an authorization boundary
    # (the retro stylesheets under /assets stay publicly served).
    return HTMLResponse(
        render_spa_index(
            static_dir / "index.html",
            settings.feature_retro_themes_enabled,
            settings.allowed_theme_ids,
        ),
        headers={"Cache-Control": "no-store"},
    )


if static_dir.exists():
    # Serve the SPA entry
    @app.get("/")
    async def read_root():
        return _spa_index_response()

    # Serve hashed asset files under /assets (CSS/JS/images from Vite build)
    assets_dir = static_dir / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    # Serve webfonts from Vite build (placed via frontend/public/fonts)
    fonts_dir = static_dir / "fonts"
    if fonts_dir.exists():
        app.mount("/fonts", StaticFiles(directory=fonts_dir), name="fonts")
    else:
        # Fallback to unbuilt public fonts if dist/fonts is missing
        public_fonts = Path(__file__).resolve().parents[1] / "frontend" / "public" / "fonts"
        if public_fonts.exists():
            app.mount("/fonts", StaticFiles(directory=public_fonts), name="fonts")

    # Common top-level static files in the Vite build
    @app.get("/favicon.ico")
    async def favicon():
        path = static_dir / "favicon.ico"
        return FileResponse(str(path))

    @app.get("/vite.svg")
    async def vite_svg():
        path = static_dir / "vite.svg"
        return FileResponse(str(path))

    @app.get("/logo.png")
    async def logo_png():
        path = static_dir / "logo.png"
        return FileResponse(str(path))

    @app.get("/sandia-powered-by-atlas.png")
    async def logo2_png():
        path = static_dir / "sandia-powered-by-atlas.png"
        return FileResponse(str(path))

    # Blocking first-paint theme script referenced by index.html (PR #1175).
    # Without this route it 404'd behind the backend and the saved theme was
    # only applied once React mounted.
    @app.get("/theme-bootstrap.js")
    async def theme_bootstrap_js():
        path = static_dir / "theme-bootstrap.js"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Not Found")
        return FileResponse(str(path), media_type="text/javascript")


# Serve images referenced from help.md
# Search order: project_root/config/help-images/ (user override)
# then atlas/config/help-images/ (shipped defaults)
_atlas_root = Path(__file__).resolve().parent
_project_root = _atlas_root.parent
_help_image_roots = [
    (_project_root / "config" / "help-images").resolve(),
    (_atlas_root / "config" / "help-images").resolve(),
]


@app.get("/help-images/{path:path}")
async def help_image(path: str):
    """Serve images referenced from help.md.

    Resolves ``path`` against the configured help-image roots and rejects
    traversal attempts. Use ``![alt](/help-images/filename.png)`` in help.md
    and drop files into ``config/help-images/`` (user override) or
    ``atlas/config/help-images/`` (shipped default).
    """
    for root in _help_image_roots:
        if not root.exists():
            continue
        candidate = (root / path).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            # Path traversal attempt — skip this root
            continue
        if candidate.is_file():
            return FileResponse(str(candidate))
    raise HTTPException(status_code=404, detail="Help image not found")


def _websocket_origin_allowed(websocket: WebSocket, app_settings) -> bool:
    """Decide whether a chat WebSocket upgrade may proceed, by Origin.

    An absent Origin is allowed. Browsers always send the header on an
    upgrade, so its absence means a non-browser client -- a CLI, a test
    harness, an MCP server -- and those carry no ambient cookies for an
    attacker page to borrow. Cross-site WebSocket hijacking is a browser
    attack; rejecting header-less clients would break legitimate integrations
    without closing anything.

    When the header is present it must name loopback (only for a loopback
    target), this deployment's own host, or an entry in
    WEBSOCKET_ALLOWED_ORIGINS.

    Both settings are read as direct attributes rather than through getattr
    with a default: if either is ever renamed, this should fail loudly instead
    of silently disabling the check or emptying the allowlist.
    """
    if not app_settings.feature_websocket_origin_check_enabled:
        return True

    origin = websocket.headers.get("origin")
    if not origin:
        return True

    return origin_is_allowed(
        origin,
        parse_allowed_hosts(app_settings.websocket_allowed_origins),
        request_host=websocket.headers.get("host"),
    )


_AUTH_STORE_UNAVAILABLE_REASON = "Authentication service temporarily unavailable"


async def _resolve_oidc_websocket_user(websocket, app_settings) -> Optional[str]:
    """Refresh and resolve the OIDC login behind a handshake or incoming frame.

    Starlette's SessionMiddleware populates ``scope["session"]`` for websocket
    scopes as well as HTTP ones, so the browser's existing login cookie
    authenticates the socket without a second mechanism. Returns None whenever
    OIDC login is disabled, the session middleware is absent, or the cookie
    does not resolve to a live session -- the caller then falls through to the
    header-based path unchanged. Raises ``OIDCSessionStoreUnavailable`` when
    the session store cannot answer, so the caller can fail closed.
    """
    if not getattr(app_settings, "feature_oidc_auth_enabled", False):
        return None
    from atlas.core.oidc.session import SESSION_COOKIE_KEY
    from atlas.core.oidc.session_refresh import get_refreshed_session

    try:
        session_id = websocket.session.get(SESSION_COOKIE_KEY)
    except (AssertionError, KeyError):
        return None
    oidc_session = await get_refreshed_session(session_id, app_settings)
    return oidc_session.user_id if oidc_session else None


async def _enforce_oidc_frame_session(
    websocket, app_settings, established_user: Optional[str]
) -> None:
    """Re-check the OIDC login behind an established socket on every frame.

    Returns normally while the socket stays authenticated. When the login
    session was ended (logout, IdP refusal), tells the client why the socket
    is going away -- the frame that triggered the check must not be silently
    lost -- and raises ``WebSocketDisconnect`` so the normal disconnect
    teardown runs: an in-flight agent or tool turn is stopped and the
    chat-service and MCP resources are released exactly as on any other
    disconnect.
    """
    if not established_user:
        return
    from atlas.core.oidc.session_repository import OIDCSessionStoreUnavailable

    try:
        if await _resolve_oidc_websocket_user(websocket, app_settings) == established_user:
            return
    except OIDCSessionStoreUnavailable:
        # Fail closed, but not as "session ended": 1013 (try again later)
        # makes the client reconnect with backoff instead of sending the user
        # to sign in, so a store outage cannot start a login loop.
        logger.warning("[AUTH] OIDC session store unavailable behind an open WebSocket; closing with 1013")
        await websocket.close(code=1013, reason=_AUTH_STORE_UNAVAILABLE_REASON)
        raise WebSocketDisconnect(code=1013, reason=_AUTH_STORE_UNAVAILABLE_REASON)
    logger.warning("[AUTH] OIDC session behind an open WebSocket ended; closing with 4401")
    try:
        await websocket.send_json({
            "type": "session_ended",
            "reason": "OIDC session ended. Please sign in again.",
        })
    except Exception:  # pragma: no cover - client already gone
        logger.debug("Could not deliver session_ended frame", exc_info=True)
    # 4401 (application range) says "your login session ended"; the plain
    # 1008s elsewhere mean proxy-secret or origin problems.
    await websocket.close(code=4401, reason="OIDC session ended. Please sign in again.")
    # Raising (rather than returning) hands the connection to the endpoint's
    # disconnect teardown: an in-flight agent or tool turn is stopped and the
    # chat-service and MCP resources are released exactly as on any other
    # disconnect.
    raise WebSocketDisconnect(code=4401, reason="OIDC session ended. Please sign in again.")


# WebSocket endpoint for chat
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """
    Main chat WebSocket endpoint using new architecture.

    SECURITY NOTE - Production Architecture:
    ==========================================
    This endpoint appears to lack authentication when viewed in isolation,
    but in production it sits behind a reverse proxy with a separate
    authentication service. The authentication flow is:

    1. Client connects to WebSocket endpoint
    2. Reverse proxy intercepts WebSocket handshake (HTTP Upgrade request)
    3. Reverse proxy delegates to authentication service
    4. Auth service validates JWT/session from cookies or headers
    5. If valid: Auth service returns authenticated user header
    6. Reverse proxy forwards connection to this app with authenticated user header
    7. This app trusts the header (already validated by auth service)

    The header name is configurable via AUTH_USER_HEADER environment variable
    (default: X-User-Email). This allows flexibility for different reverse proxy setups.

    SECURITY REQUIREMENTS:
    - This app MUST ONLY be accessible via reverse proxy
    - Direct public access to this app bypasses authentication
    - Use network isolation to prevent direct access
    - The /login endpoint lives in the separate auth service
    - Reverse proxy MUST strip client-provided X-User-Email headers before adding its own
      (otherwise attackers can inject headers: X-User-Email: admin@company.com)

    DEVELOPMENT vs PRODUCTION:
    - Production: Extracts user from configured auth header (set by reverse proxy)
    - Development: Falls back to 'user' query parameter (INSECURE, local only)

    See docs/security_architecture.md for complete architecture details.
    """
    # Extract user email using the same authentication flow as HTTP requests
    # Priority: 1) configured auth header (production), 2) query param (dev), 3) test user (dev fallback)
    config_manager = app_factory.get_config_manager()

    is_debug_mode = config_manager.app_settings.debug_mode

    # Origin check: a WS upgrade is not preflighted, so the same-origin policy
    # does not apply. Without this, any page the user visits can open a socket
    # here; the proxy authenticates it from their cookies and hands the
    # attacker a live session. Runs before every other check so a rejected
    # origin never reaches authentication.
    if not _websocket_origin_allowed(websocket, config_manager.app_settings):
        logger.warning(
            "WS rejected disallowed origin=%s client=%s",
            sanitize_for_logging(websocket.headers.get("origin") or ""),
            sanitize_for_logging(websocket.client),
        )
        raise WebSocketException(code=1008, reason="Origin not allowed")

    # An established OIDC login session authenticates the socket on its own,
    # exactly as it does for HTTP in AuthMiddleware. Checked before the proxy
    # secret because an OIDC deployment may have no reverse proxy at all.
    from atlas.core.oidc.session_repository import OIDCSessionStoreUnavailable

    try:
        oidc_ws_user = await _resolve_oidc_websocket_user(websocket, config_manager.app_settings)
    except OIDCSessionStoreUnavailable:
        # Fail closed without falling through to any other credential. The
        # socket is accepted only to deliver 1013 ("try again later"): a
        # refusal before accept reaches the browser as a bare handshake
        # failure, indistinguishable from an authentication problem. No frame
        # is read and no session is created.
        logger.warning("[AUTH] WebSocket refused: OIDC session store unavailable")
        await websocket.accept()
        await websocket.close(code=1013, reason=_AUTH_STORE_UNAVAILABLE_REASON)
        return

    # OIDC-only mode: the OIDC session above is the only credential, so a
    # socket without one is rejected here, before the proxy secret, the
    # identity header, the debug query parameter or the debug test user are
    # ever looked at. Everything below only runs with header auth enabled or
    # with a live OIDC session already established, so no fallback added
    # there can reopen header auth on WebSocket alone.
    if not config_manager.app_settings.feature_header_auth_enabled and oidc_ws_user is None:
        logger.warning(
            "[AUTH] WebSocket authentication failed - no OIDC login session (header auth disabled). Client: %s",
            sanitize_for_logging(websocket.client)
        )
        raise WebSocketException(code=1008, reason="Authentication required. Please sign in.")

    # WebSocket connections must present the shared proxy secret (same as AuthMiddleware)
    if (
        oidc_ws_user is None
        and config_manager.app_settings.feature_proxy_secret_enabled
        and not is_debug_mode
    ):
        if not config_manager.app_settings.proxy_secret:
            # Fail closed: proxy secret is required but not configured
            logger.error("[AUTH] Proxy secret validation enabled but PROXY_SECRET is not set — rejecting WebSocket")
            raise WebSocketException(code=1008, reason="Server misconfigured: proxy secret not set")

        proxy_secret_header = config_manager.app_settings.proxy_secret_header
        proxy_secret_value = websocket.headers.get(proxy_secret_header)
        if proxy_secret_value != config_manager.app_settings.proxy_secret:
            logger.warning(
                "[AUTH] WS proxy secret mismatch on %s",
                sanitize_for_logging(websocket.client)
            )
            raise WebSocketException(code=1008, reason="Invalid proxy secret")

    # Authenticate user BEFORE accepting the connection
    user_email = oidc_ws_user

    # Check configured auth header first, through the same resolver
    # AuthMiddleware uses. Calling get_user_from_header directly here would
    # skip JWT verification whenever AUTH_USER_HEADER_TYPE is aws-alb-jwt,
    # letting any non-empty header value authenticate the socket.
    app_settings = config_manager.app_settings
    auth_header_name = app_settings.auth_user_header
    x_email_header = websocket.headers.get(auth_header_name)
    if not user_email and x_email_header:
        # Async form: JWT verification can fetch the ALB public key with a
        # blocking 5s httpx call, which would stall the whole event loop.
        user_email = await resolve_user_from_auth_header_async(
            x_email_header,
            header_type=app_settings.auth_user_header_type,
            expected_alb_arn=app_settings.auth_aws_expected_alb_arn,
            aws_region=app_settings.auth_aws_region,
        )

    # Fallback to query parameter (development/testing ONLY)
    if not user_email and is_debug_mode:
        user_email = websocket.query_params.get('user')
        if user_email:
            logger.info(
                "WebSocket authenticated via query parameter (debug mode): %s",
                sanitize_for_logging(user_email)
            )

    # Final fallback to test user (development mode ONLY)
    if not user_email and is_debug_mode:
        user_email = config_manager.app_settings.test_user or 'test@test.com'
        logger.info(
            "WebSocket using fallback test user (debug mode): %s",
            sanitize_for_logging(user_email)
        )

    # PRODUCTION: Reject unauthenticated connections
    if not user_email:
        logger.warning(
            "[AUTH] WebSocket authentication failed - no user found in %s header. Client: %s",
            sanitize_for_logging(auth_header_name),
            sanitize_for_logging(websocket.client)
        )
        raise WebSocketException(
            code=1008,
            reason="Authentication required. Please ensure you are accessing this application through the configured reverse proxy."
        )

    # Capture the Wormhole subtoken (if present) from the handshake headers so
    # it can be forwarded to Wormhole-enabled MCP servers for this user/session.
    # No-ops when the Wormhole feature is disabled.
    try:
        from atlas.modules.mcp_tools.wormhole_token_store import capture_subtoken_from_headers
        capture_subtoken_from_headers(websocket.headers, user_email)
    except Exception:  # pragma: no cover - never block a connection on this
        logger.debug("Failed to capture Wormhole subtoken from WebSocket headers", exc_info=True)

    # Now accept the connection (user is authenticated)
    await websocket.accept()
    logger.info(
        "WebSocket authenticated via %s header: %s",
        sanitize_for_logging(auth_header_name),
        sanitize_for_logging(user_email)
    )

    # Create connection adapter with authenticated user and chat service
    connection_adapter = WebSocketConnectionAdapter(websocket, user_email)
    chat_service = app_factory.create_chat_service(connection_adapter)
    chat_service.connection_id = str(uuid4())

    # A reconnecting client names the session it had (issue #1091); when that
    # session can be taken over, this connection continues it -- on any
    # replica, with a shared session store. Otherwise it starts a new one.
    # A client opts in by sending the parameter (empty on its first connect)
    # and is then told its session id; clients that never send it see the
    # protocol exactly as before.
    requested_session = websocket.query_params.get(RESUME_SESSION_PARAM)
    resumed_session = await _resume_connection_session(
        chat_service, requested_session, user_email
    )
    session_id = resumed_session.id if resumed_session is not None else uuid4()
    if requested_session is not None:
        await websocket_update_callback(
            websocket,
            {
                "type": "connection_session",
                "session_id": str(session_id),
                "resumed": resumed_session is not None,
            },
        )
    # Every chat turn is a registry run. What belongs to this socket instead of
    # a run (a manual compaction, a cancelled turn still unwinding) is here.
    # Issue #824: a second chat message arriving while an agent loop runs is
    # steered into the run's channel rather than starting a concurrent turn
    # that would race on the same session history.
    work = _ConnectionWork()
    # Issue #877: when this connection last answered a context_usage_request.
    # The meter asks on conversation open and model change. Requests inside
    # the window are coalesced: only the newest is answered, once the window
    # ends, so a quick switch still gets the estimate for where it landed.
    last_usage_request = {"at": 0.0, "pending": None, "timer": None}

    # Parallel conversation runs (issue #884). The registry is process-wide and
    # outlives this socket; ``connection_run_ids`` is just this connection's
    # view of the runs it started, used on disconnect. Runs the user started
    # from *another* tab are still visible to this one through the status
    # listener below, which is what lets any open tab render the
    # "still running" indicator in conversation history.
    run_registry = get_run_registry()
    connection_run_ids: set = set()
    # Strong references to in-flight status sends: asyncio only holds weak
    # references to tasks, so without this a status frame can be garbage
    # collected before it is delivered.
    status_send_tasks: set = set()

    def _publish_run_status(record) -> None:
        """Push one run's state to this socket.

        Called synchronously from the registry on every transition, including
        transitions caused by other connections, so this must never block or
        raise -- the registry is mid-bookkeeping for every other listener.
        """
        if websocket.client_state != WebSocketState.CONNECTED:
            return
        try:
            task = asyncio.create_task(
                websocket_update_callback(
                    websocket, {"type": "run_status", "run": record.to_public_dict()}
                )
            )
        except RuntimeError:  # pragma: no cover - no running loop
            return
        status_send_tasks.add(task)
        task.add_done_callback(status_send_tasks.discard)

    unsubscribe_run_status = run_registry.add_listener(user_email, _publish_run_status)

    async def _stop_frame(data: dict) -> None:
        """Stop what a stop frame addresses; a pending compaction ends with it."""
        work.cancel_stragglers()
        if work.compacting():
            work.compaction.cancel()
        await stop_addressed_run(websocket, run_registry, user_email, data, session_id)

    logger.info(f"WebSocket connection established for session {sanitize_for_logging(str(session_id))}")

    try:
        while True:
            data = await websocket.receive_json()
            await _enforce_oidc_frame_session(websocket, app_settings, oidc_ws_user)
            message_type = data.get("type")

            # Liveness probe (issue #1266). A tab that slept can hold a socket
            # the browser still reports OPEN while the TCP connection behind it
            # is gone; the client sends this after waking and replaces the
            # socket when no answer comes. It runs after the per-frame OIDC
            # check above, so an expired login is reported here too. It
            # touches no session state.
            if message_type == "connection_ping":
                await websocket.send_json({"type": "connection_pong"})
                continue

            # Debug: Log ALL incoming messages
            logger.debug(
                "WS RECEIVED message_type=[%s], data keys=%s",
                sanitize_for_logging(message_type),
                [f"[{sanitize_for_logging(key)}]" for key in data.keys()]
            )

            if message_type == "chat":
                # Issue #877: a manual compaction rewrites what this
                # conversation's next request carries and saves the session;
                # a turn started under it would race on the same history.
                if work.compacting():
                    await websocket.send_json({
                        "type": "error",
                        "message": "The conversation is being compacted. Send your message once it has finished.",
                        "error_type": "compaction_in_progress",
                        "conversation_id": data.get("conversation_id"),
                    })
                    continue
                # Issue #824: a chat frame for a conversation whose agent loop is
                # running is steered into that loop, never started as a second
                # concurrent turn. The channel's ``active`` flag is set by the
                # agent runner, so this only routes when a loop is genuinely
                # consuming -- a turn that requested agent mode but fell back
                # to a non-agent turn never activates the channel.
                # Issue #884: a tracked run owns its conversation. A second
                # message for that conversation is steered into the running
                # loop, exactly as #824 defines -- never started as a second
                # concurrent turn, because two turns writing the same history
                # would interleave their writes.
                # Normalize the client's conversation id once, before any
                # check reads it: the ownership guard below and the admission
                # further down must see the same value, or padding the id
                # would slip a frame past the guard and into a run keyed by
                # the stripped id.
                frame_conversation_id = _normalize_conversation_id(data.get("conversation_id"))
                data["conversation_id"] = frame_conversation_id
                # A conversation id that another user's run is executing
                # under is not this user's to name. The stored-record check
                # happens later in the service, but a tracked run's
                # conversation is not stored until its turn ends: a turn that
                # claimed the id in that window would be saved first, and the
                # running owner's save would then be rejected as belonging to
                # someone else. Refuse it here, before a run is admitted.
                if frame_conversation_id and run_registry.active_for_conversation_any_owner(
                    frame_conversation_id
                ) not in (None, normalize_user_email(user_email)):
                    logger.warning(
                        "WS refused a turn naming conversation=%s while another "
                        "user's run is executing under it",
                        sanitize_for_logging(frame_conversation_id),
                    )
                    await websocket.send_json({
                        "type": "error",
                        "message": "Conversation not found",
                        "error_type": "authorization",
                        "conversation_id": frame_conversation_id,
                    })
                    continue
                # A steer retry names the run its first attempt targeted
                # (issue #1184): it is applied there or answered as finished,
                # never steered into a successor run of the conversation.
                bound_run = None
                if data.get("steer_only") is True and data.get("run_id"):
                    answered, bound_run = await steer_retry_for_named_run(
                        websocket, run_registry, user_email, data
                    )
                    if answered:
                        continue
                tracked_run = bound_run or run_registry.active_for_conversation(
                    frame_conversation_id, user_email
                )
                if tracked_run is None and frame_conversation_id is None:
                    # A frame that names no conversation continues the plain
                    # turn this connection is already running.
                    bound_runs = run_registry.active_bound_to(session_id)
                    tracked_run = bound_runs[0] if bound_runs else None
                if tracked_run is not None:
                    # A chat or steer frame must not rewrite the switch on a
                    # run that is already going. A second tab, or a steer the
                    # server then refuses, can carry a stale true and turn
                    # auto-approve back on. Admission records the bit, and
                    # the auto_approve_tools message is what changes it later.
                    steering = tracked_run.steering
                    if steering is not None and steering.active:
                        if turn_is_off_record(data) and not tracked_run.off_record:
                            # Not-saved text must not be queued into a run that
                            # is recorded; the routed path refuses the same frame.
                            await websocket.send_json({
                                "type": "error",
                                "message": "This run is recorded, so a message that is not saved cannot steer it.",
                                "error_type": "off_record",
                                "steering": True,
                                "request_id": data.get("request_id"),
                                "run_id": tracked_run.run_id,
                                "conversation_id": tracked_run.conversation_id,
                            })
                            continue
                        steer_request_id = data.get("request_id")
                        outcome = run_registry.prior_steer(tracked_run.run_id, steer_request_id)
                        refusal = None
                        if outcome is None:
                            refusal = await chat_service.steering_classification_refusal(
                                tracked_run.session_id, data.get("compliance_level_filter")
                            )
                        if refusal:
                            await websocket.send_json({
                                "type": "error",
                                "message": refusal,
                                "error_type": CONVERSATION_CLASSIFICATION_ERROR,
                                # Marks a refused steer: the run keeps going,
                                # so the client must not end the turn.
                                "steering": True,
                                "request_id": steer_request_id,
                                "run_id": tracked_run.run_id,
                                "conversation_id": tracked_run.conversation_id,
                            })
                            continue
                        # The registry is the one way a steer is queued, local
                        # or routed; a request id it has seen is not queued twice.
                        outcome = outcome or run_registry.steer(
                            tracked_run.run_id, data.get("content", ""), steer_request_id
                        )
                        if outcome == STEER_QUEUE_FULL:
                            await websocket.send_json({
                                "type": "error",
                                "message": (
                                    "The agent steering queue is full. Please wait "
                                    "for the agent to make progress before sending "
                                    "another steering message."
                                ),
                                "error_type": "steering_queue_full",
                                "steering": True,
                                "request_id": steer_request_id,
                                "run_id": tracked_run.run_id,
                                "conversation_id": tracked_run.conversation_id,
                            })
                            continue
                        if outcome == STEER_QUEUED:
                            await websocket.send_json({
                                "type": "agent_update",
                                "update_type": "steering_queued",
                                "run_id": tracked_run.run_id,
                                "conversation_id": tracked_run.conversation_id,
                            })
                            continue
                        # Not draining any more (the loop stopped while the
                        # classification check ran): the busy refusal below.
                    # The run exists but its loop is not draining yet (it is
                    # starting up, or paused waiting for a tool approval).
                    # Refusing is the honest answer: queueing into a channel
                    # nobody is guaranteed to drain would silently lose the
                    # message, and starting a parallel turn would corrupt the
                    # transcript.
                    await websocket.send_json({
                        "type": "error",
                        "message": busy_message_for(tracked_run),
                        "error_type": "conversation_busy",
                        "steering": True,
                        "request_id": data.get("request_id"),
                        "run_id": tracked_run.run_id,
                        "conversation_id": tracked_run.conversation_id,
                    })
                    continue

                # Issue #1128: the conversation's run may be executing on
                # another replica. Steer it there; never start a second turn
                # beside it.
                if tracked_run is None and frame_conversation_id:
                    if await steer_addressed_run(websocket, run_registry, user_email, data):
                        continue

                # A client's repeat of a steer (same request id) must never
                # become a new turn: the first attempt may have been applied
                # and only its reply lost, and the run has since finished.
                if data.get("steer_only") is True:
                    await websocket.send_json(steer_finished_frame(
                        frame_conversation_id, data.get("request_id"), data.get("run_id")
                    ))
                    continue

                # Authoritative server-side gate for system-prompt overrides.
                # The frontend already withholds custom_system_prompt when the
                # feature is disabled, but a stale or hand-crafted client could
                # still send one inline -- the flag is the single source of
                # truth for whether a user-supplied prompt replaces the default.
                # A preconfigured persona (issue #880) is admin-authored content
                # on the server, not user-supplied text, so it is deliberately
                # outside the custom-prompt/chat-history flags: the client sends
                # only an id and the text is resolved after re-checking the
                # persona's access group for this user and the turn's compliance
                # filter, which also means a hand-crafted client cannot use
                # persona_id to smuggle in a prompt of its own.
                from atlas.application.chat.prompt_library_turn import (
                    CONFLICTING_PROMPTS_MESSAGE,
                    frame_has_conflicting_prompts,
                )
                from atlas.modules.prompts.persona_library import (
                    resolve_chat_system_prompt,
                )

                # A team library prompt (issue #1169) is never combined with
                # an inline prompt or persona. Rejected on the raw frame,
                # before either side is resolved, so nothing is looked up or
                # audited for a turn that never runs.
                if frame_has_conflicting_prompts(
                    data.get("library_prompt", UNSET),
                    data.get("custom_system_prompt"),
                    data.get("persona_id"),
                    UNSET,
                ):
                    logger.warning(
                        "Rejected a chat frame naming both a team prompt and another prompt"
                    )
                    await websocket.send_json({
                        "type": "error",
                        "message": CONFLICTING_PROMPTS_MESSAGE,
                        "error_type": "validation",
                    })
                    continue

                custom_system_prompt = await resolve_chat_system_prompt(
                    data.get("custom_system_prompt"),
                    data.get("persona_id"),
                    user_email,
                    config_manager.app_settings.custom_prompts_effective,
                    compliance_level_filter=data.get("compliance_level_filter"),
                )
                # "Test in chat" of an unpublished team-library draft (issue
                # #1169) runs the way the published version will: below the
                # platform system prompt, not in its place. The marker can only
                # lower the text's trust, so a client cannot gain anything by it.
                if (
                    data.get("custom_system_prompt_source") == "library_draft"
                    and isinstance(custom_system_prompt, str)
                    and custom_system_prompt.strip()
                    and not data.get("persona_id")
                ):
                    from atlas.domain.team_prompt import TeamPrompt

                    draft_title = data.get("library_draft_title")
                    custom_system_prompt = TeamPrompt(
                        text=custom_system_prompt,
                        title=draft_title[:200] if isinstance(draft_title, str) else None,
                        draft=True,
                    )

                try:
                    oversized_file = find_oversized_inline_file(data.get("files"))
                except HTTPException as e:
                    await websocket.send_json({
                        "type": "error",
                        "message": str(e.detail),
                        "error_type": "file_upload"
                    })
                    continue
                if oversized_file:
                    filename, _ = oversized_file
                    limit = get_file_upload_limit_config()
                    await websocket.send_json({
                        "type": "error",
                        "message": (
                            f"File '{filename}' is too large. "
                            f"Maximum size is {limit['max_file_size_mb']}MB."
                        ),
                        "error_type": "file_upload"
                    })
                    continue

                # Handle chat message in background so we can still receive approval responses
                # Issue #824: create a steering channel for agent-mode turns so a
                # chat the user sends while the loop is running is injected as a
                # steering message rather than starting a concurrent turn. The
                # conversation_id is recorded so a later steer that arrives for
                # a different conversation (after a restore/reset) starts a
                # fresh turn instead of injecting into the old one's context.
                # Normalize the wire flag against the deployment's kill switch BEFORE the
                # turn is classified and admitted (#849 review): a stale client
                # cache may still send agent_mode=true after an admin disabled
                # the feature, and that turn must not buy background-run
                # semantics (run quota, conversation lock) the orchestrator
                # would only downgrade to a plain tools turn. The flag stays
                # in `data` untouched, so the orchestrator still downgrades
                # with its in-chat note when the two disagree.
                is_agent_turn = bool(data.get("agent_mode", False)) and agent_mode_available(
                    getattr(config_manager, "app_settings", None)
                )
                steering_channel = SteeringChannel() if is_agent_turn else None

                # Every turn is a registry run (issues #884, #1128): one admission
                # path, one claim per conversation cluster-wide, one Stop. Two
                # kinds differ only in the session they run on. A turn that is
                # eligible (history on, saved to the server, agent mode with
                # tools) gets its own Session and survives this socket closing.
                # Any other turn runs on this connection's session, whose live
                # history carries the next turn, and ends with the socket.
                # A brand-new chat has no conversation id yet: the client only
                # learns one from `conversation_saved`, which arrives *after*
                # the turn. Mint one for an agent turn and tell the client (see
                # `run_started` below); a plain turn is keyed by the one its
                # session already holds, which is what the service saves under.
                turn_conversation_id = frame_conversation_id
                if turn_conversation_id is None and is_agent_turn:
                    turn_conversation_id = str(uuid4())
                if turn_conversation_id:
                    data["conversation_id"] = turn_conversation_id

                own_session = turn_is_eligible_for_background_run(
                    chat_history_enabled=config_manager.app_settings.feature_chat_history_enabled,
                    save_mode=data.get("save_mode", "server"),
                    incognito=data.get("incognito", False),
                    agent_mode=is_agent_turn,
                    selected_tools=data.get("selected_tools"),
                    conversation_id=turn_conversation_id,
                )
                if turn_conversation_id:
                    # Issue #958: ownership of a *stored* conversation is
                    # settled before a run is admitted. The service performs
                    # the same check once the turn starts, but by then the
                    # run already exists: `run_started` and `run_status` frames
                    # have gone out, and the refused turn leaves a `failed` run
                    # in the caller's snapshot for a conversation they never
                    # owned. Refusing here keeps the check ahead of admission;
                    # the error the caller sees is the one the service would
                    # have raised, just without the run around it.
                    refusal = _conversation_access_error(
                        chat_service, turn_conversation_id, user_email
                    )
                    if refusal is not None:
                        # Metric parity with the service-path refusal: the
                        # turn never reaches handle_chat's except blocks, so
                        # without this the cross-user probe (or the store
                        # failure) goes uncounted.
                        log_metric("error", user_email, error_type=refusal["error_type"])
                        await websocket.send_json(refusal)
                        continue
                run_conversation_id = turn_conversation_id or await _connection_conversation_id(
                    chat_service, session_id
                )
                if await _cancel_connection_turns(run_registry, session_id, user_email, work):
                    # A turn for another conversation supersedes the plain turn
                    # still running on this connection, whichever session the
                    # new one runs on: left alone it would keep generating, and
                    # executing auto-approved tools, for a chat nobody is
                    # watching, and hold a concurrency slot.
                    logger.info("Cancelled the previous turn on this connection before starting a new one")
                try:
                    # One admission path for every transport (#1128): applies
                    # MAX_CONCURRENT_RUNS_PER_USER and claims the conversation
                    # and a user slot cluster-wide.
                    run_record = await admit_run(
                        conversation_id=run_conversation_id,
                        user_email=user_email,
                        app_settings=config_manager.app_settings,
                        steering=steering_channel,
                        # Multimodal turns carry a list as `content`; the
                        # title wants the first text part, never a crash
                        # at admission.
                        title=_run_title_from_frame(data),
                        # Incognito and not-saved turns claim the conversation
                        # and share nothing else (no title, snapshot or result).
                        off_record=turn_is_off_record(data),
                        **({} if own_session else {"session_id": session_id, "connection_bound": True}),
                    )
                    # Record the switch before the task can call a tool.
                    # The run keeps this after the socket closes.
                    run_record.note_auto_approve(data)
                except ConcurrencyLimitError as e:
                    await websocket.send_json({
                        "type": "error",
                        "message": str(e),
                        "error_type": "run_limit_exceeded",
                        "conversation_id": data.get("conversation_id"),
                    })
                    continue
                except ConversationBusyError as e:
                    # Lost a race with another socket of the same user
                    # between the steer check above and here.
                    await websocket.send_json({
                        "type": "error",
                        "message": str(e),
                        "error_type": "conversation_busy",
                        "conversation_id": data.get("conversation_id"),
                    })
                    continue
                except RunCoordinationUnavailableError as e:
                    # Fail closed: a turn here would bypass the cluster-wide
                    # cap for as long as Redis is down.
                    await websocket.send_json({
                        "type": "error",
                        "message": str(e),
                        "error_type": "run_coordination_unavailable",
                        "conversation_id": data.get("conversation_id"),
                    })
                    continue
                except RunRegistryError as e:
                    # Any other admission refusal (a future subclass) refuses
                    # the turn too: running it would bypass the cluster-wide
                    # cap. The details stay in the server log; the client gets
                    # a fixed message that cannot leak internals.
                    logger.warning(
                        "Run could not be started: %s: %s",
                        type(e).__name__,
                        sanitize_for_logging(str(e)),
                    )
                    await websocket.send_json({
                        "type": "error",
                        "message": "The run could not be started. Try again in a moment.",
                        "error_type": "run_not_admitted",
                        "conversation_id": data.get("conversation_id"),
                    })
                    continue

                # The run's own session id keeps two conversations executing at
                # once from sharing one Session/history object; a plain turn's
                # is the connection's. Files are seeded below, inside the
                # admission guard.
                turn_session_id = run_record.session_id

                async def turn_update_callback(
                    message,
                    _run_id=run_record.run_id,
                    _conv=run_record.conversation_id,
                ):
                    # A run that asks for tool approval is paused, not working:
                    # reflect that in its status so the client can show
                    # "waiting for you" on a conversation the user is not
                    # currently looking at.
                    # Keep the frame itself when it asks for input. If the user
                    # is looking at another conversation (or is not here at
                    # all) the client discards it, and nothing else holds the
                    # request id and arguments needed to answer it. A settling
                    # tool clears a stale pause -- the case where nobody
                    # answers and the request times out.
                    tagged = tag_run_event(message, _run_id, _conv)
                    run_registry.note_event(_run_id, tagged)
                    await websocket_update_callback(websocket, tagged)

                # Bind the per-turn values as defaults: the loop reassigns them
                # on the next message, and a still-running task must keep the
                # session and callback it was started with.
                # Collects the error type of a domain failure that handle_chat
                # reports to the client and then swallows. Without it every one
                # of those turns would be recorded as a *completed* run, and a
                # user who reconnects could not tell a finished background run
                # from one that died on a rate limit.
                turn_failure = []

                # Every frame this coroutine emits -- the error branches and the
                # cancellation flush included -- goes through
                # `turn_update_callback`, never `websocket.send_json` directly.
                # The callback is what stamps `run_id`/`conversation_id` on a
                # tracked run's frames; a raw send carries no run identity, so a
                # background run's rate-limit or timeout error would be rendered
                # into whichever conversation the user happens to be looking at.
                async def handle_chat(
                    turn_failure=turn_failure,
                    turn_session_id=turn_session_id,
                    steering_channel=steering_channel,
                    turn_update_callback=turn_update_callback,
                    data=data,
                    custom_system_prompt=custom_system_prompt,
                ):
                    try:
                        await chat_service.handle_chat_message(
                            session_id=turn_session_id,
                            content=data.get("content", ""),
                            model=data.get("model", ""),
                            selected_tools=data.get("selected_tools"),
                            selected_prompts=data.get("selected_prompts"),
                            selected_data_sources=data.get("selected_data_sources"),
                            only_rag=data.get("only_rag", False),
                            # The client expanded the source list itself (RAG
                            # toggle on, none hand-picked): such sources were
                            # never deliberately chosen, so a stranded-sources
                            # warning would fire on every turn (#930 review).
                            data_sources_auto=data.get("data_sources_auto", False),
                            user_email=user_email,  # Use authenticated user from connection
                            agent_mode=data.get("agent_mode", False),
                            agent_max_steps=data.get("agent_max_steps", 10),
                            temperature=data.get("temperature", 0.7),
                            agent_loop_strategy=data.get("agent_loop_strategy"),
                            # User's active compliance level (trusted server-side
                            # once validated in the service layer, not by the model).
                            compliance_level=data.get("compliance_level_filter"),
                            custom_system_prompt=custom_system_prompt,
                            update_callback=turn_update_callback,
                            files=data.get("files"),
                            incognito=turn_is_off_record(data),
                            conversation_id=data.get("conversation_id"),
                            rewind_to_user_index=data.get("rewind_to_user_index"),
                            capture_correction=data.get("capture_correction"),
                            # Forward the omitted-vs-null distinction intact
                            # (issue #829): `.get(...)` alone would turn an
                            # omitted field into an explicit null and clear the
                            # conversation's workspace binding for any client
                            # that does not send it.
                            workspace_id=data.get("workspace_id", UNSET),
                            # Team prompt library reference (issue #1169):
                            # resolved and authorized server-side; omitted
                            # keeps a pinned conversation's version.
                            library_prompt=data.get("library_prompt", UNSET),
                            # The pin revision the client last saw; a pin
                            # change decided on an older one is refused.
                            library_prompt_revision=data.get("library_prompt_revision"),
                            steering=steering_channel,
                            # Per-conversation automatic compaction toggle
                            # (issue #877); a non-bool means the default.
                            auto_compact=data.get("auto_compact"),
                            # User-level auto-approve. Only a real boolean
                            # True opts in; the service stores it on the
                            # session for turns that are not tracked runs.
                            auto_approve_tools=data.get("auto_approve_tools") is True,
                            # The tools the user marked "Always allow"
                            # (issue #1310); validated by the service.
                            auto_approve_tool_names=allowlist_from_frame(data),
                        )
                    except RateLimitError as e:
                        logger.warning(f"Rate limit error in chat handler: {e}")
                        turn_failure.append("rate_limit")
                        log_metric("error", user_email, error_type="rate_limit")
                        await turn_update_callback({
                            "type": "error",
                            "message": str(e.message if hasattr(e, 'message') else e),
                            "error_type": "rate_limit"
                        })
                    except LLMBudgetExceededError as e:
                        # Distinct from a rate limit: retrying before the budget
                        # resets is pointless, and the frontend should not offer
                        # a "try again" path for it.
                        logger.warning(f"LLM budget exceeded in chat handler: {e}")
                        turn_failure.append("budget_exceeded")
                        log_metric("error", user_email, error_type="budget_exceeded")
                        await turn_update_callback({
                            "type": "error",
                            "message": str(e.message if hasattr(e, 'message') else e),
                            "error_type": "budget_exceeded"
                        })
                    except LLMTimeoutError as e:
                        logger.warning(f"Timeout error in chat handler: {e}")
                        turn_failure.append("timeout")
                        log_metric("error", user_email, error_type="timeout")
                        await turn_update_callback({
                            "type": "error",
                            "message": str(e.message if hasattr(e, 'message') else e),
                            "error_type": "timeout"
                        })
                    except LLMAuthenticationError as e:
                        logger.error(f"Authentication error in chat handler: {e}")
                        turn_failure.append("authentication")
                        log_metric("error", user_email, error_type="authentication")
                        await turn_update_callback({
                            "type": "error",
                            "message": str(e.message if hasattr(e, 'message') else e),
                            "error_type": "authentication"
                        })
                    except ContextWindowExceededError as e:
                        logger.warning(f"Context window exceeded in chat handler: {e}")
                        turn_failure.append("context_window_exceeded")
                        log_metric("error", user_email, error_type="context_window_exceeded")
                        await turn_update_callback({
                            "type": "error",
                            "message": str(e.message if hasattr(e, 'message') else e),
                            "error_type": "context_window_exceeded"
                        })
                    except LLMMalformedToolCallError as e:
                        logger.warning(f"Model returned an unusable tool call in chat handler: {e}")
                        turn_failure.append("malformed_tool_call")
                        log_metric("error", user_email, error_type="malformed_tool_call")
                        await turn_update_callback({
                            "type": "error",
                            "message": str(e.message if hasattr(e, 'message') else e),
                            "error_type": "malformed_tool_call"
                        })
                    except LLMBadRequestError as e:
                        logger.warning(f"Provider rejected the request in chat handler: {e}")
                        turn_failure.append("bad_request")
                        log_metric("error", user_email, error_type="bad_request")
                        await turn_update_callback({
                            "type": "error",
                            "message": str(e.message if hasattr(e, 'message') else e),
                            "error_type": "bad_request"
                        })
                    except ValidationError as e:
                        logger.warning(f"Validation error in chat handler: {e}")
                        turn_failure.append("validation")
                        log_metric(
                            "error", user_email,
                            error_type=(
                                "prompt_pin_conflict"
                                if isinstance(e, PromptPinConflictError)
                                else "validation"
                            ),
                        )
                        # A conversation-classification refusal (issue #1042)
                        # keeps its own type so the client can say why.
                        error_type = (
                            e.code
                            if getattr(e, "code", None) == CONVERSATION_CLASSIFICATION_ERROR
                            else "validation"
                        )
                        extra = {}
                        if isinstance(e, PromptPinConflictError):
                            # Issue #1169: the stored pin moved since the client
                            # saw it. Send the current one so it can catch up.
                            error_type = e.code
                            extra = public_pin_fields(e.pin_state)
                            # The conversation the conflict is about. The run
                            # envelope (turn_update_callback) adds run_id and
                            # never overwrites this, so a client that switched
                            # conversations meanwhile cannot apply another
                            # conversation's selection to the one it shows.
                            if e.conversation_id:
                                extra["conversation_id"] = e.conversation_id
                        await turn_update_callback({
                            "type": "error",
                            "message": str(e.message if hasattr(e, 'message') else e),
                            "error_type": error_type,
                            **extra,
                        })
                    except AuthorizationError as e:
                        logger.warning(f"Authorization error in chat handler: {e}")
                        turn_failure.append("authorization")
                        from atlas.domain.conversation_prompt_pin import PromptPinBlockedError

                        if isinstance(e, PromptPinBlockedError):
                            log_metric(
                                "error", user_email,
                                error_type="prompt_pin_blocked",
                                pin_problem=e.reason,
                            )
                        else:
                            log_metric("error", user_email, error_type="authorization")
                        recovery = {}

                        if isinstance(e, PromptPinBlockedError):
                            # Issue #1169: a stored pin blocks this conversation.
                            # The browser offers the owner's clear on the
                            # conversation named here (the envelope adds run_id
                            # and never overwrites it); the text still names the
                            # API route for clients without that action.
                            recovery = {
                                "recovery": PromptPinBlockedError.RECOVERY,
                                "pin_problem": e.reason,
                                "conversation_id": e.conversation_id,
                                **({"prompt_library_pin_revision": e.revision} if e.revision is not None else {}),
                            }
                        await turn_update_callback({
                            "type": "error",
                            "message": str(e.message if hasattr(e, 'message') else e),
                            "error_type": "authorization",
                            **recovery,
                        })
                    except asyncio.CancelledError:
                        logger.info("Chat task cancelled by user (stop_streaming)")
                        try:
                            await turn_update_callback({
                                "type": "token_stream",
                                "token": "",
                                "is_first": False,
                                "is_last": True,
                            })
                            await turn_update_callback({
                                "type": "response_complete",
                            })
                        except Exception:
                            pass  # WebSocket may already be closed
                        return
                    except DomainError as e:
                        logger.error(f"Domain error in chat handler: {e}", exc_info=True)
                        turn_failure.append("domain")
                        log_metric("error", user_email, error_type="domain")
                        await turn_update_callback({
                            "type": "error",
                            "message": str(e.message if hasattr(e, 'message') else e),
                            "error_type": "domain"
                        })
                    except Exception as e:
                        logger.error(f"Unexpected error in chat handler: {e}", exc_info=True)
                        turn_failure.append("unexpected")
                        log_metric("error", user_email, error_type="unexpected")
                        await turn_update_callback({
                            "type": "error",
                            "message": "An unexpected error occurred. Please try again or contact support if the issue persists.",
                            "error_type": "unexpected"
                        })

                # Issue #1014: `turn_failure` and `handle_chat` are bound here
                # for the same reason handle_chat binds its own state. Read
                # through the loop instead, a run that finishes after the next
                # chat frame arrives would take its outcome from *that* turn's
                # list -- a rate-limited run recorded as completed, or a clean
                # one as failed with another turn's error -- and a task that had
                # not started yet would execute the newer turn's handler.
                async def handle_chat_guarded(
                    run_id=run_record.run_id,
                    run_conversation_id=run_record.conversation_id,
                    run_session_id=run_record.session_id,
                    bound=run_record.connection_bound,
                    turn_failure=turn_failure,
                    handle_chat=handle_chat,
                ):
                    """Run handle_chat so a dead socket cannot orphan the task.

                    Every error branch in handle_chat reports back to the
                    client. Those reports go through `turn_update_callback`,
                    which already drops the frame when the socket has closed, so
                    the common "client went away mid-turn" case no longer raises
                    a *second* exception from inside an except block -- which
                    would escape the task entirely and surface only as an
                    "exception was never retrieved" warning at GC time. This
                    guard stays as the backstop for anything else that unwinds
                    out of a handler; the error metric is logged before each
                    send, so nothing is lost by absorbing it here.
                    """
                    outcome = RunStatus.COMPLETED
                    error_message = None
                    # Bind before the first await so every frame the agent loop
                    # publishes -- including the ones that go through the
                    # shared event publisher rather than this turn's callback
                    # -- carries this run's identity.
                    set_current_run(run_id, run_conversation_id)
                    try:
                        await handle_chat()
                    except asyncio.CancelledError:
                        outcome = RunStatus.CANCELLED
                        raise
                    except (WebSocketDisconnect, RuntimeError) as e:
                        logger.info("Chat handler ended; websocket already closed: %s", e)
                    except Exception as e:  # pragma: no cover - handle_chat absorbs its own
                        outcome = RunStatus.FAILED
                        error_message = str(e)
                        raise
                    finally:
                        # A tracked run reaches a terminal state here, and it
                        # has to be in a ``finally``: a run left non-terminal
                        # because its task died in an unexpected way would hold
                        # a slot against the user's concurrency cap forever,
                        # and its conversation's one-run-at-a-time lock with
                        # it. ``set_status`` keeps terminal states sticky, so a
                        # run the user already stopped is not reported as
                        # completed by its own unwinding task.
                        if outcome == RunStatus.COMPLETED and turn_failure:
                            # handle_chat reported this to the client and
                            # returned normally; the run still did not succeed.
                            outcome = RunStatus.FAILED
                            error_message = turn_failure[0]
                        run_registry.set_status(run_id, outcome, error=error_message)
                        # A plain turn's session and MCP sessions belong to the
                        # connection and carry the next turn; its teardown
                        # (reset, restore, disconnect) releases them.
                        if not bound:
                            # This `finally` often runs while the task is
                            # already unwinding from a cancellation. A *second*
                            # cancellation delivered during the await below
                            # would abandon the release half-done, leaking the
                            # run's Session and leaving the conversation's MCP
                            # sessions held. Shield it so the cleanup always
                            # runs to completion, and swallow the
                            # CancelledError the shield re-raises here -- the
                            # run's terminal status is already recorded, so
                            # there is nothing further this task owes anyone.
                            release = asyncio.shield(
                                asyncio.ensure_future(
                                    _release_finished_run(
                                        chat_service,
                                        run_registry,
                                        run_id,
                                        run_session_id,
                                        run_conversation_id,
                                        user_email,
                                        connection_session_id=session_id,
                                    )
                                )
                            )
                            try:
                                await release
                            except asyncio.CancelledError:
                                pass

                # From a granted admission until the task is attached the
                # run holds a cluster-wide claim (its conversation lock and
                # one of the user's slots) that nothing would ever release:
                # no task exists to finish the run, and the lease heartbeat
                # keeps renewing a live record. Any exit from this window,
                # including the socket being cancelled, marks the run
                # failed, which releases the claim (#1128).
                chat_task = None
                started = False
                try:
                    # Announce the run before its task can emit anything.
                    # The task's first frames are tagged with the run's
                    # conversation id, and a client that has not yet
                    # adopted that id (a new chat has none) would file them
                    # as background activity and drop them from the
                    # transcript it is showing.
                    # Sent before the seeding below, which awaits the session
                    # store: the registry has already scheduled this run's
                    # `queued` status frame, and a yield here (a Redis-backed
                    # store always yields) would let it reach the client ahead
                    # of `run_started` (#1216). The task still starts only
                    # after seeding, so its first frames see the files.
                    await websocket.send_json({
                        "type": "run_started",
                        "run_id": run_record.run_id,
                        "conversation_id": run_record.conversation_id,
                        "title": run_record.title,
                        # Lets the client tell a model-launched child
                        # (atlas_launch_subagent) from a run the user started --
                        # auto-approve is scoped to the latter -- and place
                        # it under its parent in the history tree
                        # (issue #1081) before either conversation is saved.
                        "parent_run_id": run_record.parent_run_id,
                        "parent_conversation_id": run_record.parent_conversation_id,
                        "connection_bound": run_record.connection_bound,
                    })
                    # Files attached via `attach_file` land on the
                    # *connection* session's context, which the run's fresh
                    # session cannot see -- the tool that needs them would
                    # report the file as missing. Create the run session
                    # here (the same path handle_chat_message would take
                    # lazily) and carry the file map across. Copied, not
                    # shared, so the run and the connection cannot mutate
                    # each other's state.
                    await _seed_run_session_files(
                        chat_service,
                        session_id,
                        turn_session_id,
                        user_email,
                        conversation_id=run_record.conversation_id,
                    )
                    chat_task = asyncio.create_task(handle_chat_guarded())
                    if run_record.connection_bound:
                        work.track(chat_task)
                    run_registry.attach_task(run_record.run_id, chat_task)
                    started = True
                finally:
                    if not started:
                        # Whatever ended the window (an error, a cancelled
                        # socket) still propagates, so a disconnect tears
                        # the connection down normally; the terminal record
                        # makes ``mark_detached`` a no-op.
                        if chat_task is not None and not chat_task.done():
                            chat_task.cancel()
                        run_registry.set_status(
                            run_record.run_id,
                            RunStatus.FAILED,
                            error="The run could not be started",
                        )
                connection_run_ids.add(run_record.run_id)

            elif message_type == "context_usage_request":
                # Issue #877: the context meter's estimate for a conversation
                # just opened (or a model just switched to), before its next
                # turn. Read-only, and skipped while a turn is running: that
                # turn reports its own usage when it ends.
                async def answer_usage(request: dict) -> None:
                    if work.busy():
                        return
                    last_usage_request["at"] = time.monotonic()
                    try:
                        await chat_service.report_context_usage(
                            session_id,
                            request.get("model", ""),
                            user_email,
                            auto_compact=request.get("auto_compact"),
                            conversation_id=_normalize_conversation_id(request.get("conversation_id")),
                        )
                    except DomainError as e:
                        logger.info("Context usage estimate refused: %s", type(e).__name__)
                    except Exception as e:
                        # A read-only meter request must never end the socket
                        # or leave an unretrieved task error behind.
                        logger.warning("Context usage estimate failed: %s", type(e).__name__)

                async def answer_later(delay: float) -> None:
                    await asyncio.sleep(delay)
                    request, last_usage_request["pending"] = last_usage_request["pending"], None
                    if request is not None:
                        await answer_usage(request)

                wait = 1.0 - (time.monotonic() - last_usage_request["at"])
                timer = last_usage_request["timer"]
                if wait <= 0 and (timer is None or timer.done()):
                    await answer_usage(data)
                else:
                    last_usage_request["pending"] = data
                    if timer is None or timer.done():
                        last_usage_request["timer"] = asyncio.create_task(answer_later(max(wait, 0.0)))

            elif message_type == "compact_context":
                # Issue #877: manual compaction between turns. It runs through
                # handle_chat_message (compact_only) so it gets every check a
                # turn gets -- required level, conversation classification and
                # ownership, model authorization -- and is saved the same way.
                # It never starts while a turn or run is executing in the
                # conversation: compaction rewrites what the next request
                # carries, and a running turn owns that.
                compact_conversation_id = _normalize_conversation_id(data.get("conversation_id"))
                busy = work.busy() or (
                    compact_conversation_id
                    and run_registry.active_for_conversation_any_owner(compact_conversation_id)
                )
                if busy:
                    await websocket.send_json({
                        "type": "context_compaction",
                        "status": "failed",
                        "trigger": "manual",
                        "error": "The conversation is still running. Compact it once the turn has finished.",
                        "conversation_id": compact_conversation_id,
                    })
                    continue
                if compact_conversation_id:
                    refusal = _conversation_access_error(
                        chat_service, compact_conversation_id, user_email
                    )
                    if refusal is not None:
                        await websocket.send_json(refusal)
                        await websocket.send_json(_compaction_refused(compact_conversation_id))
                        continue

                async def handle_compact(data=data, conversation_id=compact_conversation_id):
                    # Every refusal below also ends the client's pending
                    # compaction; the error frame says why.
                    refused = _compaction_refused(conversation_id)
                    try:
                        await chat_service.handle_chat_message(
                            session_id=session_id,
                            content="",
                            model=data.get("model", ""),
                            user_email=user_email,
                            compact_only=True,
                            compact_focus=data.get("focus"),
                            auto_compact=data.get("auto_compact"),
                            compliance_level=data.get("compliance_level_filter"),
                            update_callback=lambda message: websocket_update_callback(websocket, message),
                            incognito=turn_is_off_record(data),
                            conversation_id=conversation_id,
                        )
                    except asyncio.CancelledError:
                        # Stopped before it finished: end the client's pending
                        # state, best effort, then unwind as cancelled.
                        try:
                            await asyncio.wait_for(websocket_update_callback(websocket, refused), timeout=1.0)
                        except (Exception, asyncio.CancelledError):
                            # The socket is already gone, or this task is being
                            # cancelled again. The frame is best-effort; the
                            # cancellation still propagates below.
                            pass
                        raise
                    except ValidationError as e:
                        await websocket_update_callback(websocket, {
                            "type": "error",
                            "message": str(e.message if hasattr(e, "message") else e),
                            "error_type": (
                                e.code
                                if getattr(e, "code", None) == CONVERSATION_CLASSIFICATION_ERROR
                                else "validation"
                            ),
                        })
                        await websocket_update_callback(websocket, refused)
                    except DomainError as e:
                        await websocket_update_callback(websocket, {
                            "type": "error",
                            "message": str(e.message if hasattr(e, "message") else e),
                            "error_type": "authorization" if isinstance(e, AuthorizationError) else "domain",
                        })
                        await websocket_update_callback(websocket, refused)
                    except Exception as e:
                        logger.error("Unexpected error compacting a conversation: %s", e, exc_info=True)
                        await websocket_update_callback(websocket, {
                            "type": "context_compaction",
                            "status": "failed",
                            "trigger": "manual",
                            "error": "Context compaction failed unexpectedly.",
                        })

                work.compaction = asyncio.create_task(handle_compact())

            elif message_type == "download_file":
                # Handle file download (use authenticated user from connection).
                # A file produced by a tracked run lives in that run's session
                # file map, not the connection's, so searching only the
                # connection session would fail every download of a background
                # run's output. Try the connection session first (the common
                # case and the cheapest), then the sessions of this user's runs.
                filename = data.get("filename", "")
                # A client that knows the file's storage key sends it, and the
                # key decides. Names are only labels and two files can wear
                # labels that reduce to the same stored name, so a control with
                # the key must not have its bytes chosen by name matching.
                s3_key = data.get("s3_key")
                response = await _resolve_download(
                    chat_service,
                    _download_session_candidates(
                        run_registry, session_id, user_email, data
                    ),
                    filename,
                    user_email,
                    s3_key,
                )
                # Echo the run identity the client addressed so a client that
                # routes frames by conversation can place the reply.
                if response is not None:
                    for key in ("run_id", "conversation_id"):
                        if data.get(key) and not response.get(key):
                            response[key] = data.get(key)
                await websocket.send_json(response)

            elif message_type == "restore_conversation":
                # Release MCP sessions for the current conversation before restoring
                session = await chat_service.session_repository.get(session_id)
                if session:
                    # The connection is moving to another conversation, so the
                    # runs it started before this point no longer have a home
                    # here. New Chat gets this for free (it installs a fresh
                    # Session); restore keeps the object, so say it.
                    forget_run_conversations(session)
                    old_conv_id = session.context.get("conversation_id")
                    # Issue #884: navigation controls what is *visible*, not
                    # what is allowed to execute. Releasing the MCP sessions of
                    # a conversation that still has a live run would pull the
                    # tool clients out from under an agent that is mid-step,
                    # just because the user looked at something else.
                    if old_conv_id and run_registry.active_for_conversation(
                        old_conv_id, user_email
                    ) is not None:
                        logger.info(
                            "Keeping MCP sessions for conversation %s; a run still owns it",
                            sanitize_for_logging(str(old_conv_id)),
                        )
                    elif old_conv_id:
                        try:
                            await _release_conversation_mcp_sessions(chat_service, old_conv_id, user_email)
                        except Exception as e:
                            logger.debug("Error releasing MCP sessions on restore: %s", e)

                # Restore a saved conversation into the current session.
                # The handler returns an error frame on access denied, but a
                # DomainError still propagates as a transport invariant
                # safety net so a future raise cannot tear down the
                # WebSocket here (matches the chat-handler contract).
                try:
                    response = await chat_service.handle_restore_conversation(
                        session_id=session_id,
                        conversation_id=data.get("conversation_id", ""),
                        messages=data.get("messages", []),
                        user_email=user_email,
                        # The client's active level, when it sends one: a
                        # conversation recorded under another classification
                        # is refused before it is loaded (issue #1042).
                        compliance_level=data.get("compliance_level_filter", UNSET),
                    )
                except DomainError as e:
                    logger.warning(
                        "Domain error in restore_conversation: %s", e
                    )
                    log_metric("error", user_email, error_type="domain")
                    response = {
                        "type": "error",
                        "message": str(e.message if hasattr(e, "message") else e),
                        "error_type": (
                            "authorization"
                            if isinstance(e, AuthorizationError)
                            else "domain"
                        ),
                    }
                _echo_request_id(data, response)
                await websocket.send_json(response)

                # A refused restore (authorization, or the id simply not
                # found) gets nothing more: the approval and segment replays
                # below belong to a conversation the client actually loaded.
                if isinstance(response, dict) and response.get("type") == "error":
                    continue

                # Issue #884: if a run in the conversation the user just opened
                # is blocked on an approval, re-send the request now. It was
                # dropped when it first arrived (the user was elsewhere), and
                # without this replay the run stays blocked until it times out
                # with no way for anyone to answer it.
                for pending in run_registry.pending_requests_for_conversation(
                    data.get("conversation_id", ""), user_email
                ):
                    await websocket.send_json(pending)

                # Issue #957: re-attach the answer the client was away for. A
                # tracked run streams only to the connection that started it,
                # and this client dropped every frame emitted while it showed
                # another conversation -- so what it displays for the open
                # segment starts at the token that happened to be current when
                # it came back. The registry holds that segment's text; send
                # it and let the live stream continue on top. Replaying to any
                # of the user's sockets (not only the run's own) is what a
                # second tab needs: it will get no further frames, so this
                # snapshot plus the "in progress" marker is its whole window.
                # The frame carries the run's ids, so a client that has already
                # navigated away again drops it like any other run event.
                reopened = run_registry.active_for_conversation(
                    str(data.get("conversation_id") or "").strip(), user_email
                )
                replay_frame = _stream_replay_frame(reopened)
                if replay_frame is not None:
                    await websocket.send_json(replay_frame)

            elif message_type == "reset_session":
                # Issue #884: only the plain turn on this connection's session
                # is cancelled here. Runs with their own session are not owned
                # by the visible conversation, so "New Chat" must not stop one
                # -- that was precisely the behaviour this issue removes. They
                # keep executing, keep their MCP sessions (see below), and keep
                # reporting status to the client through run_status frames.
                #
                # If a chat is still generating when the user starts a new chat,
                # cancel it first so tokens don't keep streaming into the fresh
                # session (defense-in-depth; the frontend also sends
                # stop_streaming before reset_session when it knows generation
                # is in progress). Let the cancelled turn finish committing
                # before the reset (issue #755): its cleanup persists the
                # interrupted turn and emits conversation_saved for the *old*
                # conversation, which arriving after session_reset would
                # re-point the fresh empty chat at the abandoned conversation
                # id. Bounded so a wedged task cannot block the reset.
                await _cancel_connection_turns(
                    run_registry, session_id, user_email, work, include_compaction=True
                )

                # Handle session reset (use authenticated user from connection).
                # handle_reset_session itself releases the old conversation's
                # MCP sessions before generating a new conversation_id.
                # A tracked run may own the conversation this session is
                # currently pointing at; handle_reset_session would otherwise
                # release its MCP sessions on the way to a fresh conversation.
                try:
                    reset_session_record = await chat_service.session_repository.get(session_id)
                    reset_conv_id = (
                        reset_session_record.context.get("conversation_id")
                        if reset_session_record
                        else None
                    )
                    preserve_resources = (
                        run_registry.active_for_conversation(reset_conv_id, user_email)
                        is not None
                    )
                    response = await chat_service.handle_reset_session(
                        session_id=session_id,
                        user_email=user_email,
                        preserve_conversation_resources=preserve_resources,
                    )
                except DomainError as e:
                    # Session store unavailable, or the session was resumed
                    # by another connection (issue #1091): tell the client
                    # rather than dropping the socket.
                    response = {"type": "error", "message": e.message, "error_type": "domain"}
                _echo_request_id(data, response)
                await websocket.send_json(response)

            elif message_type == "attach_file":
                # Handle file attachment to session (use authenticated user, not client-sent)
                response = await chat_service.handle_attach_file(
                    session_id=session_id,
                    s3_key=data.get("s3_key"),
                    user_email=user_email,  # Use authenticated user from connection
                    update_callback=lambda message: websocket_update_callback(websocket, message)
                )
                await websocket.send_json(response)

            elif message_type == "auto_approve_tools":
                # The switch changed while work is in flight. Every run keeps
                # the bit on its record, which is what the tool gate reads, and
                # a closed browser still executes against. Only a real boolean
                # True opts in.
                # The frame may also carry the "Always allow" list (issue
                # #1310); absent means unchanged, for older clients.
                await set_auto_approve(
                    run_registry,
                    user_email,
                    data.get("enabled") is True,
                    allowlist_from_frame(data),
                )

            elif message_type == "tool_approval_response":
                # Handle tool approval response. Arguments stay out of the
                # info log: they may include sensitive user data.
                tool_call_id = data.get("tool_call_id")
                approved = data.get("approved", False)
                logger.info(
                    "Received tool approval response: %s",
                    summarize_tool_approval_response_for_logging(data),
                )
                # Constants only. CodeQL traces the raw flag and the call id
                # into this line, and does not treat sanitize_for_logging as
                # a log-injection sanitizer.
                safe_tool_call_id = str(tool_call_id).replace("\r", "").replace("\n", "")
                approved_label = "yes" if approved is True else "no"
                logger.info(
                    "Processing approval: tool_call_id=%s, approved=%s",
                    safe_tool_call_id, approved_label,
                )

                from atlas.application.chat.approval_resolution import decide_tool_approval

                kind, frame = await decide_tool_approval(data, user_email)
                if kind == "accepted":
                    # The run that was paused on this approval is working
                    # again -- or still paused on its other parallel tools.
                    _resume_waiting_run(run_registry, user_email, data)
                elif kind == "recorded":
                    # Only a shared outcome was written; the executor lives on
                    # another replica. Nothing on this replica was waiting on
                    # this request. Wake the executor rather than leave it to
                    # its next poll (issue #1128); the outcome is already
                    # settled, so a repeated nudge cannot settle it again.
                    nudge_approval(run_registry, user_email, frame)
                elif frame is not None:
                    # Duplicate: the settled outcome, not an error that ends
                    # the turn. Unknown: the error frame, which names the
                    # request so the client can drop that card only.
                    await websocket.send_json(frame)

                logger.info("Approval response handled: kind=%s", sanitize_for_logging(kind))
                # No response needed - the approval will unblock the waiting tool execution

            elif message_type == "stop_streaming":
                # Issue #884: Stop addresses one run. A client that names a
                # run_id (or the conversation it is looking at) stops exactly
                # that run and nothing else -- stopping A must never stop B.
                # A frame with neither means this connection's own plain turn,
                # which is what an older client sends.
                await _stop_frame(data)

            elif message_type == "agent_control":
                # `agent_control` with action="stop" cancels the active agent
                # run. The native agentic loop has no user-input-wait branch, so
                # the message is always handled here as a plain task cancel.
                action = data.get("action")
                if action == "stop":
                    await _stop_frame(data)

            elif message_type == "elicitation_response":
                # Handle elicitation response
                from atlas.application.chat.elicitation_manager import get_elicitation_manager
                elicitation_manager = get_elicitation_manager()

                elicitation_id = data.get("elicitation_id")
                action = data.get("action", "cancel")
                response_data = data.get("data")

                logger.info(
                    f"Received elicitation response: id={sanitize_for_logging(elicitation_id)}, "
                    f"action={action}"
                )

                # Fail-closed ownership check lives in the manager: a bound
                # elicitation only accepts a response from the user it was
                # created for, so an id leaked to another session cannot inject
                # data into this tool execution.
                result = elicitation_manager.handle_elicitation_response(
                    elicitation_id=elicitation_id,
                    action=action,
                    data=response_data,
                    user_email=user_email,
                )

                if result:
                    _resume_waiting_run(run_registry, user_email, data)
                else:
                    await websocket.send_json({
                        "type": "error",
                        "message": "No matching pending elicitation",
                        "error_type": "unknown_elicitation",
                        "elicitation_id": elicitation_id,
                    })

                logger.info(f"Elicitation response handled: result={sanitize_for_logging(result)}")
                # No response needed - the elicitation will unblock the waiting tool execution

            elif message_type == "list_runs":
                # Issue #884: how a freshly opened (or reconnected) client
                # learns which conversations are still working. Without this a
                # user who closed the tab while an agent was running would
                # reopen to a history list with no indication that anything is
                # in flight.
                # Pending cards are not replayed here. Restore already sends
                # them once, and sending them again stacked a second card for
                # the same request (issue #1122). A replica that did not start
                # the run still overlays the shared projection, so the sidebar
                # shows the same activity.
                runs = run_registry.snapshot_for_user(user_email)
                from atlas.application.chat.runs.in_flight import compose_run_list

                watch_end = data.get("watch_end") is True
                watched_conversation = data.get("conversation_id") or None
                if watch_end and not watched_conversation:
                    await websocket.send_json({
                        "type": "error",
                        "message": "watch_end needs a conversation_id",
                        "error_type": "invalid_request",
                    })
                    continue
                runs, degraded = await compose_run_list(
                    user_email, runs, ended_for=watched_conversation if watch_end else None
                )
                await websocket.send_json({
                    "type": "runs_snapshot",
                    "runs": runs,
                    "degraded": degraded,
                    "max_concurrent_runs_per_user": run_registry.max_concurrent_runs_per_user,
                })

            else:
                logger.warning(f"Unknown message type: {sanitize_for_logging(message_type)}")
                await websocket.send_json({
                    "type": "error",
                    "message": f"Unknown message type: {sanitize_for_logging(message_type)}"
                })

    except WebSocketDisconnect as exc:
        # [CONN] marks a connectivity event; authentication problems are
        # logged as [AUTH] (issue #1266), so the two can be told apart.
        logger.info(
            "[CONN] WebSocket closed code=%s session=%s",
            exc.code,
            sanitize_for_logging(str(session_id)),
        )
    finally:
        usage_timer = last_usage_request.get("timer")
        if usage_timer is not None and not usage_timer.done():
            usage_timer.cancel()
        # Tear down on every exit, not only a clean disconnect: a handler
        # error that ends the socket must still end its session, or a shared
        # store keeps it marked active and owned by a dead connection, and
        # every reconnect is refused until the TTL expires (issue #1091).
        try:
            await cleanup_disconnected_session(
                chat_service, session_id, user_email, work, connection_run_ids
            )
        except Exception as e:  # pragma: no cover - teardown must not mask the exit
            logger.warning("Error tearing down session on socket exit: %s", type(e).__name__)
        # Stop feeding run-status frames to a socket that is gone; the runs
        # themselves keep going.
        unsubscribe_run_status()


if static_dir.exists():
    # Known SPA frontend routes from frontend/src/App.jsx. F5 on any of
    # these (or a deeper React Router subroute) should serve index.html.
    # Anything else falls through to a real 404 instead of being silently
    # masked by the SPA — important because `/help-images/...`, `/admin/
    # telemetry/turn/{id}`, etc. have legitimate non-SPA handlers whose
    # 404 / validation responses must not be hidden.
    _SPA_ROUTE_PREFIXES = (
        "marketplace",
        "help",
        "admin",
        "files",
    )

    @app.get("/{full_path:path}")
    async def spa_catchall(full_path: str):
        if ".." in full_path.split("/"):
            raise HTTPException(status_code=404, detail="Not Found")
        first = full_path.split("/", 1)[0]
        if first not in _SPA_ROUTE_PREFIXES:
            raise HTTPException(status_code=404, detail="Not Found")
        return _spa_index_response()


if __name__ == "__main__":
    import os

    import uvicorn

    # Use environment variable for host binding, default to localhost for security
    # Set ATLAS_HOST=0.0.0.0 in production environments where needed
    host = os.getenv("ATLAS_HOST", "127.0.0.1")
    port = int(os.getenv("PORT", 8000))

    from atlas.core.security_config import validate_debug_configuration
    validate_debug_configuration(config.app_settings, host)
    # Keep the process environment consistent with the address we are about to
    # bind so the lifespan guard resolves the same effective host.
    os.environ["ATLAS_HOST"] = host

    uvicorn.run(
        app,
        host=host,
        port=port,
        ws_ping_interval=config.app_settings.websocket_keepalive_interval_seconds,
        ws_ping_timeout=config.app_settings.websocket_keepalive_timeout_seconds,
    )
