"""Persist tool-call input/output into conversation history (issue #684).

Tool calls surface in the UI through transient WebSocket events
(``tool_start`` / ``tool_complete`` / ``tool_error``); they were never written
to the session's :class:`ConversationHistory`, so the tool name, input
arguments, and output result all vanished when a saved conversation was
reloaded or exported.

:class:`ToolCallRecorder` wraps the turn's ``update_callback`` so it observes
those same already-UI-sanitized payloads as they stream to the client, then
turns them into display-only ``tool_call`` :class:`Message` records. Reusing
the emitted payloads (rather than the raw :class:`ToolResult`) keeps the
persisted view byte-for-byte consistent with what the user saw live, including
the token/filename sanitization applied before display.

The resulting messages are role ``tool`` and carry ``message_type=tool_call``
metadata, so they are excluded from
:meth:`ConversationHistory.get_messages_for_llm` and never replayed to the
model as conversation turns.

They are not entirely invisible to the model, though: since issue #755 these
rows are the source for the capped, explicitly-delimited tool digest built by
:mod:`atlas.application.chat.utilities.agent_digest`, which quotes their
arguments and results as untrusted data on the turn's closing assistant
message. Nothing here is replayed verbatim as a ``tool`` message.

The canvas tool is the exception that is still not a transcript row (issue
#1157). Its text is the user's document, so it is stored separately as a
display-only ``canvas_artifact`` and folded into later requests by
:mod:`atlas.domain.messages.canvas_context`. The 8000-character tool I/O cap
does not apply to that text.
"""

import asyncio
import logging
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from atlas.application.chat.runs.context import get_current_run
from atlas.application.chat.utilities.canvas_history import (
    canvas_artifact_messages,
    canvas_text,
)
from atlas.domain.messages.message_usage import TOOL_INVOCATION_KEY
from atlas.domain.messages.models import ConversationHistory, Message, MessageRole
from atlas.modules.llm.usage_tracking import current_invocation_id
from atlas.modules.mcp_tools.atlas_server import CANVAS_TOOL_NAME, SLEEP_TOOL_NAME, normalize_tool_name

logger = logging.getLogger(__name__)

UpdateCallback = Callable[[Dict[str, Any]], Awaitable[None]]

# Persisted tool I/O is stored in ``conversation_messages.metadata_json``. A tool
# invocation can carry a base64 file upload as input or emit a very large output,
# which would bloat the saved conversation / DB row indefinitely. Cap individual
# string values so persistence stays bounded; the live UI event is forwarded
# untouched, so only what is written to history is elided (matching the
# display-side elision the frontend already applies on export).
_MAX_STR_CHARS = 8000
# Stop walking absurdly deep structures; anything past this is stored as-is.
_MAX_DEPTH = 6

# Total budget for announcing every interrupted call. A half-open socket can
# accept a write that never completes, and the unwind must not park on a
# best-effort notification.
_NOTIFY_BUDGET_SECONDS = 2.0

# Shown in the stopped tool row, live and after a reload.
_INTERRUPTED_RESULT = "Stopped before the tool result was recorded."

# Statuses a Stop closes out. A sleeping or in-progress call never reported a
# result either, and left open it would reload as still running.
_OPEN_STATUSES = (None, "calling", "in_progress", "sleeping")

# Execution timing persisted on each tool row (issue #1328).
_TIMING_FIELDS = ("started_at", "completed_at", "duration_ms", TOOL_INVOCATION_KEY)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mark_started(entry: Dict[str, Any]) -> None:
    """Stamp the first start of a call: wall-clock time and the LLM call behind it."""
    if "started_at" not in entry:
        entry["started_at"] = _utc_now_iso()
        entry["_started_ns"] = time.monotonic_ns()
    invocation = current_invocation_id()
    if invocation and TOOL_INVOCATION_KEY not in entry:
        entry[TOOL_INVOCATION_KEY] = invocation


