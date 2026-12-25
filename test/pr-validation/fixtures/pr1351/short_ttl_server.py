"""The real Atlas server, with per-user catalogues expiring after 2 seconds."""
import os

import uvicorn

from atlas.modules.mcp_tools import mcp_user_discovery

mcp_user_discovery._USER_DISCOVERY_TTL_SECONDS = 2.0

uvicorn.run("atlas.main:app", host="127.0.0.1", port=int(os.environ["PORT"]))
