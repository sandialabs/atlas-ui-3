"""URL prefix of the service-facing agent-runs API, and the A2A endpoint paths.

Lives in core so the middleware can recognize these paths without importing
the routes layer (and, through it, the whole run-launch stack).
"""

AGENT_RUNS_PREFIX = "/api/agent-runs"


def is_agent_runs_path(path: str) -> bool:
    return path == AGENT_RUNS_PREFIX or path.startswith(AGENT_RUNS_PREFIX + "/")


# Inbound A2A (atlas/routes/a2a_routes.py): authenticated only by per-peer
# bearer tokens checked in the route; the Agent Card is public by design.
A2A_RPC_PATH = "/a2a"
A2A_CARD_PATH = "/.well-known/agent-card.json"


def is_a2a_path(path: str) -> bool:
    return path in (A2A_RPC_PATH, A2A_CARD_PATH)
