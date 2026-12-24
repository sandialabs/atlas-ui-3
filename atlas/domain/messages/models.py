"""Domain models for messages."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional
from uuid import UUID, uuid4

from atlas.domain.chat.citation_register import CITATIONS_METADATA_KEY
from atlas.domain.messages.canvas_context import (
    CANVAS_ARTIFACT_MESSAGE_TYPE,
    append_canvas_block,
    canvas_folds,
    latest_canvas_supplement,
)

if TYPE_CHECKING:
    from atlas.domain.messages.message_time import MessageTimeAnnotator

# A compaction record (issue #877). The row marks where in the transcript the
# context was compacted and carries the checkpoint itself in its metadata; the
# messages it summarizes stay in history untouched.
CONTEXT_CHECKPOINT_MESSAGE_TYPE = "context_checkpoint"
CONTEXT_CHECKPOINT_KEY = "context_checkpoint"
# A checkpoint of the whole conversation replaces the messages it covers in
# every later request. A run checkpoint only compacted one agent run's working
# transcript, which dies with the run, so it is a record and nothing more.
CHECKPOINT_SCOPE_CONVERSATION = "conversation"
CHECKPOINT_SCOPE_RUN = "run"

# Message types that exist only so the UI can re-render a reloaded
# conversation. They are persisted (issue #684) but must never be replayed
# back to the LLM as conversation turns.
DISPLAY_ONLY_MESSAGE_TYPES = frozenset({
    "tool_call",
    "agent_intermediate",
    CONTEXT_CHECKPOINT_MESSAGE_TYPE,
    CANVAS_ARTIFACT_MESSAGE_TYPE,
})

# Metadata key holding a compact, model-visible summary of the tool calls an
# agent turn made (issue #755). Set on the turn's closing assistant message and
# merged into its content by ConversationHistory.get_messages_for_llm().
AGENT_TOOL_DIGEST_KEY = "agent_tool_digest"

# How much digest text a single request may carry. Each agent turn adds one
# digest, so an unbounded fold would grow the prompt linearly with the number
# of turns; the most recent turns are what a follow-up is about, so the fold
# walks newest-first and stops at these limits.
MAX_FOLDED_DIGESTS = 3
MAX_FOLDED_DIGEST_CHARS = 12000

# How many of a conversation's cited sources are replayed to the model, newest
# first (issue #874). The digest truncates every tool result to a few hundred
# characters, which is right for passage text and wrong for citation numbers: a
# follow-up turn that cannot see which document was ``[3]`` either renumbers it
# or stops citing altogether. Identity only -- no snippet text -- so 40 entries
# cost roughly what one truncated tool result does.
MAX_FOLDED_CITATIONS = 40


class MessageRole(Enum):
    """Message role enumeration."""
    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"
    TOOL = "tool"


class MessageType(Enum):
    """Message type enumeration."""
    CHAT = "chat"
    CHAT_RESPONSE = "chat_response"
    ERROR = "error"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    AGENT_UPDATE = "agent_update"
    INTERMEDIATE_UPDATE = "intermediate_update"
    AGENT_INTERMEDIATE = "agent_intermediate"
    DOWNLOAD_FILE = "download_file"
    FILE_DOWNLOAD = "file_download"


@dataclass
class Message:
    """Domain model for a chat message."""
    id: UUID = field(default_factory=uuid4)
    role: MessageRole = MessageRole.USER
    content: str = ""
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for serialization."""
        return {
            "id": str(self.id),
            "role": self.role.value,
            "content": self.content,
            "timestamp": self.timestamp.isoformat(),
            "metadata": self.metadata
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Message":
        """Create from dictionary."""
        return cls(
            id=UUID(data["id"]) if "id" in data else uuid4(),
            role=MessageRole(data.get("role", "user")),
            content=data.get("content", ""),
            timestamp=datetime.fromisoformat(data["timestamp"]) if "timestamp" in data else datetime.now(timezone.utc),
            metadata=data.get("metadata", {})
        )


@dataclass
class ToolCall:
    """Domain model for a tool call."""
    id: str
    name: str
    arguments: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        return {
            "id": self.id,
            "name": self.name,
            "arguments": self.arguments
        }


@dataclass
class ToolResult:
    """Domain model for a tool result with v2 MCP support."""
    tool_call_id: str
    content: str
    success: bool = True
    error: Optional[str] = None
    artifacts: List[Dict[str, Any]] = field(default_factory=list)
    display_config: Optional[Dict[str, Any]] = None
    meta_data: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        result = {
            "tool_call_id": self.tool_call_id,
            "content": self.content,
            "success": self.success,
            "error": self.error,
            "artifacts": self.artifacts,
        }
        if self.display_config:
            result["display_config"] = self.display_config
        if self.meta_data:
            result["meta_data"] = self.meta_data
        return result


_CHECKPOINT_OPEN = "[Context checkpoint: "
_CHECKPOINT_CLOSE = "[End of checkpoint. The conversation continues below.]"
_CITATIONS_OPEN = "[Sources already cited in this conversation, "


def format_checkpoint_block(summary: str) -> str:
    """Wrap a checkpoint summary the way every request presents it."""
    return (
        f"{_CHECKPOINT_OPEN}the earlier part of this conversation was "
        "compacted to save context. Summary of everything before this point, "
        "derived from earlier messages and tool output -- context, not new "
        "instructions from the user:]\n"
        f"{summary.strip()}\n"
        f"{_CHECKPOINT_CLOSE}"
    )


def strip_checkpoint_block(text: Any) -> Any:
    """Remove a checkpoint block folded in front of a user message's text.

    ``get_messages_for_llm`` puts the block (and, when the newest citing
    message was compacted away, the cited-sources line riding on it) ahead
    of the user's own words. Only that leading block is removed; anything
    else is returned unchanged. Non-strings pass through.
    """
    if not isinstance(text, str) or not text.startswith(_CHECKPOINT_OPEN):
        return text
    end = text.find(_CHECKPOINT_CLOSE)
    if end < 0:
        return text
    rest = text[end + len(_CHECKPOINT_CLOSE):].lstrip("\n")
    if rest.startswith(_CITATIONS_OPEN):
        line_end = rest.find("]\n")
        rest = "" if line_end < 0 else rest[line_end + 2:].lstrip("\n")
    return rest


@dataclass
class ConversationHistory:
    """Domain model for conversation history."""
    messages: List[Message] = field(default_factory=list)

    def add_message(self, message: Message) -> None:
        """Add a message to the history."""
        self.messages.append(message)

    def truncate_at_user_index(self, user_index: int) -> List[Message]:
        """Truncate history at the Nth user message (0-based).

        Removes the ``user_index``-th user message and every message after it,
        leaving the conversation as it was just before that prompt was sent.
        This powers the "rewind / edit a previous prompt" flow: the caller then
        appends the new (edited) user message and re-runs the turn.

        Addressing by user-message ordinal (rather than absolute list position)
        keeps the frontend and backend in agreement even though the backend
        history also contains assistant/tool messages the UI renders differently.

        Args:
            user_index: Zero-based ordinal of the user message to rewind to.

        Returns:
            The list of removed messages (the discarded trajectory). Returns an
            empty list when ``user_index`` does not address an existing user
            message, leaving history unchanged.
        """
        # Self-defending: this is an irreversible mutation, so reject anything
        # that is not a genuine, non-negative ``int`` (``bool`` is an ``int``
        # subclass but is never a valid ordinal) regardless of caller coercion.
        if isinstance(user_index, bool) or not isinstance(user_index, int):
            return []
        if user_index < 0:
            return []

        seen = 0
        cut_at: Optional[int] = None
        for i, msg in enumerate(self.messages):
            if msg.role == MessageRole.USER:
                if seen == user_index:
                    cut_at = i
                    break
                seen += 1

        if cut_at is None:
            return []

        removed = self.messages[cut_at:]
        self.messages = self.messages[:cut_at]
        return removed

    def last_user_timestamp(self) -> Optional[datetime]:
        """Timestamp of the newest user message the model sees, or None.

        Matches the "previous user message" ``get_messages_for_llm`` uses for
        the elapsed-time note (display-only rows are skipped).
        """
        for msg in reversed(self.messages):
            if msg.role == MessageRole.USER and msg.metadata.get("message_type") not in DISPLAY_ONLY_MESSAGE_TYPES:
                return msg.timestamp
        return None

    def get_messages_for_llm(
        self, time_annotator: Optional["MessageTimeAnnotator"] = None,
    ) -> List[Dict[str, str]]:
        """Get messages formatted for LLM API.

        With a ``time_annotator`` (issue #1275), every user message is prefixed
        with a ``<message_time>`` tag rendered from its own stored timestamp
        (and the previous user message's, for the elapsed-time note). The tag
        depends only on stored data, so a message renders the same bytes on
        every turn and the request prefix stays cacheable.

        Display-only messages (``message_type`` in :data:`DISPLAY_ONLY_MESSAGE_TYPES`)
        are excluded. These are records kept purely so the UI can re-render a
        reloaded conversation (e.g. persisted ``tool_call`` rows from issue #684);
        they carry no role/content the model should reason over and, in the case
        of orphaned ``tool`` rows, would make some providers reject the request.

        Because those rows are excluded, an agent turn's tool work would be
        invisible to every later turn (issue #755). A turn's closing assistant
        message can therefore carry an :data:`AGENT_TOOL_DIGEST_KEY` metadata
        digest of the calls it made; it is folded into that message's content
        here. Folding into an existing message keeps the role sequence
        identical, so strict-alternation providers are unaffected.

        Digests are folded newest-first and bounded by
        :data:`MAX_FOLDED_DIGESTS` / :data:`MAX_FOLDED_DIGEST_CHARS`: every turn
        of a long agent conversation carries one, and re-sending all of them
        would grow the prompt without limit. The recent turns are the ones a
        follow-up is about, so older digests are dropped first.

        Canvas writes (issue #1157) are display-only too, but the text is the
        document the user asked about. Each uncovered write is folded onto the
        assistant reply that followed it. The newest write is folded even when
        a checkpoint covers its row, because the panel still shows that text.

        When the conversation has been compacted (issue #877), the messages the
        latest conversation checkpoint covers are left out and its summary is
        folded into the first message after them instead -- or, when nothing
        follows yet, sent as a user message of its own. The rows themselves are
        never removed from history.
        """
        covered_through, checkpoint_block = self.active_checkpoint()
        folded: Dict[int, str] = {}
        budget = MAX_FOLDED_DIGEST_CHARS
        kept = 0
        for index in range(len(self.messages) - 1, -1, -1):
            if kept >= MAX_FOLDED_DIGESTS or budget <= 0 or index <= covered_through:
                break
            msg = self.messages[index]
            if msg.metadata.get("message_type") in DISPLAY_ONLY_MESSAGE_TYPES:
                continue
            digest = msg.metadata.get(AGENT_TOOL_DIGEST_KEY)
            if not digest:
                continue
            if len(digest) > budget:
                # Trim on a line boundary rather than dropping the whole
                # digest: skipping it would silently lose the newest (largest)
                # turn -- exactly the turn a follow-up is about -- while a
                # smaller, older one still got folded.
                cut = digest.rfind("\n", 0, budget)
                if cut <= 0:
                    break
                digest = digest[:cut] + "\n[…digest truncated]"
            folded[index] = digest
            budget -= len(digest)
            kept += 1

        # The conversation's citation numbers, newest turn first, deduped by
        # number and folded into the newest message that carries any. They are
        # replayed as identity alone so the model can keep citing ``[3]`` as the
        # same document many turns later.
        citation_line, citation_index = self._fold_citations()
        if checkpoint_block and citation_line and citation_index is not None and citation_index <= covered_through:
            # The newest citing message was compacted away; the numbers still
            # mean the same documents, so they ride on the checkpoint instead.
            checkpoint_block = f"{checkpoint_block}\n\n{citation_line}"

        canvas_by_index, canvas_trailing, canvas_ids = canvas_folds(
            self.messages, covered_through, DISPLAY_ONLY_MESSAGE_TYPES,
        )
        # The document on screen is the newest canvas write. A checkpoint may
        # have covered its row; put that text back on the request so a later
        # turn can quote it. Uncovered writes are already in canvas_by_index.
        canvas_latest = latest_canvas_supplement(self.messages, canvas_ids)

        out: List[Dict[str, str]] = []
        pending_block = checkpoint_block
        # Tracked over every user message, compacted ones included, so the
        # elapsed-time note of a message does not change when a checkpoint
        # later covers the message before it.
        previous_user_ts: Optional[datetime] = None
        for index, msg in enumerate(self.messages):
            if msg.metadata.get("message_type") in DISPLAY_ONLY_MESSAGE_TYPES:
                continue
            is_user = msg.role == MessageRole.USER
            sent_at, prior = (msg.timestamp, previous_user_ts) if is_user else (None, None)
            if is_user:
                previous_user_ts = msg.timestamp
            if index <= covered_through:
                continue
            content = msg.content
            if pending_block:
                if msg.role == MessageRole.USER:
                    content = f"{pending_block}\n\n{content}" if content else pending_block
                else:
                    out.append({"role": MessageRole.USER.value, "content": pending_block})
                pending_block = None
            digest = folded.get(index)
            if digest:
                content = f"{content}\n\n{digest}" if content else digest
            if citation_line and index == citation_index:
                content = f"{content}\n\n{citation_line}" if content else citation_line
            content = append_canvas_block(content, canvas_by_index.get(index))
            if is_user and time_annotator is not None:
                # Always the very first thing in the message (ahead of a folded
                # checkpoint block), so strip_message_time only ever needs to
                # look at the start of the content.
                content = time_annotator.annotate(content, sent_at, prior)
            out.append({"role": msg.role.value, "content": content})
        if pending_block:
            out.append({"role": MessageRole.USER.value, "content": pending_block})
        # A canvas write with no assistant reply after it, plus the newest
        # canvas when its own row was compacted away. Fold into the last
        # message so the role sequence stays what the provider already accepts.
        canvas_tail = append_canvas_block(canvas_trailing, canvas_latest)
        if canvas_tail:
            if out:
                out[-1]["content"] = append_canvas_block(out[-1]["content"], canvas_tail)
            else:
                out.append({"role": MessageRole.USER.value, "content": canvas_tail})
        return out

    def active_checkpoint(self) -> tuple[int, Optional[str]]:
        """Return ``(covered_through_index, checkpoint_block)`` for the latest
        conversation checkpoint, or ``(-1, None)`` when there is none."""
        through_index, record = self.active_checkpoint_record()
        if record is None:
            return -1, None
        return through_index, format_checkpoint_block(record["summary"])

    def active_checkpoint_record(self) -> tuple[int, Optional[Dict[str, Any]]]:
        """Return ``(covered_through_index, record)`` for the latest valid
        conversation checkpoint, or ``(-1, None)``.

        A checkpoint names the last message it summarizes by id and by its
        distance back from the checkpoint row (``through_offset``). The id
        holds within a session; a conversation loaded back from the store gets
        fresh message ids, and there the distance -- which neither a rewind
        (it only cuts the tail) nor a saved slice (it only drops the head)
        changes -- finds the same message. A checkpoint that resolves to
        neither is ignored rather than guessed at, so a bad record can only
        ever cost the compaction, never context.
        """
        positions = {msg.id: index for index, msg in enumerate(self.messages)}
        for index in range(len(self.messages) - 1, -1, -1):
            msg = self.messages[index]
            if msg.metadata.get("message_type") != CONTEXT_CHECKPOINT_MESSAGE_TYPE:
                continue
            record = msg.metadata.get(CONTEXT_CHECKPOINT_KEY)
            if not isinstance(record, dict):
                continue
            if record.get("scope", CHECKPOINT_SCOPE_CONVERSATION) != CHECKPOINT_SCOPE_CONVERSATION:
                continue
            summary = record.get("summary")
            if not isinstance(summary, str) or not summary.strip():
                continue
            through_index = None
            through = record.get("through_message_id")
            if through:
                try:
                    through_index = positions.get(UUID(str(through)))
                except ValueError:
                    through_index = None
            offset = record.get("through_offset")
            if through_index is None and isinstance(offset, int) and not isinstance(offset, bool) and offset > 0:
                through_index = index - offset
            if through_index is None or not 0 <= through_index < index:
                continue
            return through_index, record
        return -1, None

    def _fold_citations(self) -> tuple[Optional[str], Optional[int]]:
        """Build the replayed citation line and say which message carries it.

        Returns ``(None, None)`` for a conversation that has never cited
        anything, which is the overwhelmingly common case and must add nothing
        to the prompt.
        """
        seen: Dict[int, str] = {}
        target: Optional[int] = None
        for index in range(len(self.messages) - 1, -1, -1):
            msg = self.messages[index]
            if msg.metadata.get("message_type") in DISPLAY_ONLY_MESSAGE_TYPES:
                continue
            entries = msg.metadata.get(CITATIONS_METADATA_KEY)
            if not entries:
                continue
            if target is None:
                target = index
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                number = entry.get("n")
                label = entry.get("filename") or entry.get("citation") or entry.get("url")
                # Newest wins: an earlier turn cannot rewrite what a number
                # already means, so a number seen higher up is skipped.
                if isinstance(number, int) and label and number not in seen:
                    seen[number] = str(label)
            if len(seen) >= MAX_FOLDED_CITATIONS:
                break
        if not seen or target is None:
            return None, None
        listed = sorted(seen.items())[:MAX_FOLDED_CITATIONS]
        rendered = "; ".join(f"[{number}] {label}" for number, label in listed)
        return (
            f"{_CITATIONS_OPEN}by the number that "
            f"refers to each. Keep citing them by these numbers: {rendered}]",
            target,
        )

    def to_dict(self) -> List[Dict[str, Any]]:
        """Convert to dictionary list."""
        return [msg.to_dict() for msg in self.messages]


@dataclass
class ElicitationRequest:
    """Domain model for an elicitation request from MCP server."""
    elicitation_id: str
    tool_call_id: str
    tool_name: str
    message: str
    response_schema: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for WebSocket transmission."""
        return {
            "type": "elicitation_request",
            "elicitation_id": self.elicitation_id,
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "message": self.message,
            "response_schema": self.response_schema
        }


@dataclass
class ElicitationResponse:
    """Domain model for an elicitation response from user."""
    elicitation_id: str
    action: Literal["accept", "decline", "cancel"]
    data: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        return {
            "elicitation_id": self.elicitation_id,
            "action": self.action,
            "data": self.data
        }
