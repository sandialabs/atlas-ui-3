"""Agent Card projection."""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from atlas.routes.a2a_protocol import ACCEPTED_INPUT_MODES, PROTOCOL_VERSION


def agent_card(endpoint: str, version: str, *, allow_http: bool = False,
               name: str = "ATLAS", push: bool = False) -> dict[str, Any]:
    """Build the card from an explicitly configured endpoint URL.

    HTTPS is required unless the operator allows plain HTTP for an internal
    network (``A2A_ALLOW_HTTP_URL``).
    """
    url = urlsplit(endpoint)
    schemes = ("https", "http") if allow_http else ("https",)
    if (url.scheme not in schemes or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment):
        raise ValueError("A configured HTTPS endpoint is required")
    return {
        "name": name,
        "description": (
            "ATLAS agent runs over A2A. Each authenticated peer runs text tasks as "
            "its operator-assigned ATLAS user, in a fixed workspace and model, and "
            "receives the final reply as a text artifact."
        ),
        "version": version,
        "supportedInterfaces": [{
            "url": endpoint, "protocolBinding": "JSONRPC",
            "protocolVersion": PROTOCOL_VERSION,
        }],
        "capabilities": {"streaming": True, "pushNotifications": push,
                         "extendedAgentCard": False},
        "defaultInputModes": list(ACCEPTED_INPUT_MODES),
        "defaultOutputModes": ["text/plain"],
        "securitySchemes": {"peerBearer": {
            "httpAuthSecurityScheme": {"scheme": "Bearer"},
        }},
        "securityRequirements": [{"schemes": {"peerBearer": {"list": []}}}],
        # Pre-1.0 form of the same requirement: clients that predate
        # securityRequirements (for example Hermes' a2a_discover) read this
        # field to tell whether the agent needs credentials.
        "security": [{"peerBearer": []}],
        "skills": [{
            "id": "atlas-agent-run", "name": "ATLAS agent run",
            "description": (
                "Run a plain-text task as an ATLAS agent and return its final reply. "
                "Send a later message with the same contextId to continue the "
                "conversation. Tasks can be polled with GetTask and cancelled."
            ),
            "tags": ["agent", "atlas"],
        }],
    }
