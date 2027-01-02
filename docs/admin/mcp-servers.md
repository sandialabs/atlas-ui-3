# MCP Server Configuration

Last updated: 2026-12-18

The `mcp.json` file defines the MCP (Model Context Protocol) servers that the application can connect to. These servers provide the tools and capabilities available to the LLM.

*   **Location**: The package default is at `atlas/config/mcp.json`. Place your instance-specific configuration in `config/mcp.json`.

## Comprehensive Example

Here is an example of a server configuration that uses all available options.

```json
{
  "MyExampleServer": {
    "enabled": true,
    "description": "A full description of what this server does, which appears in the marketplace.",
    "short_description": "A short description for tooltips.",
    "author": "Your Team Name",
    "help_email": "support@example.com",
    "groups": ["admin", "engineering"],
    "command": ["python", "mcp/MyExampleServer/main.py"],
    "cwd": "backend",
    "env": {
      "API_KEY": "${MY_API_KEY}",
      "DEBUG_MODE": "false",
      "MAX_RETRIES": "3"
    },
    "url": null,
    "transport": "stdio",
    "compliance_level": "Internal",
    "auth_type": "none",
    "require_approval": ["dangerous_tool", "another_risky_tool"],
    "allow_edit": ["dangerous_tool"]
  }
}
```

## Configuration Fields Explained

*   **`enabled`**: (boolean) If `false`, the server is completely disabled and will not be loaded.
*   **`description`**: (string) A detailed description of the server's purpose and capabilities. This is shown to users in the MCP Marketplace.
*   **`short_description`**: (string) A brief, one-line description used for tooltips or other compact UI elements.
*   **`author`**: (string) The name of the team or individual who created the server.
*   **`help_email`**: (string) A contact email for users who need help with the server's tools.
*   **`groups`**: (list of strings) A list of user groups that are allowed to access this server. If a user is not in any of these groups, the server will be hidden from them.
*   **`command`**: (list of strings) For servers using `stdio` transport, this is the command and its arguments used to start the server process.
*   **`cwd`**: (string) The working directory from which to run the `command`.
*   **`env`**: (object) Environment variables to set for `stdio` servers. Keys are variable names, values can be literal strings or use environment variable substitution (e.g., `"${ENV_VAR}"`). This is only applicable to stdio servers and will be ignored for HTTP/SSE servers.
*   **`url`**: (string) For servers using `http` or `sse` transport, this is the URL of the server's endpoint.
*   **`transport`**: (string) The communication protocol to use. Can be `stdio`, `http`, or `sse`. This takes priority over auto-detection.
*   **`auth_token`**: (string) For HTTP/SSE servers, the bearer token used for authentication. Use environment variable substitution (e.g., `"${MCP_SERVER_TOKEN}"`) to avoid storing secrets in config files. Stdio servers ignore this field.
*   **`allowed_data_classifications`**: (list of strings) Every data classification (compliance level) this server is explicitly approved to receive. Its tools are usable only in a conversation whose selected level is in this list, checked on the server for every turn; a server that declares none is unavailable in every classified session. See [Compliance](compliance.md).
*   **`compliance_level`**: (string, deprecated) A single level, read as a one-element `allowed_data_classifications` when that field is not set.
*   **`auth_type`**: (string) The type of per-user authentication required. Options: `none` (default), `api_key`, `jwt`, `bearer`. When set, users must provide their own credentials via the UI.
*   **`auth_header`**: (string) Custom HTTP header name for API key authentication. Defaults to `X-API-Key`. Only used when `auth_type` is `api_key`.
*   **`require_approval`**: (list of strings) A list of tool names (without the server prefix) that will always require user approval before execution.
*   **`allow_edit`**: (list of strings) A list of tool names for which the user is allowed to edit the arguments before approving. (Note: This is a legacy field and may be deprecated; the UI may allow editing for all approval requests).

### Stdio environment isolation

