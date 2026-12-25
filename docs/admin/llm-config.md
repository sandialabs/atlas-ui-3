# LLM Configuration

Last updated: 2026-11-25

The `llmconfig.yml` file is where you define all the Large Language Models that the application can use. The application uses the `LiteLLM` library, which allows it to connect to a wide variety of LLM providers.

*   **Location**: The package default is at `atlas/config/llmconfig.yml`. Place your instance-specific configuration in `config/llmconfig.yml`.
*   **Model sources**: The `models` section and the `litellm_gateways` section (see [Enterprise LiteLLM Team Gateways](litellm-team-gateways.md)) are the two supported model sources, and either alone is a valid configuration. A deployment may run with an empty `models` section -- or none at all -- when every model is reached through a gateway; a configuration with neither fails validation at startup.

## Comprehensive Example

Here is an example of a model configuration that uses all available options.

```yaml
models:
  MyCustomGPT:
    model_name: openai/gpt-4-turbo-preview
    model_url: https://api.openai.com/v1/chat/completions
    api_key: "${OPENAI_API_KEY}"
    description: "The latest and most capable model from OpenAI."
    max_tokens: 8000
    temperature: 0.7
    extra_headers:
      "x-my-custom-header": "value"
    compliance_level: "External"
    supports_vision: true

  OpenRouterLlama:
    model_name: meta-llama/llama-3-70b-instruct
    model_url: https://openrouter.ai/api/v1
    api_key: "${OPENROUTER_API_KEY}"
    description: "Llama 3 70B via OpenRouter"
    max_tokens: 4096
    temperature: 0.7
    extra_headers:
      "HTTP-Referer": "${OPENROUTER_SITE_URL}"
      "X-Title": "${OPENROUTER_SITE_NAME}"
    compliance_level: "External"
```

**Note**: The second example demonstrates environment variable expansion in `extra_headers`, which is useful for services like OpenRouter that require site identification headers.

## Request Timeouts and Empty Streams

`LLM_REQUEST_TIMEOUT_SECONDS` sets the timeout passed to LiteLLM for every
streaming and non-streaming request (default: **120 seconds**). Override it for
an individual model with `request_timeout_seconds` in `config/llmconfig.yml`:

```yaml
models:
  slow-model:
    model_name: openai/slow-model
    model_url: https://example.org/v1
    request_timeout_seconds: 240
```

Both values must be positive, finite numbers. An omitted or null per-model value
inherits the global setting. The timeout applies to the provider request and
streaming reads, not the entire chat turn; a stream delivering chunks can run
longer, and retries each get a fresh timeout.

A stream that closes without delivering any text or tool calls (including
metadata-only streams) is logged at warning level
with its model and elapsed time, even when metrics logging is disabled. It is
retried using `LLM_MAX_RETRIES` (default: 5 retries after the first attempt) and
`LLM_RETRY_MAX_WAIT_SECONDS` (default: 300 seconds of cumulative backoff).
If the budget is exhausted, the client receives an error instead of an empty
successful response. Tool-only responses are valid, and failures after text
has reached the client are never retried to avoid duplicating partial output.

## Streaming Token Usage Reporting

For a **static model** configured under `models:`, opt in to requesting
provider-reported token usage during streaming completions only when that
endpoint supports OpenAI-compatible `stream_options.include_usage`:

```yaml
models:
  usage-capable-gateway:
    model_name: openai/usage-capable-model
    model_url: https://gateway.example.org/v1
    api_key: "${MODEL_GATEWAY_API_KEY}"
    request_stream_usage: true
```

The default is `false`. When enabled, Atlas asks LiteLLM to send
`stream_options: {include_usage: true}` in both plain and tool-enabled
streaming calls. This does not affect non-streaming requests. Enterprise
LiteLLM gateway models can also opt in through `model_defaults` or an
allowlist model entry; an entry overrides the gateway default.

