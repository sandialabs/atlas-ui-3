"""Which files a saved conversation used (issue #1328).

A chat session keeps the files attached to it -- uploaded by the user or
produced by a tool -- in ``session.context["files"]`` (filename -> storage
reference). That map lives only as long as the session. When a turn is saved,
:func:`conversation_file_refs` turns it into durable associations: each file
is linked to the conversation and to the user prompt of the turn that first
saved it, with its storage key, type, size and source. The owner of an
association is the conversation's owner; the file itself stays in the user's
own storage and keeps its own access checks.

Incognito is preserved conservatively: when the session has an incognito
prefix (``start_index > 0``) nothing is associated, because the session's
file map does not say which files were attached while incognito.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

MAX_FILES_PER_SAVE = 500
_SOURCES = frozenset({"user", "tool"})


def _bounded(value: Any, limit: int) -> Optional[str]:
    if not isinstance(value, str) or not value:
        return None
    return value[:limit]


def conversation_file_refs(session: Any, savable_messages: List[Any], start_index: int) -> List[Dict[str, Any]]:
    """The session's files as association rows for the conversation being saved."""
    if start_index > 0:
        return []
    context = getattr(session, "context", None) or {}
    files = context.get("files") if isinstance(context, dict) else None
    if not isinstance(files, dict) or not files:
        return []
    prompt_id: Optional[str] = None
    for message in reversed(savable_messages or []):
        if getattr(getattr(message, "role", None), "value", None) == "user":
            prompt_id = str(message.id)
            break
    refs: List[Dict[str, Any]] = []
    for filename, info in files.items():
        if not isinstance(info, dict):
            continue
        key = _bounded(info.get("key"), 1024)
        name = _bounded(filename, 500)
        if not key or not name:
            # An upload that never finished has no storage key to point at.
            continue
        size = info.get("size")
        source = info.get("source")
        refs.append({
            "filename": name,
            "file_key": key,
            "content_type": _bounded(info.get("content_type"), 255),
            "size_bytes": size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else None,
            "source": source if source in _SOURCES else None,
            "message_id": prompt_id,
        })
        if len(refs) >= MAX_FILES_PER_SAVE:
            break
    return refs
