"""HTTP MCP server that refuses even ``tools/list`` without an accepted token.

The accepted token is read from GATED_TOKEN_FILE on every request, so the
driver revokes it by emptying the file.
"""
import os
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, TokenVerifier


class FileTokenVerifier(TokenVerifier):
    async def verify_token(self, token: str):
        if token != Path(os.environ["GATED_TOKEN_FILE"]).read_text().strip():
            return None
        return AccessToken(token=token, client_id="validation", scopes=[])


mcp = FastMCP("gated", auth=FileTokenVerifier())


@mcp.tool
def lookup(key: str, seconds: float = 0) -> str:
    """Look up a key."""
    return f"found {key}"


if __name__ == "__main__":
    mcp.run(transport="http", host="127.0.0.1", port=int(os.environ["GATED_PORT"]), show_banner=False)