Some compatible servers return a final usage-only chunk; others may repeat
*cumulative* counts in more than one chunk, or split prompt and completion
counts across chunks. Atlas retains the **maximum observed prompt and
completion counts independently** and records them **once per provider
attempt**, avoiding double counting and preserving available counts for
empty, failed, retried, or interrupted streams. These are best-effort
provider-reported observations, not confirmed billing totals. If an opted-in
endpoint returns no usage metadata, Atlas logs a warning naming the model;
token counts may still be missing. If the provider explicitly rejects
`stream_options.include_usage`, Atlas reports that the
`request_stream_usage` flag is incompatible with that endpoint rather than
suggesting that the user start a new conversation.

For an offline, reproducible check that loads a real `llmconfig.yml` and
sends streaming requests through the LiteLLM HTTP client to a local fake
OpenAI-compatible provider (no paid API or credentials), run:

```bash
python scripts/verify_stream_usage_e2e.py
```

The script verifies both explicit opt-in and the unchanged default-off
behavior at the HTTP request boundary. Check provider compatibility before
enabling the flag in production.

**Usage reports are observability data, not an authorization boundary.**
Do not use these post-response counters to enforce prepaid spending limits,
tenant quotas, or billing. For those purposes the upstream gateway must
authorize and bound requests before dispatch and reconcile charges using
trusted server-side evidence, including error and interrupted-stream cases.

## Environment Variable Expansion in LLM Configs

Similar to MCP server authentication, LLM configurations support environment variable expansion for API keys and header values. This feature provides security and flexibility in managing sensitive credentials.

### Security Best Practice

**Never store API keys directly in configuration files.** Instead, use environment variable substitution:

```yaml
models:
  my-openai-model:
    model_name: openai/gpt-4
    model_url: https://api.openai.com/v1
    api_key: "${OPENAI_API_KEY}"
    extra_headers:
      "X-Custom-Header": "${MY_CUSTOM_HEADER_VALUE}"
```

Then set the environment variables:
```bash
export OPENAI_API_KEY="sk-your-secret-api-key"
export MY_CUSTOM_HEADER_VALUE="your-custom-value"
```

### How It Works

1. **API Key Expansion**: The `api_key` value is processed at runtime. If it contains the `${VAR_NAME}` pattern, it's replaced with the value of the environment variable `VAR_NAME`.
2. **Extra Headers Expansion**: Each value in the `extra_headers` dictionary is also processed for environment variable expansion, allowing you to use dynamic values for headers like `HTTP-Referer` or `X-Title`.
3. **Error Handling**: If a required environment variable is missing, the application will raise a clear error message indicating which variable needs to be set. This prevents silent failures where unexpanded variables might be sent to the API provider.
4. **Literal Values**: You can still use literal string values without environment variables for development or testing purposes (though not recommended for production).

### Common Use Cases

**OpenRouter Configuration:**
```yaml
models:
  openrouter-claude:
    model_name: anthropic/claude-3-opus
    model_url: https://openrouter.ai/api/v1
    api_key: "${OPENROUTER_API_KEY}"
    extra_headers:
      "HTTP-Referer": "${OPENROUTER_SITE_URL}"
      "X-Title": "${OPENROUTER_SITE_NAME}"
```

### Strict OpenRouter provider routing

To restrict an OpenRouter model to operator-approved inference providers, add the optional `openrouter_provider_policy` field:

```yaml
models:
  openrouter-example:
    model_name: moonshotai/kimi-k3.1-pro
    model_url: https://openrouter.ai/api/v1
    api_key: "${OPENROUTER_API_KEY}"
    compliance_level: External
    openrouter_provider_policy:
      only: [digitalocean]
      allow_fallbacks: false
      data_collection: deny
      zdr: true
```

Use provider slugs listed by OpenRouter. The policy requires a nonempty list of distinct provider slugs, the official HTTPS OpenRouter endpoint, no fallback, no data collection, and zero data retention (ZDR). The last three settings default to their restrictive values; permissive values and unknown policy keys are rejected. If no eligible provider is available, the request fails rather than falling back to an unrestricted route.

