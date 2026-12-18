"""Schemas for the built-in memory tools (``atlas_memory_*``).

Pure data, no imports from the chat layer, so ``atlas_server`` can merge these
into the built-in registry without an import cycle.

The tools are never picked one by one: a single "Use memory" switch adds all of
them to a turn server-side, and when it is off they are removed from what the
model sees and refused at execution. No schema carries a user or level
parameter; both come from the authenticated session.
"""

from typing import Any, Dict

MEMORY_SEARCH_TOOL_NAME = "atlas_memory_search"
MEMORY_READ_TOOL_NAME = "atlas_memory_read"
MEMORY_WRITE_TOOL_NAME = "atlas_memory_write"
MEMORY_EDIT_TOOL_NAME = "atlas_memory_edit"
MEMORY_APPEND_TOOL_NAME = "atlas_memory_append"
MEMORY_INVALIDATE_TOOL_NAME = "atlas_memory_invalidate"
MEMORY_LIST_TOPICS_TOOL_NAME = "atlas_memory_list_topics"
MEMORY_SUGGEST_TOPICS_TOOL_NAME = "atlas_memory_suggest_topics"
MEMORY_CREATE_TOPIC_TOOL_NAME = "atlas_memory_create_topic"

MEMORY_READ_TOOL_NAMES = (
    MEMORY_SEARCH_TOOL_NAME,
    MEMORY_READ_TOOL_NAME,
    MEMORY_LIST_TOPICS_TOOL_NAME,
    MEMORY_SUGGEST_TOPICS_TOOL_NAME,
)

MEMORY_TOOL_NAMES = MEMORY_READ_TOOL_NAMES + (
    MEMORY_WRITE_TOOL_NAME,
    MEMORY_EDIT_TOOL_NAME,
    MEMORY_APPEND_TOOL_NAME,
    MEMORY_INVALIDATE_TOOL_NAME,
    MEMORY_CREATE_TOPIC_TOOL_NAME,
)

_TOPICS = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Topic names (at least 2 distinct existing topics).",
}


def _schema(name: str, description: str, properties: Dict[str, Any], required=()) -> Dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": list(required),
            },
        },
    }