Stdio servers inherit only an allowlisted operating-system environment, not the
backend's complete environment. Backend signing keys, proxy credentials, LLM
keys, and token-encryption keys are not forwarded automatically, even when
`env` is omitted or empty. Atlas retains the Python import path needed by its
bundled servers.

**Migration:** servers that relied on implicit inheritance must declare each
required variable in their `env` block, for example
`"env": {"API_KEY": "${MY_TOOL_API_KEY}"}`. Substitution reads the backend
environment; a missing required variable prevents that server from starting.
Only expose secrets that the particular server needs. This limits accidental
credential exposure, but is not an operating-system sandbox for same-user code.

### Python code execution

The legacy `code-executor` v1 example is no longer offered by the admin catalog.
Its AST denylist and plain subprocess execution are **not a security sandbox**.
Existing installations are not removed automatically: disable v1 in your
`config/mcp.json` and migrate to the `code-executor-v2` example, which uses
Landlock and network namespace isolation. Verify the required Linux sandbox
support on the deployment host before enabling code execution.

## Server Types

The system can connect to different types of MCP servers:
*   **Standard I/O (`stdio`)**: Servers that are started as a subprocess and communicate over `stdin` and `stdout`.
*   **HTTP (`http`)**: Servers that expose a standard HTTP endpoint.
*   **Server-Sent Events (`sse`)**: Servers that stream responses over an HTTP connection.

For a minimal read-only `stdio` example, see the [Docs Search MCP Example](../developer/docs-search-mcp.md), which searches and reads the repository's `docs/` folder.

## Hot Reload Note

After editing `config/mcp.json`, you do **not** need to restart the backend. Admins can:

- Call `POST /admin/mcp/reload` to reload `mcp.json`, reinitialize MCP clients, and rediscover tools/prompts.
- Use `GET /admin/mcp/status` to see which servers are connected or failing.
- Use `POST /admin/mcp/reconnect` (plus the auto-reconnect feature flag) to retry failed servers with exponential backoff. A server that reconnects is re-discovered, and tools it no longer has stop being offered.
- Use `POST /admin/mcp/refresh` with `{"server_name": "<name>"}` to refresh just one server (re-read its config, reconnect, re-discover its tools) without disturbing every other server's connections. The admin panel's server chips each carry a refresh button for this.

## Tools With an Unusable Input Schema

