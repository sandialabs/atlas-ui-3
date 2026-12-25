from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Protocol
from uuid import UUID

from atlas.domain.messages.models import ConversationHistory
from atlas.interfaces.events import EventPublisher


@dataclass
class AgentContext:
    session_id: UUID
    user_email: Optional[str]
    files: Dict[str, Any]
    history: ConversationHistory
    # Conversation scope used to key persistent MCP sessions. Must mirror the
    # value regular (non-agent) chat passes so stateful MCP servers keep a
    # single reused session across the loop's sequential tool calls. When
    # absent, MCP tool calls fall back to single-use sessions and stateful
    # servers raise session errors. Defaults to None for backward compatibility.
    conversation_id: Optional[str] = None
    # Trusted, server-side compliance level for this turn (the user's active
    # level). Carried so RAG tools enforce compliance as a hard boundary using a
    # value the model cannot influence. None when the feature is disabled or no
    # level is active (meaning no compliance restriction).
    compliance_level: Optional[str] = None
    # Per-turn citation numbering (issue #874). Owned by the caller rather than
    # by the loop: an interrupted or malformed-tool-call turn unwinds out of
    # ``run()``, and the sources the agent already read must still reach the
    # transcript. Typed loosely to keep the domain register out of the loop's
    # import graph.
    citation_register: Optional[Any] = None
    # Whether this turn's transcript stays off the server (incognito or local
    # save mode). Carried so tools that would themselves persist something can
    # honour it -- ``atlas_launch_subagent`` refuses to start a sub-conversation, whose
    # transcript is saved by definition (#925).
    incognito: bool = False
    # Built-in memory for this turn, decided server-side by ChatService from
    # the user's "Use memory" switch, incognito and the compliance level.
    # Memory tools refuse to run unless it is exactly True.
    memory_enabled: bool = False
    # The memory tools this turn offers (after any hook narrowed the list);
    # None means the caller did not record them.
    memory_tools: Optional[List[str]] = None
    # User opted into auto-approve for this turn. The tool gate reads the
    # run record when one is bound; this copy covers a turn that is not a
    # tracked run, so the decision still does not wait on a browser.
    auto_approve_tools: bool = False
    # Context compaction for this run (issue #877): a RunCompactionGuard that
    # keeps the working transcript inside the model's window at step
    # boundaries and recovers from a context-length error. None disables it.
    compaction: Optional[Any] = None
    # Tags user messages with their send time (issue #1275), so a steering
    # message reaches the live model with the same bytes that later turns
    # render for it from history. None means time injection is off.
    time_annotator: Optional[Any] = None


@dataclass
class AgentResult:
    final_answer: str
    steps: int
    metadata: Dict[str, Any]


@dataclass
class AgentEvent:
    type: str
    payload: Dict[str, Any]


AgentEventHandler = Callable[[AgentEvent], Awaitable[None]]


class AgentLoopProtocol(Protocol):
    async def run(
        self,
        *,
        model: str,
        messages: List[Dict[str, Any]],
        context: AgentContext,
        selected_tools: Optional[List[str]],
        data_sources: Optional[List[str]],
        max_steps: int,
        temperature: float,
        event_handler: AgentEventHandler,
        streaming: bool = False,
        event_publisher: Optional[EventPublisher] = None,
        # Optional steering channel (issue #824). When supplied, the loop
        # drains pending user messages from it at each iteration boundary and
        # injects them as normal user turns so the user can steer a running
        # agent without stopping it. ``Any`` avoids importing asyncio at the
        # protocol layer; the concrete type is SteeringChannel.
        steering: Optional[Any] = None,
        # Opt-in (CLI only): re-raise LLM stream failures instead of turning
        # them into a successful answer, so `atlas-chat` exits non-zero.
        raise_on_stream_error: bool = False,
    ) -> AgentResult: ...