def _mark_finished(entry: Dict[str, Any]) -> None:
    """Stamp a call's end; the duration is measured on the monotonic clock."""
    entry["completed_at"] = _utc_now_iso()
    started = entry.get("_started_ns")
    if isinstance(started, int):
        entry["duration_ms"] = max(0, (time.monotonic_ns() - started) // 1_000_000)


def _elide_for_storage(value: Any, depth: int = 0) -> Any:
    """Recursively cap large string values so persisted tool I/O stays bounded."""
    if isinstance(value, str):
        if len(value) > _MAX_STR_CHARS:
            dropped = len(value) - _MAX_STR_CHARS
            return value[:_MAX_STR_CHARS] + f"…[truncated {dropped} chars]"
        return value
    if depth >= _MAX_DEPTH:
        return value
    if isinstance(value, dict):
        return {k: _elide_for_storage(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_elide_for_storage(v, depth + 1) for v in value]
    return value


class ToolCallRecorder:
    """Wrap an update callback and capture tool-call events for persistence."""

    def __init__(self, inner: Optional[UpdateCallback], user_email: Optional[str] = None):
        self._inner = inner
        # Owner of the shared execution projection (issue #1122). The
        # interrupted notices are published there too, so a reload or a
        # joined tab stops spinning the rows a Stop closed.
        self._user_email = user_email
        # The run this recorder belongs to, captured at construction. Since
        # issue #925 a turn's callback can carry frames that are not this
        # turn's: a sub-conversation launched by ``atlas_launch_subagent`` emits over
        # the same socket, tagged with its own run. Those rows belong in the
        # child's transcript, and persisting them here would splice a
        # sub-conversation's tool calls into its parent's saved history.
        context = get_current_run()
        self._run_id = context.run_id if context else None

        # Keyed by tool_call_id, insertion-ordered so persisted rows match the
        # order the tools were invoked in this turn.
        self._calls: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        # Canvas writes this turn, keyed by invocation_id or tool_call_id.
        # Kept off ``_calls`` so they never become transcript tool rows.
        self._canvas: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        # Payloads queued by a mark_incomplete flush, drained by
        # notify_incomplete() once the history write is done.
        self._interrupted_notices: List[Dict[str, Any]] = []

    @property
    def inner(self) -> Optional[UpdateCallback]:
        """The callback this recorder wraps, for callers needing raw delivery."""
        return self._inner

    async def __call__(self, payload: Dict[str, Any]) -> None:
        # Record defensively: a malformed payload must never break the actual
        # event delivery the UI depends on.
        try:
            if isinstance(payload, dict):
                self._record(payload)
        except Exception:  # pragma: no cover - belt and suspenders
            # Fail open so UI event delivery never breaks, but leave a trace so a
            # silent persistence gap is diagnosable at production log levels.
            logger.warning("ToolCallRecorder failed to record a tool event", exc_info=True)
        if self._inner is not None:
            await self._inner(payload)

    def _record(self, payload: Dict[str, Any]) -> None:
        payload_run_id = payload.get("run_id")
        if payload_run_id is not None and payload_run_id != self._run_id:
            # Another run's event passing through this turn's callback (#925).
            return
        event_type = payload.get("type")
        # The panel's own frame. It carries the exact text that was shown and
        # overwrites the arguments captured at tool_start. Progress updates
        # from other tools emit the same event type with no tool_call_id;
        # those are not conversation artifacts and are ignored.
        if event_type == "canvas_content":
            self._note_displayed_canvas(payload)
            return
        tool_call_id = payload.get("tool_call_id")
        if not tool_call_id or event_type not in (
            "tool_start", "tool_complete", "tool_error", "auth_required",
        ):
            return
        if event_type == "tool_error" and payload.get("elicitation_id"):
            # An elicitation timeout: the tool is still running and reports
            # its own result. Recording it here would save the row as expired,
            # and a later Stop could not close it as interrupted.
            return
        # The canvas tool renders into the canvas panel, not the transcript.
        # The text is saved as a canvas artifact instead of a tool_call row.
        if normalize_tool_name(payload.get("tool_name")) == CANVAS_TOOL_NAME:
            if event_type in ("tool_start", "tool_complete", "tool_error"):
                self._record_canvas(payload)
            return

        # invocation_id keeps a later step's reused tool_call_id from
        # overwriting the row this step already recorded.
        storage_key = payload.get("invocation_id") or tool_call_id
        entry = self._calls.setdefault(storage_key, {"tool_call_id": tool_call_id})
        if payload.get("tool_name"):
            entry["tool_name"] = payload["tool_name"]
        for field in ("invocation_id", "run_id", "step", "conversation_id"):
            if payload.get(field) is not None:
                entry[field] = payload[field]

        if event_type == "tool_start":
            _mark_started(entry)
            entry["server_name"] = payload.get("server_name")
            entry["arguments"] = payload.get("arguments")
            if normalize_tool_name(payload.get("tool_name")) == SLEEP_TOOL_NAME:
                if entry.get("status") not in ("completed", "failed", "interrupted", "expired", "rejected"):
                    entry["status"] = "sleeping"
            else:
                entry.setdefault("status", "calling")
        elif event_type == "tool_complete":
            _mark_finished(entry)
            entry["result"] = payload.get("result")
            entry["status"] = "completed" if payload.get("success") else "failed"
        elif event_type == "tool_error":
            _mark_finished(entry)
            entry["result"] = payload.get("error")
            status = payload.get("status") or "failed"
            if status not in ("failed", "expired", "rejected", "interrupted"):
                status = "failed"
            entry["status"] = status
        elif event_type == "auth_required":
            # The executor aborts the call after emitting this (no
            # tool_complete/tool_error follows), so treat it as terminal:
            # without this the row would persist as status="calling" and
            # reload as a forever-in-progress tool.
            _mark_finished(entry)
            entry["result"] = payload.get("message") or "Authentication required"
            entry["status"] = "failed"

    def _canvas_entry(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """The canvas write this event belongs to, created on first sight."""
        tool_call_id = payload.get("tool_call_id")
        storage_key = payload.get("invocation_id") or tool_call_id
        entry = self._canvas.setdefault(storage_key, {
            "tool_call_id": tool_call_id,
            "artifact_id": storage_key,
        })
        if payload.get("tool_name"):
            entry["tool_name"] = payload["tool_name"]
        for field in ("invocation_id", "run_id", "step", "conversation_id"):
            if payload.get(field) is not None:
                entry[field] = payload[field]
        return entry

    def _record_canvas(self, payload: Dict[str, Any]) -> None:
        """Remember one canvas-tool event. The result text is not the document.

        The text itself comes only from the ``canvas_content`` frame. The
        tool_start arguments are a draft: an approval may edit them, and a
        denied or hook-blocked call never reaches the panel, so storing them
        would put an undisplayed draft over the document the user saw.
        """
        entry = self._canvas_entry(payload)
        event_type = payload.get("type")
        if event_type == "tool_start":
            entry.setdefault("status", "calling")
        elif event_type == "tool_complete":
            # ``result`` is the short "Canvas content displayed: ..." echo.
            # Replacing the document with it is the bug this row exists to fix.
            entry["status"] = "completed" if payload.get("success") else "failed"
        elif event_type == "tool_error":
            entry["status"] = "failed"

    def _note_displayed_canvas(self, payload: Dict[str, Any]) -> None:
        """Store the shown text on its canvas write and move it to the end.

        Only a frame named for the canvas tool counts. A tracked tool's
        callback stamps its own id and name on the canvas updates it emits,
        and those must not become documents or overwrite an earlier write
        that reused the same provider id.
        """
        tool_call_id = payload.get("tool_call_id")
        if not tool_call_id:
            return
        if normalize_tool_name(payload.get("tool_name")) != CANVAS_TOOL_NAME:
            return
        text = canvas_text(payload.get("content"))
        if not text:
            return
        invocation = payload.get("invocation_id")
        key = invocation or tool_call_id
        entry = self._canvas.get(key)
        if entry is None and not invocation:
            # An untracked frame matches the open write with this id. A
            # tracked frame never falls back across invocation ids.
            for candidate_key, candidate in self._canvas.items():
                if candidate.get("tool_call_id") == tool_call_id and not candidate.get("invocation_id"):
                    key = candidate_key
                    entry = candidate
                    break
        if entry is None:
            return
        entry["canvas_content"] = text
        for field in ("invocation_id", "run_id", "step", "conversation_id"):
            if payload.get(field) is not None and entry.get(field) is None:
                entry[field] = payload[field]
        self._canvas.move_to_end(key)

    def messages(self) -> List[Message]:
        """Build display-only ``tool_call`` messages from recorded events."""
        out: List[Message] = []
        for entry in self._calls.values():
            tool_name = entry.get("tool_name")
            if not tool_name:
                # A bare progress/error event with no start: nothing renderable.
                continue
            metadata = {
                "message_type": "tool_call",
                "tool_call_id": entry.get("tool_call_id"),
                "tool_name": tool_name,
                "server_name": entry.get("server_name") or "tool",
                "arguments": _elide_for_storage(entry.get("arguments") or {}),
                "result": _elide_for_storage(entry.get("result")),
                "status": entry.get("status") or "completed",
            }
            for field in ("invocation_id", "run_id", "step", *_TIMING_FIELDS):
                if entry.get(field) is not None:
                    metadata[field] = entry[field]
            out.append(Message(
                role=MessageRole.TOOL,
                content=f"Tool call: {tool_name}",
                metadata=metadata,
            ))
        return out

    async def notify_incomplete(self) -> None:
        """Tell the UI about calls the last flush closed out as interrupted.

        The live row was created on ``tool_start`` and nothing else arrives on
        the cancel path, so without this it spins as "CALLING" until a reload
        replaces it with the persisted ``interrupted`` row -- the live view
        contradicting the saved one (issue #755).

        Queued by ``flush(mark_incomplete=True)`` and drained here, so
        persistence never waits on a socket. The whole drain shares one
        deadline: a concurrent round can leave many calls pending, and a
        per-write timeout would multiply into a stall long enough to outlast
        the reset_session wait that keeps ``conversation_saved`` ahead of
        ``session_reset``.
        """
        notices, self._interrupted_notices = self._interrupted_notices, []
        if self._inner is None or not notices:
            return
        deadline = asyncio.get_event_loop().time() + _NOTIFY_BUDGET_SECONDS
        for payload in notices:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                logger.warning(
                    "Interrupt announcement budget exhausted; %d tool row(s) "
                    "will show as in-progress until reload",
                    len(notices) - notices.index(payload),
                )
                return
            try:
                await asyncio.wait_for(self._announce(payload), timeout=remaining)
            except (Exception, asyncio.CancelledError):
                # CancelledError is listed explicitly because it is not an
                # Exception: the frontend sends stop_streaming then
                # reset_session, so a second cancel can land mid-write, and
                # letting it through would replace the exception being unwound
                # -- which may be a real failure, not a user stop. Interpreter
                # signals (KeyboardInterrupt, SystemExit) are deliberately
                # still allowed to propagate.
                logger.warning(
                    "Could not announce interrupted tool call %s; its row will "
                    "show as in-progress until reload",
                    payload.get("tool_call_id"),
                    exc_info=True,
                )
                continue

    async def _announce(self, payload: Dict[str, Any]) -> None:
        """Send one interrupted notice to the client and the projection."""
        await self._inner(payload)
        if not (payload.get("invocation_id") and payload.get("conversation_id") and self._user_email):
            return
        from atlas.application.chat.runs.execution_state import publish_execution_event

        await publish_execution_event({**payload, "user_email": self._user_email})

    async def unwind(self, history: ConversationHistory) -> None:
        """Close out a turn that is being cancelled: persist, then announce.

        The order is the contract. ``flush`` is synchronous and cannot block;
        the announcement is a socket write a half-open connection can park on.
        Losing the announcement costs a spinning row until reload -- losing the
        flush costs the turn's completed work.
        """
        try:
            self.flush(history, mark_incomplete=True)
        except Exception:  # pragma: no cover - never mask the real failure
            logger.warning("Failed to flush tool calls while unwinding", exc_info=True)
        await self.notify_incomplete()

    def flush(self, history: ConversationHistory, mark_incomplete: bool = False) -> None:
        """Append recorded tool-call messages to a history, then reset.

        Call immediately before adding the turn's final assistant message so
        the persisted order is ``user -> tool_call(s) -> assistant``. Clearing
        afterwards makes repeated flushes within a turn idempotent.

        ``mark_incomplete`` closes out calls that never reported a result --
        the turn was stopped or the connection dropped mid-execution
        (issue #755). Without it those rows persist as ``status="calling"`` and
        reload as a tool that is forever in progress.
        """
        if mark_incomplete:
            for entry in self._calls.values():
                if entry.get("status") in _OPEN_STATUSES:
                    if entry.get("tool_name"):
                        # Queued for notify_incomplete(), which the caller
                        # awaits once persistence is safely done. The
                        # invocation identity lets the client close this row
                        # and not another step's row that reused call_0.
                        notice = {
                            "type": "tool_interrupted",
                            "tool_call_id": entry["tool_call_id"],
                            "tool_name": entry["tool_name"],
                            "status": "interrupted",
                            "result": _INTERRUPTED_RESULT,
                        }
                        for field in ("invocation_id", "run_id", "step", "conversation_id"):
                            if entry.get(field) is not None:
                                notice[field] = entry[field]
                        self._interrupted_notices.append(notice)
                    # A distinct status, not "failed": the user stopping their
                    # own turn is not a tool error, and the UI renders the two
                    # differently.
                    entry["status"] = "interrupted"
                    entry.setdefault("result", _INTERRUPTED_RESULT)
                    if "completed_at" not in entry:
                        _mark_finished(entry)
            for entry in self._canvas.values():
                # Keep the text. A Stop must not drop the document, and the
                # canvas row is not a transcript bubble, so it is not announced.
                if entry.get("status") in _OPEN_STATUSES:
                    entry["status"] = "interrupted"
        for message in self.messages():
            history.add_message(message)
        for message in canvas_artifact_messages(list(self._canvas.values())):
            history.add_message(message)
        self._calls.clear()
        self._canvas.clear()