An LLM provider that validates function schemas rejects a whole request when one of its functions has parameters that are not an object schema, so one such tool fails every turn that selects it (issue #727). Atlas therefore leaves a tool out of the inventory when discovery finds that its `inputSchema` cannot describe an object of arguments. Each of these is checked on its own, and a key that is absent or `null` is not judged:

- `type` is set and does not name `object` (for example `{"type": "string"}`),
- `properties` is set and is not an object (for example a list), or
- `required` is set and is not a list of names.

When Atlas sees the listing, the server's other tools are unaffected. Each skipped tool is logged at WARNING with its server and the reason:

```
Skipping tool 'lookup' from MCP server 'docs': inputSchema type is 'string', not 'object'. The tool is left out of the inventory until the server advertises a usable schema for it.
```

The tool does not appear in the tool list, and a conversation that had it selected runs without it; the log line is the only place the reason is recorded. Fix the schema on the server and refresh it (`POST /admin/mcp/refresh`) to bring the tool back. Only the top level of the schema is checked, so a provider can still reject a tool for other reasons, such as a missing `type` or a problem inside `properties`. That request fails with the provider's error, which names the tool when the provider's message does and otherwise lists the tools that were in the request.

**One invalid tool currently hides the whole server.** The MCP Python SDK that Atlas uses (2.x) checks the server's whole tool list against the protocol schema and refuses all of it when one tool is invalid, before Atlas can leave that tool out (reported upstream as [modelcontextprotocol/python-sdk#4149](https://github.com/modelcontextprotocol/python-sdk/issues/4149)). All three cases above are caught this way, so until that changes, such a server shows no tools at all and discovery logs each refused tool's position in the list (counted from 0) and the field at fault. The SDK refuses the list over other invalid tool fields too, such as a missing `name` or an `outputSchema` that is not an object, and the log names those the same way:

```
DEBUG: Invalid tool listing from 'docs': the MCP SDK refused the server's whole tool list because of these tools, by position in the list counted from 0: 0 (inputSchema.type); 1 (inputSchema.properties). Some SDK versions stop at the first invalid tool, so more may follow. None of this server's tools are available until those fields are fixed on the server and it is refreshed (modelcontextprotocol/python-sdk#4149)
```

The same reason is the server's `error` in `GET /admin/mcp/status`. Fixing those fields on the server and refreshing it brings all of its tools back. Newer SDK releases (mcp-types 2.4 and later) stop at the first invalid tool, so if the server stays empty after a refresh, check the log again for the next one.

If the SDK refuses a tool list with a validation error that names no tool position (for example after an SDK change to the error format), discovery logs that the list was refused along with the raw validation error, and, with metrics logging on, writes a `[METRIC]` line `mcp_tool_listing_unmapped_validation_error` with the server name and error count. The metric counts refused discovery attempts, not servers: per-user discovery writes one for each user and attempt. A validation error during the MCP handshake (`initialize`) is not a refused tool list, so it keeps the generic failure message and is not counted.

## MCP Server Authentication

For MCP servers that require authentication, you can configure bearer token authentication using the `auth_token` field.

### Environment Variable Substitution

**Security Best Practice**: Never store API keys or tokens directly in configuration files. Instead, use environment variable substitution:

```json
{
  "my-external-api": {
    "url": "https://api.example.com/mcp",
    "transport": "http",
    "auth_token": "${MCP_EXTERNAL_API_TOKEN}",
    "groups": ["users"]
  }
}
```

Then set the environment variable:
```bash
export MCP_EXTERNAL_API_TOKEN="your-secret-api-key"
```

### How It Works

1. **HTTP/SSE Servers**: The `auth_token` value is passed as a Bearer token in the `Authorization` header when connecting to the MCP server.
2. **Stdio Servers**: The `auth_token` field is ignored since stdio servers don't use HTTP authentication.
3. **Environment Variables**: If the token contains `${VAR_NAME}` pattern, it's replaced with the value of the environment variable `VAR_NAME`.
4. **Error Handling**: If a required environment variable is missing, the server initialization will fail gracefully with a clear error message.

### Security Considerations

- **Recommended**: Use environment variables for all production tokens
- **Alternative**: For development/testing, you can use direct string values (not recommended for production)
- **Never**: Commit tokens to `atlas/config/mcp.json` or any version-controlled files

## Per-User Authentication

For MCP servers where each user needs their own credentials (e.g., external APIs with individual API keys), use per-user authentication instead of server-level `auth_token`.

### Configuration

```json
{
  "external-api": {
    "url": "https://api.example.com/mcp",
    "transport": "http",
    "auth_type": "api_key",
    "auth_header": "X-API-Key",
    "groups": ["users"]
  }
}
```

**Fields:**
- `auth_type`: Required. Set to `api_key`, `jwt`, or `bearer` to enable per-user authentication.
- `auth_header`: Optional. Custom header name for API keys (default: `X-API-Key`). Only used when `auth_type` is `api_key`.

### How It Works

1. Users see a key icon next to servers requiring authentication in the Tools panel
2. Users click the icon and enter their personal API key or token
3. The token is encrypted and stored securely per-user
4. Future tool calls automatically include the user's token

### Token Storage

Tokens are stored encrypted on disk:
- **Location:** Set `MCP_TOKEN_STORAGE_DIR` env var, or defaults to `config/secure/mcp_tokens.enc`
- **Encryption:** Fernet (AES-128-CBC)
- **Key:** Set `MCP_TOKEN_ENCRYPTION_KEY` environment variable (required)

`MCP_TOKEN_ENCRYPTION_KEY` must be set to a stable secret before starting Atlas. The application refuses to start without it, because a generated ephemeral key would make previously encrypted tokens unreadable after every restart.

### Per-User vs Server-Level Auth

| Feature | `auth_token` (Server-level) | `auth_type` (Per-user) |
|---------|----------------------------|------------------------|
| Who provides token | Admin in config | Each user in UI |
| Token storage | Config file | Encrypted per-user |
| Use case | Shared service accounts | Individual API keys |
| Transport support | HTTP/SSE | HTTP/SSE |

See [MCP Server Authentication](./mcp-server-authentication.md) for full details.

## Environment Variables for Stdio Servers

For stdio servers, you can pass custom environment variables to the server process using the `env` field. This is useful for:
- Configuring server behavior without modifying command arguments
- Passing credentials or API keys securely
- Setting runtime configuration options

### Example Configuration

```json
{
  "my-external-tool": {
    "command": ["wrapper-cli", "my.external.tool@latest", "--allow-write"],
    "cwd": "backend",
    "env": {
      "CLOUD_PROFILE": "my-profile-9",
      "CLOUD_REGION": "us-east-7",
      "API_KEY": "${MY_API_KEY}",
      "DEBUG_MODE": "false"
    },
    "groups": ["users"]
  }
}
```

Then set the environment variable before starting Atlas UI:
```bash
export MY_API_KEY="your-secret-api-key"
```

### Environment Variable Features

- **Literal Values**: Environment variables can contain literal string values (e.g., `"CLOUD_REGION": "us-east-7"`)
- **Variable Substitution**: Use `${VAR_NAME}` syntax to reference system environment variables (e.g., `"API_KEY": "${MY_API_KEY}"`)
- **Empty Values**: An empty object `{}` is valid and will set no environment variables
- **Error Handling**: If a referenced environment variable (e.g., `${MY_API_KEY}`) is not set in the system, the server initialization will fail with a clear error message
- **Stdio Only**: The `env` field only applies to stdio servers; it is ignored for HTTP/SSE servers

### Security Best Practices

- Use environment variable substitution for all sensitive values (API keys, passwords, tokens)
- Never store secrets directly in the `env` object values
- Set environment variables via your deployment system (Docker, Kubernetes, systemd, etc.)
- Use different values for development, staging, and production environments

## Access Control with Groups

You can restrict access to MCP servers based on user groups. This is a critical feature for controlling which users can access powerful or sensitive tools. Group checks run at both request time (when tools are listed or selected) and at the single authorization choke point inside `MCPToolManager`, keyed on the authenticated user's identity from the request context. A missing user context, a disabled server, an unreachable authorization service, or membership that does not satisfy the `groups` list will all fail closed and deny access. If a user is not in the required group, the server will be completely invisible to them in the UI, and any attempt to call its functions will be blocked.

The same central policy covers **tools, prompts, and resources**. Prompt text and resource contents are injected into model context, so they are never fetched from a server the requesting user may not use. Prompt and resource operations require an authenticated identity even on a server with no `groups`; when an MCP operation selects a model, the user's per-model `groups` ACL is enforced as well. An active data classification must be declared by the server (`allowed_data_classifications`) before any of the three capabilities can run under that level.

## A Note on the `_atlas_user` Argument

As a security measure, if a tool is designed to accept an `_atlas_user` argument, the Atlas UI backend will **always** overwrite this argument with the authenticated user's identity before calling the tool. Ordinary `username` arguments are left under LLM control. This ensures tools that opt in to Atlas user context run with the correct user and prevents the LLM from impersonating another user through the injected field.


## Advanced MCP Features

### User Elicitation

MCP tools can request structured input from users during tool execution. See the [Elicitation Documentation](../developer/elicitation.md) for details.

### Progress Updates

MCP tools can send real-time progress updates during long-running operations. See the [Progress Updates Documentation](../developer/progress-updates.md) for details.