MEMORY_TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {
    MEMORY_SEARCH_TOOL_NAME: _schema(
        MEMORY_SEARCH_TOOL_NAME,
        "Search the user's durable memory. Ranks the one-sentence summaries and topic names; "
        "1-3 distinctive words work better than a full sentence. Returns ids, summaries and "
        "topics; call atlas_memory_read for the full body.",
        {
            "query": {"type": "string", "description": "Words or a \"quoted phrase\" to look for. Omit to list recent memories."},
            "topics": {"type": "array", "items": {"type": "string"}, "description": "Only memories in any of these topics."},
            "scope": {"type": "string", "enum": ["summary", "full"], "description": "'full' also matches the body; use it only when summary search found nothing."},
            "include_expired": {"type": "boolean", "description": "Also return memories whose expiry has passed."},
            "include_invalidated": {"type": "boolean", "description": "Also return retired (invalidated) memories."},
            "limit": {"type": "integer", "description": "Maximum results (default 20)."},
        },
    ),
    MEMORY_READ_TOOL_NAME: _schema(
        MEMORY_READ_TOOL_NAME,
        "Read one memory in full: summary, body, topics, status, expiry, and optionally its revision history.",
        {
            "memory_id": {"type": "string", "description": "The memory id from a search result."},
            "include_history": {"type": "boolean", "description": "Include the revision log."},
        },
        required=("memory_id",),
    ),
    MEMORY_WRITE_TOOL_NAME: _schema(
        MEMORY_WRITE_TOOL_NAME,
        "Save one durable fact. Search first to avoid duplicates. The summary is exactly one "
        "sentence (15-240 characters) stating the fact; the body holds detail, evidence and "
        "caveats. File it under at least two existing topics. Never save secrets or transient task state.",
        {
            "summary": {"type": "string", "description": "One sentence stating the fact."},
            "body": {"type": "string", "description": "Markdown detail: context, evidence, caveats, where it came from."},
            "topics": _TOPICS,
            "expires_at": {"type": "string", "description": "Optional expiry for facts that go stale: ISO date or 30d, 6m, 1y. Omit for durable facts."},
            "confidence": {"type": "string", "enum": ["observed", "stated", "inferred"], "description": "How the fact is known (default 'stated')."},
        },
        required=("summary", "body", "topics"),
    ),
    MEMORY_EDIT_TOOL_NAME: _schema(
        MEMORY_EDIT_TOOL_NAME,
        "Change a memory when the fact is the same but details changed: exact-string body "
        "replacement (old/new) and/or a new summary, expiry or topics. When the fact itself "
        "changed, write a new memory and invalidate the old one instead.",
        {
            "memory_id": {"type": "string"},
            "old": {"type": "string", "description": "Exact text in the body to replace."},
            "new": {"type": "string", "description": "Replacement text."},
            "replace_all": {"type": "boolean", "description": "Replace every occurrence of old."},
            "summary": {"type": "string", "description": "New one-sentence summary."},
            "expires_at": {"type": "string", "description": "New expiry, or 'never' to remove it."},
            "add_topics": {"type": "array", "items": {"type": "string"}},
            "remove_topics": {"type": "array", "items": {"type": "string"}},
            "note": {"type": "string", "description": "Why the change was made."},
        },
        required=("memory_id",),
    ),
    MEMORY_APPEND_TOOL_NAME: _schema(
        MEMORY_APPEND_TOOL_NAME,
        "Add what you learned about the same fact to the end of a memory's body. Can only "
        "extend the expiry, never shorten it.",
        {
            "memory_id": {"type": "string"},
            "text": {"type": "string", "description": "Markdown to append."},
            "extend_expiry_to": {"type": "string", "description": "Optional later expiry, or 'never'."},
        },
        required=("memory_id", "text"),
    ),
    MEMORY_INVALIDATE_TOOL_NAME: _schema(
        MEMORY_INVALIDATE_TOOL_NAME,
        "Retire a memory that is wrong or replaced, with a reason. Optionally name the memory "
        "that supersedes it. Retired memories are kept for history but no longer returned by search.",
        {
            "memory_id": {"type": "string"},
            "reason": {"type": "string", "description": "Why it is retired (at least 10 characters)."},
            "superseded_by": {"type": "string", "description": "Optional id of the memory that replaces it."},
        },
        required=("memory_id", "reason"),
    ),
    MEMORY_LIST_TOPICS_TOOL_NAME: _schema(
        MEMORY_LIST_TOPICS_TOOL_NAME,
        "List the user's topics with memory counts. Every memory is filed under at least two of these.",
        {"query": {"type": "string", "description": "Optional filter on name or description."}},
    ),
    MEMORY_SUGGEST_TOPICS_TOOL_NAME: _schema(
        MEMORY_SUGGEST_TOPICS_TOOL_NAME,
        "Suggest existing topics that fit the text of a memory you are about to write. Call "
        "this before creating a topic.",
        {
            "text": {"type": "string", "description": "The summary or description you are about to file."},
            "limit": {"type": "integer"},
        },
        required=("text",),
    ),
    MEMORY_CREATE_TOPIC_TOOL_NAME: _schema(
        MEMORY_CREATE_TOPIC_TOOL_NAME,
        "Create a topic only when no existing topic fits. Name: lowercase words joined by "
        "hyphens, a general noun (what memories are about). Near-duplicates of existing topics "
        "are refused unless the justification names each of them and says what belongs here but not there.",
        {
            "name": {"type": "string", "description": "Slug, e.g. 'deployment-notes'."},
            "description": {"type": "string", "description": "What belongs in this topic (10-300 characters)."},
            "justification": {"type": "string", "description": "Why no existing topic fits (at least 20 characters)."},
        },
        required=("name", "description", "justification"),
    ),
}