The policy is sent on ordinary, streaming and tool-enabled requests. Models without a policy retain their existing routing behavior. Provider routing is separate from model data classification: it does not authorize access to otherwise restricted data. ZDR and data-collection requirements are enforced by OpenRouter and its providers, not independently audited by ATLAS.

**Custom LLM Provider with Authentication Headers:**
```yaml
models:
  custom-provider:
    model_name: custom/model-name
    model_url: https://custom-llm.example.com/v1
    api_key: "${CUSTOM_PROVIDER_API_KEY}"
    extra_headers:
      "X-Tenant-ID": "${TENANT_IDENTIFIER}"
      "X-Region": "${DEPLOYMENT_REGION}"
```

### Security Considerations

- **Recommended**: Use environment variables for all production API keys and sensitive header values
- **Alternative**: For development/testing, you can use direct string values (not recommended for production)
- **Never**: Commit API keys to `atlas/config/llmconfig.yml` or any version-controlled files

This environment variable expansion system works identically to the MCP server `auth_token` field, providing consistent behavior across all authentication and configuration mechanisms in the application.

## Team-Scoped Models on an Enterprise LiteLLM Proxy

When models live behind an enterprise LiteLLM proxy organized by team, add a
`litellm_gateways` section instead of listing each model: users pick one of
their LiteLLM teams, then one of that team's models, and every request carries
the team in `x-litellm-team-id`. See
[Enterprise LiteLLM Team Gateways](litellm-team-gateways.md).

## Picker Order and Default Model

Two top-level keys shape the model picker:

```yaml
model_picker_order: gateways_first   # LiteLLM gateways above static models; default models_first
default_model: "gpt-4.1"             # a static model name or <gateway>::<team_id>::<model_id>
```

