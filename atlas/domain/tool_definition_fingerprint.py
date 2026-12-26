"""Fingerprint of the tool definition a user approved (issue #1310).

"Always allow" is a decision about one definition of a tool. If the server
later describes the tool differently, accepts other arguments, or is replaced
by another server under the same name, that decision no longer covers what
would run. Comparing fingerprints is how the server notices.

A fingerprint covers:

- the server: its configured name, transport, URL, command and working
  directory;
- the tool: its name on that server, description, input schema and
  annotations (a hint that flips from read-only to destructive is a change in
  what the tool claims to do).

Credentials the config keeps in fields of their own (``auth_token``, ``env``,
OAuth settings) are left out, so rotating one does not void an approval. One
written into the URL or the command is part of the server's identity here, and
changing it asks again.

A server that changes what a tool does without changing any of the above
cannot be detected this way.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Mapping, Optional

# Part of every fingerprint. Raise it when the covered fields or the encoding
# change: fingerprints stored by an older version then stop matching, and each
# tool asks once more.
FINGERPRINT_VERSION = "v1"


def server_identity(
    server_name: str, *, transport: str, config: Optional[Mapping[str, Any]] = None
) -> Dict[str, Any]:
    """The configured facts that say which server a tool belongs to."""
    config = config or {}
    return {
        "name": server_name,
        "transport": transport,
        "url": config.get("url") or None,
        "command": config.get("command") or None,
        "cwd": config.get("cwd") or None,
    }


def tool_definition_fingerprint(
    *,
    server: Mapping[str, Any],
    name: str,
    description: Optional[str],
    input_schema: Optional[Mapping[str, Any]],
    annotations: Optional[Mapping[str, Any]] = None,
) -> str:
    """``v1:<sha256>`` over the canonical JSON of a tool's definition.

    Key order never matters; the order inside a list does. A field that is
    absent and one that is empty count as the same.

    Raises:
        TypeError, ValueError: the definition is not plain JSON. The caller
            must then treat the tool as unverified.
    """
    canonical = json.dumps(
        {
            "server": dict(server),
            "name": name,
            "description": description or None,
            "input_schema": input_schema or None,
            "annotations": annotations or None,
        },
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{FINGERPRINT_VERSION}:{digest}"