`default_model` is the model a user with no saved pick starts on; unset, it is
the first static model (the order of `models` in this file). Gateways may also
set `default_team` and `default_model`. See
[Defaults and picker order](litellm-team-gateways.md#defaults-and-picker-order)
for the full resolution order and fallbacks.

## Per-User API Keys (2026-02-08)

Models can be configured to require users to bring their own API keys instead of using system-managed environment variables. This is useful when admins want to provide curated model endpoints but let individual users supply their own credentials.

### Configuration

Add `api_key_source: "user"` to a model definition:

```yaml
models:
  # System-managed key (default behavior)
  gpt-4.1:
    model_name: gpt-4.1
    model_url: https://api.openai.com/v1/chat/completions
    api_key: "${OPENAI_API_KEY}"
    compliance_level: "External"

  # User-managed key (users must bring their own)
  user-openai:
    model_name: gpt-4.1
    model_url: https://api.openai.com/v1/chat/completions
    api_key: ""
    api_key_source: "user"
    description: "OpenAI GPT-4.1 (bring your own key)"
    compliance_level: "External"
```

### How It Works

1. When `api_key_source` is `"user"`, the model appears in the UI with a key icon
2. Users click the key icon to open a modal and paste their API key
3. The key is encrypted and stored per-user using the same `MCPTokenStorage` as MCP server tokens (with `llm:{model_name}` prefix)
4. When the user sends a chat message with that model, the stored key is used for the LLM API call
5. If no key is stored, the model is disabled in the dropdown

### API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/llm/auth/status` | Auth status for all user-key models |
| POST | `/api/llm/auth/{model_name}/token` | Upload API key for a model |
| DELETE | `/api/llm/auth/{model_name}/token` | Remove API key for a model |

### Values for `api_key_source`

- `"system"` (default) - API key resolved from environment variables using `${VAR_NAME}` syntax
- `"user"` - API key provided per-user via the UI, stored encrypted on disk
- `"globus"` - the user's Globus token for `globus_scope`
- `"delegated"` - a short-lived token obtained for the logged-in user on each call; see [Delegated API Keys](#delegated-api-keys)

## Delegated API Keys

A model can be called with a token issued for the logged-in user instead of a
shared key, when its endpoint (for example a LiteLLM proxy behind an
identity-aware gateway) accepts the identity provider's tokens. This is the
same delegation [LiteLLM team gateways](litellm-team-gateways.md#authentication)
use with `auth_type: delegated`, for a model listed under `models:`:

```yaml
models:
  gateway-gpt:
    model_name: openai/gpt-4.1
    model_url: https://llm-gateway.example.gov/v1
    api_key_source: "delegated"
    delegation:
      audience: llm-gateway        # or resource; for Entra On-Behalf-Of, scope alone
      scope: llm-gateway
```

On each call Atlas exchanges the user's OIDC access token for a token for that
audience and scope, through `OIDC_DELEGATION_PROVIDER` (RFC 8693 token exchange
or Entra On-Behalf-Of; `FEATURE_OIDC_DELEGATION_ENABLED` must be on), and sends
it as the API key. Tokens are cached per user, audience and scope until shortly
before they expire. The identity-provider setup is the one described for
gateways: [Entra](litellm-team-gateways.md#authentication) and
[Keycloak](litellm-team-gateways.md#keycloak-rfc-8693-token-exchange).

There is no fallback: with no signed-in user, no OIDC session, delegation turned
off or a failed exchange, the call fails with "Please sign in again" or a
configuration error, and the model is never called with another credential. A
delegated model without `delegation.scope`, `audience` or `resource` is rejected
when the config loads. Calls with no user (background work) can't use a
delegated model.

## Restricting Model Access by Group (2026-07-10)

By default every model is available to every user. To restrict a model to
specific groups, add an optional `groups` list to the model definition. This
uses the same `groups` access-control convention as MCP servers and RAG sources.

```yaml
models:
  # Open to everyone (default) — no `groups` line.
  gpt-4o-mini:
    model_name: gpt-4o-mini
    model_url: https://api.openai.com/v1/chat/completions
    api_key: "${OPENAI_API_KEY}"
    compliance_level: "External"

  # Restricted — only members of `research` or `admin` may see or use it.
  internal-frontier:
    model_name: openai/frontier-internal
    model_url: https://llm.internal.example.com/v1
    api_key: "${INTERNAL_LLM_API_KEY}"
    compliance_level: "Internal"
    groups:
      - research
      - admin
```

### Behavior

- **Omitted / empty `groups`**: unchanged — the model is available to all users
  (fully backward compatible).
- **Non-empty `groups`**: a user may access the model only if they are a member
  of **at least one** listed group. Group membership is resolved through the same
  `is_user_in_group` check used for MCP servers and RAG sources (external
  authorization endpoint in production, mock groups in local debug mode).

### Enforcement

Access is enforced at each of these user-facing entry points that accept a model
name:

1. **Listing** — restricted models are filtered out of the `/api/config` and
   `/api/config/shell` responses for unauthorized users, so they never appear in
   the model dropdown.
2. **Execution** — the chat orchestrator re-checks authorization for the
   requested model on every turn before any LLM call. An unauthorized model
   request is rejected with an authorization error even if the client sends the
   model name directly over the WebSocket.
3. **Auxiliary LLM endpoints** — `POST /api/suggest_followups` (follow-up
   question suggestions) also takes a model name in its request body and rejects
   restricted models with `404` before calling the LLM. `404` (not `403`) so a
   restricted model is indistinguishable from a nonexistent one.
4. **Per-user API keys** — the `/api/llm/auth` endpoints hide restricted models
   and refuse key uploads for them, so a user cannot register a key against a
   model they may not use.

MCP prompts and resources are authorized through the same central policy as
tools (server groups, active data classification, and the per-model ACL when a
model is involved).

## Configuration Fields Explained

*   **`model_name`**: (string) The identifier for the model that will be sent to the LLM provider. For `LiteLLM`, you often need to prefix this with the provider name (e.g., `openai/`, `anthropic/`).
*   **`model_url`**: (string) The API endpoint for the model.
*   **`api_key`**: (string) The API key for authenticating with the model's provider. **Security Best Practice**: Use environment variable substitution with the `${VAR_NAME}` syntax (e.g., `"${OPENAI_API_KEY}"`). The application will automatically expand these variables at runtime, pass the resolved key to LiteLLM for that request, and provide clear error messages if a required variable is not set. ATLAS does not infer or overwrite provider-specific environment variables from model names, so gateways, proxies, and custom aliases should set the key/source explicitly. This works identically to the `auth_token` field in MCP server configurations. You can also use literal API key values for development/testing (not recommended for production).
*   **`description`**: (string) A short description of the model that will be shown to users in the model selection dropdown.
*   **`max_tokens`**: (integer) The maximum number of tokens to generate in a response.
*   **`context_window`**: (integer, optional) The model's context window in tokens, used by the context meter and compaction. Set it for custom endpoints and aliases LiteLLM does not know; otherwise it is looked up in LiteLLM's model catalog. See [Context Tracking and Compaction](context-compaction.md).
*   **`temperature`**: (float) A value between 0.0 and 1.0 that controls the creativity of the model's responses. Higher values are more creative.
*   **`openrouter_provider_policy`**: (optional dictionary) Strict OpenRouter provider allowlist and retention requirements. See [Strict OpenRouter provider routing](#strict-openrouter-provider-routing) above.
*   **`extra_headers`**: (dictionary) A set of custom HTTP headers to include in the request, which is useful for some proxy services or custom providers. **Environment Variable Support**: Header values can also use the `${VAR_NAME}` syntax for environment variable expansion. This is particularly useful for services like OpenRouter that require headers like `HTTP-Referer` and `X-Title`. If an environment variable is missing, the application will raise a clear error message.
*   **`api_key_source`**: (string) Controls where the API key comes from. `"system"` (default) resolves from environment variables. `"user"` requires each user to provide their own key via the UI. See [Per-User API Keys](#per-user-api-keys-2026-02-08) above. `"delegated"` sends a token obtained for the logged-in user; see [Delegated API Keys](#delegated-api-keys).
*   **`delegation`**: (object) For `api_key_source: "delegated"`, and only with it: the `audience`, `resource` and `scope` of the token Atlas obtains for the user. At least one is required.
*   **`pass_user_as_customer_id`**: (boolean, default `false`) When `true`, the logged-in user's identifier is sent as the `x-litellm-customer-id` HTTP header on each request to the model. A [LiteLLM proxy](https://docs.litellm.ai/docs/proxy/customers) uses this header to attribute spend/usage to the end user (customer). See [LiteLLM Customer ID Header](#litellm-customer-id-header) below.
*   **`customer_id_strip_suffix`**: (string, optional) An email-domain suffix (e.g. `"@mydomain.com"`) to strip from the reverse-proxy-provided username before it is sent as the `x-litellm-customer-id` header — turning `user@mydomain.com` into `user`. Only applies when `pass_user_as_customer_id` is `true` and the username actually ends with the suffix (matched case-insensitively); otherwise the value is sent unchanged. See [LiteLLM Customer ID Header](#litellm-customer-id-header) below.
*   **`litellm_tags`**: (string or list of strings, optional) Tags attributed to every request to this model, sent as the comma-separated `x-litellm-tags` header. A [LiteLLM proxy](https://docs.litellm.ai/docs/proxy/request_tags) records them in its spend logs. A single string may itself be comma-separated (e.g. `"atlas,prod"`); a YAML list (`[atlas, prod]`) is equivalent, and a list entry containing commas is split the same way. Values are sent literally — unlike `extra_headers`, `${ENV_VAR}` placeholders are not expanded. Tags must be printable ASCII: a tag with a control character or a non-ASCII character is rejected when `llmconfig.yml` loads, and ATLAS will not start. An unquoted integer is stringified automatically, but quote other YAML scalars (a float like `2026.10`, a boolean like `yes`, or a date) or they are rejected so a silently-changed tag cannot ship. See [LiteLLM Request Tags Header](#litellm-request-tags-header) below.
*   **`supports_vision`**: (boolean, default `false`) When `true`, the model accepts image inputs. Users can upload images in the chat UI, and those images are sent as inline base64 content blocks in the user message rather than being described in the text files manifest. Only raster image formats are supported (PNG, JPEG, GIF, WebP); SVG files are excluded. See [Vision Image Support](#vision-image-support-2026-03-23) below.
*   **`supports_tools`**: (boolean, default `true`) When `false`, tool/function definitions are stripped from requests to this model and the user is warned that tools are unavailable.
*   **`reasoning_effort`**: (string, optional) The reasoning effort sent with every request to this model. One of `none`, `minimal`, `low`, `medium`, `high`, `xhigh` — an invalid value is rejected when the config file is loaded, not on the first chat. Omit the key (the default) for any model without a reasoning control; the request payload is then unchanged. **OpenAI's GPT-5.6 family requires `"none"` for tool calls** on `/v1/chat/completions`. See [Reasoning Effort](#reasoning-effort) below.
*   **`allowed_data_classifications`**: (list of strings) Every data classification (compliance level) this model is explicitly approved to receive, e.g. `[UUR, ITAR]`. The model is usable only in a conversation whose selected level is in this list; a model that declares none is unavailable in every classified session. See [Compliance](compliance.md).
*   **`compliance_level`**: (string, deprecated) A single level, read as a one-element `allowed_data_classifications` when that field is not set.
*   **`groups`**: (list of strings, optional) Access-control groups for this model. When omitted or empty (the default), the model is available to everyone. When set, only users who belong to at least one listed group can see or use the model. Enforced at both the model-listing and chat-execution layers. See [Restricting Model Access by Group](#restricting-model-access-by-group-2026-07-10) above.

## LiteLLM Customer ID Header

When ATLAS talks to a model served through a [LiteLLM proxy](https://docs.litellm.ai/docs/proxy/customers), the proxy can track spend and usage per end user ("customer"). To enable this, set `pass_user_as_customer_id: true` on the model:

```yaml
models:
  litellm-gpt-4o:
    model_url: "https://litellm.internal.example.com/v1"
    model_name: "gpt-4o"
    api_key: "${LITELLM_API_KEY}"
    compliance_level: "Internal"
    supports_tools: true
    pass_user_as_customer_id: true
```

### How It Works

1. On every request for this model, ATLAS adds the `x-litellm-customer-id` header set to the logged-in user's identifier (their email).
2. The LiteLLM proxy reads this header and attributes the request's spend/usage to that customer, upserting the customer record automatically. LiteLLM checks this header first in its customer-resolution priority order.
3. The header is combined with any other values configured in `extra_headers`; it does not replace them.
4. **Explicit `extra_headers` win.** If you set `x-litellm-customer-id` yourself under `extra_headers` (matched case-insensitively), that value is authoritative and ATLAS leaves it untouched — the logged-in user is *not* injected over it. Use this to pin a static customer id for a service account or for testing.
5. For background or system calls that have no associated user, the header is omitted (it is used for tracking, not authentication) — unless a static id is pinned via `extra_headers` as in point 4.

Only enable this for models served through a LiteLLM instance that performs per-customer tracking. Other providers ignore the header, but there is no reason to send it to them.

### Stripping a Domain Suffix

The reverse proxy in front of ATLAS often supplies the username as a full email (`user@mydomain.com`), but you may want the LiteLLM customer id to be just the local part (`user`) — for example when your LiteLLM customer records are keyed by bare usernames. Set `customer_id_strip_suffix` to the domain suffix to remove:

```yaml
models:
  litellm-gpt-4o:
    model_url: "https://litellm.internal.example.com/v1"
    model_name: "gpt-4o"
    api_key: "${LITELLM_API_KEY}"
    compliance_level: "Internal"
    pass_user_as_customer_id: true
    customer_id_strip_suffix: "@mydomain.com"
```

With this config, a request from `alice@mydomain.com` sends `x-litellm-customer-id: alice`.

Behavior notes:

- The suffix is matched case-insensitively (email domains are case-insensitive), so `@mydomain.com` also strips `@MyDomain.COM`.
- If the username does not end with the configured suffix (e.g. a user from a different domain), the full value is sent unchanged.
- Stripping applies only to the auto-injected logged-in user. A static id pinned via `extra_headers` (point 4 above) is never modified.
- Leave `customer_id_strip_suffix` unset to send the full username, which is the default.

## LiteLLM Request Tags Header

When ATLAS talks to a model served through a [LiteLLM proxy](https://docs.litellm.ai/docs/proxy/request_tags), the proxy can group spend and usage by request tag. To attribute every request ATLAS makes to a model, set `litellm_tags` on the model:

```yaml
models:
  litellm-gpt-4o:
    model_url: "https://litellm.internal.example.com/v1"
    model_name: "gpt-4o"
    api_key: "${LITELLM_API_KEY}"
    compliance_level: "Internal"
    supports_tools: true
    litellm_tags:
      - atlas
```

### How It Works

1. On every request for this model, ATLAS adds the `x-litellm-tags` header with the configured tags joined by commas (LiteLLM's header format is a comma-separated string).
2. The LiteLLM proxy records the tags in the `request_tags` field of its spend logs, so a tag like `atlas` lets the operator isolate ATLAS traffic from other clients of the same proxy.
3. The header is combined with the values configured in `extra_headers`; it does not replace them.
4. **Explicit `extra_headers` win.** If you set `x-litellm-tags` yourself under `extra_headers` (matched case-insensitively), that value is authoritative and ATLAS leaves it untouched.
5. Multiple tags may be given as a YAML list (`[atlas, prod]`) or as one comma-separated string (`"atlas,prod"`); both send `x-litellm-tags: atlas,prod`. A list entry containing commas (`["atlas,prod"]`) is split the same way, so it also sends two tags.
6. Tag values are sent literally: `${ENV_VAR}` placeholders are **not** expanded (unlike `extra_headers`). Tags must be printable ASCII; an unquoted integer is stringified, but quote any other YAML scalar (a float, `yes`/`no`, a date) because those are rejected when `llmconfig.yml` loads, so ATLAS will not start rather than fail on the first request.

Only enable this for models served through a LiteLLM instance that records request tags. Other providers ignore the header, but there is no reason to send it to them.

## Reasoning Effort

Reasoning models expose a knob for how much hidden reasoning to spend before answering. Set it per model with `reasoning_effort`; the value is sent on every request to that model, on all four call paths (plain, tool-carrying, and both streaming variants), because they all build their kwargs in `LiteLLMCaller._get_model_kwargs`.

```yaml
models:
  gpt-5.6-luna:
    model_url: "https://api.openai.com/v1/chat/completions"
    model_name: "gpt-5.6-luna"
    api_key: "${OPENAI_API_KEY}"
    compliance_level: "External"
    supports_tools: true
    reasoning_effort: "none"
```

Accepted values are `none`, `minimal`, `low`, `medium`, `high` and `xhigh` — the set LiteLLM will carry on a chat/completions request. A value outside that set (a typo like `meduim`, or an unquoted `None`, which YAML reads as the *string* `"None"`) raises a configuration error when ATLAS loads `llmconfig.yml`; it is not swallowed by the loader's empty-model fallback. The raised `ConfigurationError` names the offending field and the configuration search paths, rather than the problem surfacing as a provider `400` during someone's chat. Configuration values are not echoed back except for the specific scalar that failed, so a bad entry cannot spill `api_key` or `extra_headers` into logs. The failure is remembered for the life of the process: once `llmconfig.yml` is rejected, every later read raises the same error, so **correct the file and restart** — an in-process retry will report the original problem. Surrounding whitespace is trimmed and a blank value is treated as unset.

Omitting the key is the default and the right choice for every model without a reasoning control (GPT-4.1, GPT-4o, the Anthropic, Gemini, Groq and OpenRouter entries): the key is left out of the payload entirely, so nothing about those requests changes.

### GPT-5.6 requires `"none"` for tool calls

OpenAI's GPT-5.6 models (`gpt-5.6-luna`, `gpt-5.6-sol`, `gpt-5.6-terra`) reject **every** tool-carrying request on `/v1/chat/completions` unless reasoning effort is explicitly `"none"`:

```
Function tools with reasoning_effort are not supported for gpt-5.6-luna in
/v1/chat/completions. To use function tools, use /v1/responses or set
reasoning_effort to 'none'.
```

So a GPT-5.6 entry with `supports_tools: true` and no `reasoning_effort` is unusable in agent mode: the request is rejected before any generation. The same setting also makes these models accept the non-default `temperature` ATLAS always sends, which they otherwise reject on its own. Adding `reasoning_effort: "none"` turns reasoning off for that model — a deliberate trade, and worth saying so in the model's `model_card`, since users pick models from that text.

The alternative the error text offers, routing tool calls to `/v1/responses`, is not a drop-in for ATLAS today: that endpoint rejects the unconditional `temperature` these callers send.

### Reasoning round-trip within a tool-using turn

Some reasoning models, or the providers serving them, require the reasoning the model produced alongside a tool call to be sent back on the next request of the same turn. Without it they reject the follow-up call after the tool runs:

```
The assistant turn at messages[2] is missing its reasoning. ... Send it back in
'reasoning_content', or set allow_missing_thinking=true to skip this check.
```

ATLAS handles this automatically for every model; there is nothing to configure (issue #1230). When an LLM response carries reasoning, on the streaming or the non-streaming path, ATLAS attaches it to the assistant tool-call message it adds to the request for the rest of that turn, in agent mode and in standard tools mode. Three shapes are carried back unchanged: `reasoning_content` (plain reasoning text, which LiteLLM also uses for providers that return `reasoning`), OpenRouter's `reasoning_details`, and LiteLLM's signed `thinking_blocks` (Anthropic extended thinking, Gemini thought signatures). A model that returns no reasoning gets exactly the request it got before.

The reasoning is model-internal working state and stays inside the turn. It is not saved to conversation history, not shown in the UI, not written to logs, diagnostics or telemetry spans, and stripped from fine-tune capture. `PreLlmCall` hooks receive the messages without it, since a hook may forward its envelope to an external policy service; when a hook rewrites the messages, ATLAS puts each tool-call message's reasoning back, matched by tool-call id, so the rewrite does not bring back the provider's 400. Later turns do not need it: an earlier turn's tool-call messages are display-only history rows that are never replayed to the model, so every request a later turn sends contains only the assistant tool-call messages of that turn.

## Vision Image Support (2026-03-23)

Models that support image/vision input can be configured with `supports_vision: true`. When enabled:

1. The chat UI shows image upload controls when the model is selected
2. Uploaded images (PNG, JPEG, GIF, WebP) are sent as inline base64 content blocks in the user message
3. Non-image files continue to appear in the text files manifest as before
4. SVG files are always excluded from vision embedding (treated as text)

### Example

```yaml
models:
  gpt-4o:
    model_name: gpt-4o
    model_url: https://api.openai.com/v1/chat/completions
    api_key: "${OPENAI_API_KEY}"
    compliance_level: "External"
    supports_vision: true

  # Text-only model — no supports_vision needed (defaults to false)
  gpt-3.5-turbo:
    model_name: gpt-3.5-turbo
    model_url: https://api.openai.com/v1/chat/completions
    api_key: "${OPENAI_API_KEY}"
    compliance_level: "External"
```

### Limits

- **Max image size**: 20 MB per image
- **Max images per message**: 10

Images exceeding these limits fall back to the standard text files manifest.

### Demo

Below is a screenshot of a vision-capable model (`groq-llama-vision`) describing an uploaded image. The image thumbnail appears in the "Uploaded Files" area with a vision indicator icon, and the model responds with a detailed description.

![Vision image demo](vision-image-demo.png)

### Which Models Support Vision?

Common vision-capable models include GPT-4o, GPT-4.1, Claude Sonnet/Haiku, and Gemini. Check your provider's documentation to confirm vision support before enabling this flag.
