# Enterprise LiteLLM Team Gateways

Last updated: 2026-11-20

Some deployments reach their models through an enterprise
[LiteLLM proxy](https://docs.litellm.ai/docs/simple_proxy) where access and
spend are organized by **team** (project). A user may belong to many teams, and
each team may call a different set of models. For such a proxy, Atlas does not
list models in `llmconfig.yml`. Instead the user:

1. picks one of **their LiteLLM teams**, then
2. picks one of the **models that team may call**,

and every LLM request for that model carries the team in the
`x-litellm-team-id` header so LiteLLM routes and charges it to that team.

LiteLLM only acts on that header in its JWT/OIDC auth mode, which is an
Enterprise feature. Against OSS LiteLLM, see
[Enterprise vs. OSS LiteLLM](#enterprise-vs-oss-litellm) before deploying.

A gateway may be the deployment's **sole model source**: `llmconfig.yml`
validates, Atlas starts, and the model picker offers the gateway even when
there is no `models` section at all. A configuration with neither a `models`
entry nor a gateway still fails validation. A gateway that is configured but
unreachable (or rejects the credentials) is a discovery-time failure reported
by the model picker and chat errors -- not a configuration-validation error.

Sub-conversation launches (`atlas_discover_subagent_options`,
`atlas_launch_subagent` and the agent-runs REST API) offer gateway models too
(issue #1227): discovery lists every model of every team the gateway reports for
the user, as `<gateway>::<team_id>::<model_id>` names, the same set the model
picker offers. A gateway that is unreachable or refuses the user's credential is
skipped (logged as a warning) so the other models stay launchable.

## Configuration

Add a `litellm_gateways` section next to `models` in `config/llmconfig.yml`.
Each key is a short gateway name.

```yaml
models:
  gpt-4.1:
    model_url: "https://api.openai.com/v1/chat/completions"
    model_name: "gpt-4.1"
    api_key: "${OPENAI_API_KEY}"

litellm_gateways:
  enterprise:
    display_name: "Enterprise LiteLLM"
    description: "Project-billed models on the enterprise LiteLLM proxy"
    base_url: "${ENTERPRISE_LITELLM_URL}"      # e.g. https://litellm.example.gov/
    auth_type: "delegated"                     # or "system"
    delegation:
      scope: "https://litellm.example.gov/user_impersonation"
    groups: ["staff"]                          # optional; empty = everyone
    compliance_level: "Internal"               # optional; default for every model
    models:                                    # optional allowlist; omit = every team model
      gpt-4.1:
        compliance_level: "SOC2"               # overrides the gateway's level
        supports_vision: true                  # overrides model_defaults for this model
      claude-sonnet: {}                        # allowed; inherits "Internal" and model_defaults
    model_defaults:                            # applied to every team model
      max_tokens: 4096
      supports_tools: true
      supports_vision: false
```

| Field | Default | Meaning |
|---|---|---|
| `base_url` | required | LiteLLM proxy root. `${ENV_VAR}` is expanded. |
| `display_name`, `description` | gateway name | Shown in the model picker. |
| `auth_type` | `system` | How Atlas authenticates to LiteLLM (see below). |
| `api_key` | required for `system` | Service key for `auth_type: system` (`${ENV_VAR}` expanded). Required so LiteLLM's SDK never falls back to the server's own provider key. |
| `delegation.scope` / `audience` / `resource` | - | Target of the delegated token for `auth_type: delegated`. One is required. |
| `user_id_source` | `email` for `system`, `token_claim` for `delegated` | How the LiteLLM `user_id` for `/team/list` is derived. |
| `user_id_claim` | `oid` | Claim read from the delegated token when `user_id_source: token_claim`. Entra puts the user's object id in `oid`. |
| `user_id_strip_suffix` | - | With `user_id_source: email`, strip this suffix (e.g. `@example.gov`) from the Atlas user. |
| `team_header` | `x-litellm-team-id` | Header that carries the selected team on chat requests. |
| `team_list_path` | `team/list` | Team listing endpoint, called with `?user_id=`. |
| `models_path` | `models` | Model listing endpoint, called with `?team_id=`. |
| `discovery_timeout_seconds` | `30` | Timeout for team and model listing. |
| `discovery_cache_seconds` | `300` | How long a user's team and model lists are cached. A forced refresh (`?refresh=true`, or a cache miss on a team) is only honored once the cached list is 10 seconds old. |
| `groups` | `[]` | Atlas groups allowed to use the gateway, as for a model's `groups`. |
| `allowed_data_classifications` | - | Data classifications every model reached through the gateway is approved for, unless a `models` entry sets its own. See [Compliance](compliance.md). |
| `compliance_level` | - | Deprecated single level; read as `[compliance_level]` when `allowed_data_classifications` is unset. |
| `models` | `{}` (all) | Admin allowlist of LiteLLM model ids. When set, only these models are offered and callable through the gateway (see [Limiting the models](#limiting-the-models)). Each entry may set `allowed_data_classifications` or `compliance_level`, and any field `model_defaults` may, for that model (see [Per-model settings](#per-model-settings)). A plain list (`models: [gpt-4.1, claude-sonnet]`) allows models without per-model settings. |
| `extra_headers` | - | Static headers sent on every chat request. |
| `model_defaults` | `{}` | Any [model field](llm-config.md#configuration-fields-explained) except the identity and access fields (`model_name`, `model_url`, `api_key`, `api_key_source`, `globus_scope`, `groups`, `compliance_level`, `allowed_data_classifications`, `extra_headers`, `delegation`). Validated when the file loads: one of those, an unknown field or a bad value is refused. |
| `default_team` | - | LiteLLM team id preselected in the picker; with `default_model`, the team a new session starts in (see [Defaults and picker order](#defaults-and-picker-order)). |
| `default_model` | - | LiteLLM model id a new session starts on in `default_team`. Requires `default_team`. |

A gateway name must not contain `::`, and no model in the top-level `models`
may start with `<gateway>::`.

### Limiting the models

By default a gateway offers every model a user's team lists. To limit a gateway
to named models and give each its own compliance level, list them under the
gateway's `models`, keyed by the LiteLLM model id (the `id` that
`/models?team_id=` returns):

```yaml
litellm_gateways:
  enterprise:
    compliance_level: "Internal"
    models:
      gpt-4.1:
        compliance_level: "SOC2"
      claude-sonnet: {}
```

- **The allowlist narrows, it never grants.** A model appears for a team only if
  the team lists it *and* it is in `models`. With the example, a team whose
  LiteLLM models are `gpt-4.1` and `llama-3.3-70b` sees only `gpt-4.1`.
- **It is enforced on the server, not just hidden.** A model key naming a model
  outside the allowlist is an unknown model everywhere (chat, `atlas-chat
  --model`, saved conversations), so no request for it reaches LiteLLM. A
  call with such a key, such as a saved selection whose model has since been
  removed from the list, fails with "The selected model is no longer available
  on this LiteLLM gateway".
- **Compliance.** Each model's classifications are, most specific first, its
  entry's `allowed_data_classifications`, its entry's `compliance_level`, the
  gateway's `allowed_data_classifications`, then the gateway's
  `compliance_level`. Levels are validated like any other
  model's. An unknown level (a typo such as `SOC-2`) leaves that model
  unleveled, as it would for a static model. It does not inherit the gateway's level. The level drives the server-side compliance checks. It also drives
  the model picker: a gateway and all of its models stay listed at every
  security level, and models the selected level does not permit are shown
  disabled with "Unavailable at the selected security level." (issue #1333).
- Removing a model from the list takes effect when the new configuration is
  loaded.

### Per-model settings

`model_defaults` applies to every model a gateway offers. Models differ, though:
under one team, one model may take tools and images, another tools only, another
neither. An allowlist entry may set any field `model_defaults` may, and it
overrides the default for that model:

```yaml
litellm_gateways:
  enterprise:
    model_defaults:                  # every model, unless its entry says otherwise
      supports_tools: false
      max_tokens: 4096
    models:
      llama-3.3-70b: {}              # the defaults: no tools
      gpt-4.1-mini:
        supports_tools: true         # tools only
      claude-sonnet:
        compliance_level: "Internal"
        supports_tools: true         # tools, images and PDFs
        supports_vision: true
        supports_pdf: true
        max_tokens: 8192
```

- **Where it applies:** the model's configuration on the server (tool use,
  attachments, `max_tokens` and the rest), the picker's per-model tool and vision
  icons, and the chat's file and tool controls for a selected model.
- **Merged field by field, shallowly:** a field the entry sets replaces the
  default's value whole, and every field it doesn't set keeps the default. The
  merge never reaches inside a field's value.
- **Validated when the file loads,** like `model_defaults`: the identity and
  access fields (those listed under `model_defaults` above) are refused, as is
  an unknown field or a bad value.
- **Models not in `models`:** with no allowlist, every model gets
  `model_defaults`; to give models their own settings, list them.

### Defaults and picker order

Three optional `llmconfig.yml` keys decide where the gateways sit in the model
picker and which model a user starts on. All three live in `llmconfig.yml`;
there is no `.env` setting for them.

```yaml
# Top level, next to `models` and `litellm_gateways`.
model_picker_order: gateways_first   # or models_first (the default)
default_model: "enterprise::team-alpha-7f3a::gpt-4.1"   # optional

litellm_gateways:
  enterprise:
    base_url: "${ENTERPRISE_LITELLM_URL}"
    auth_type: "delegated"
    delegation:
      scope: "https://litellm.example.gov/user_impersonation"
    default_team: "team-alpha-7f3a"  # preselected in the team dropdown
    default_model: "gpt-4.1"         # with default_team: the model a new session starts on
```

| Key | Where | Default | Meaning |
|---|---|---|---|
| `model_picker_order` | top level | `models_first` | `gateways_first` puts every gateway's team picker above the static models in the dropdown. Gateways keep their file order. |
| `default_model` | top level | - | The model a user with no saved pick starts on: a static model name, or a gateway model key `<gateway>::<team_id>::<model_id>`. |
| `default_team` | gateway | - | LiteLLM team id preselected in this gateway's team dropdown when the user has not picked a team on it yet. |
| `default_model` | gateway | - | LiteLLM model id (the `id` from `/models?team_id=`) a new session starts on in `default_team`. Requires `default_team`, and must be in the gateway's `models` allowlist when one is set. Marked "default" in the team's model list. |

**Which model a user starts on.** A model the user picked themselves always
wins while the configuration still offers it. A model Atlas chose for them (a
default or a fallback) is not treated as their pick: it is re-resolved on every
load, so a changed default -- or a team default whose check failed last time --
still reaches users who never chose a model. Without a pick of their own, Atlas
tries in order:

1. the top-level `default_model`;
2. each gateway's `default_team` + `default_model`, in file order;
3. the first static model the user may use.

A static candidate is used when the user's groups allow it. A gateway candidate
is used only when the user may use the gateway (`groups`), the gateway lists
`default_team` for the user, and that team offers the model -- the same checks
every chat turn makes. A user outside the default team, or a gateway that is
unreachable, falls through to the next candidate, so nobody is started on a
model they cannot call. A gateway-only deployment where no default fits the
user leaves the choice to them, as before.

The same order applies to `atlas-chat` / `AtlasClient.chat()` when no model is
named, resolved for the CLI identity (`TEST_USER`). `atlas-chat
--list-models` prints the configured defaults.

**Validation.** Each key is checked when the file loads: an unknown
`model_picker_order`, a top-level `default_model` that names neither a static
model nor a key on a configured gateway (and its allowlist), a gateway
`default_model` without `default_team` or outside the allowlist, and a
`default_team` containing `::` all fail validation. Whether the user is in the
team is a per-user, runtime check, not a load-time one.

**Visibility.** `default_team_id` / `default_model_id` in a gateway summary,
and a gateway-key `default_model` in `/api/config`, are the configured values.
They are sent to every user the gateway's `groups` allow, whether or not the
user is in that team, so they are not access-controlled: do not put anything
in them you would not show those users. They grant nothing -- team membership
is checked on every team listing, model listing and chat call, and
`GET /api/llm/default-model` only returns a team model to a member.

**Validation (whitespace).** Surrounding whitespace in `default_team` and
`default_model` is stripped at load; a blank value is refused.

**Observability.** A gateway default the user cannot use is skipped with an
INFO log (an unreachable gateway or a non-member); a team that is listed but
does not offer the configured model logs a WARNING naming the default, which
usually means a typo or a model removed from the team. Gateway defaults are
checked concurrently, so several gateways do not add up their discovery
timeouts, and the UI shows the static default at once and switches to the team
default when the check confirms it.

**Team preselection.** The team dropdown first shows the team of the selected
model, then the last team the user picked on that gateway (remembered in their
browser), then `default_team` -- each only while the gateway still lists it for
the user. `default_team` alone (without `default_model`) only preselects the
team; it does not start anyone on a model.

### Authentication

**`auth_type: delegated`** (recommended for enterprise LiteLLM). Atlas exchanges
the user's OIDC login token for a LiteLLM-scoped token using the existing
[delegation layer](oidc-authentication.md), so LiteLLM sees the real user and
enforces their team membership itself. For Microsoft Entra ID this is the
On-Behalf-Of flow:

```bash
FEATURE_OIDC_AUTH_ENABLED=true
FEATURE_OIDC_DELEGATION_ENABLED=true
OIDC_DELEGATION_PROVIDER=entra_obo
```

The login must request the Atlas API scope (for example
`api://<atlas-client-id>/user_impersonation`), not only Microsoft Graph scopes:
a Graph token cannot be exchanged. Common Entra OBO failures:

- `AADSTS50105` - the user is not assigned to the LiteLLM enterprise application.
- `AADSTS65001` - consent is missing for Atlas to call the LiteLLM scope.
- `AADSTS50013` - the assertion has the wrong audience; check the login scope.

Users without an OIDC session (for example header-authenticated users) see
"Please sign in again" in the picker instead of teams.

**`auth_type: system`**. One service key calls LiteLLM for everyone, and the
user's teams are looked up by their Atlas identity. LiteLLM cannot tell users
apart with a shared key, so Atlas enforces membership (below). Use this when
the proxy trusts Atlas as a service, or for local testing with the mock.

### Enterprise vs. OSS LiteLLM

Per-request team selection is a LiteLLM **Enterprise** feature. LiteLLM reads
`x-litellm-team-id` only in its JWT/OIDC auth mode (`enable_jwt_auth`), and
that mode requires an Enterprise license. With OSS LiteLLM virtual keys, each
key belongs to exactly one team, and LiteLLM ignores the header.

What that means for each auth type against **OSS** LiteLLM:

- **`auth_type: system`** still works, but it doesn't select a team. Atlas's
  own team and model check still passes or refuses the call, but every
  request that goes through is charged to the service key's team, whatever
  team the user picked.
- **`auth_type: delegated`** straight to OSS LiteLLM doesn't work, because OSS
  LiteLLM does not accept a JWT as a bearer credential.

To get per-team routing and spend with OSS LiteLLM, put an identity-aware
proxy in front of it. The proxy should:

- accept the user's delegated token;
- answer `team/list?user_id=` in LiteLLM's shape, and `models?team_id=`;
- on chat requests, check that the user is in the team named by
  `x-litellm-team-id`, then call LiteLLM with a virtual key for that user and
  team.

Point `base_url` at that proxy. If it uses other paths or header names, change
`team_list_path`, `models_path`, and `team_header` to match. No Atlas changes
are needed.

### Keycloak (RFC 8693 token exchange)

`auth_type: delegated` also works with `OIDC_DELEGATION_PROVIDER=token_exchange`.
For Keycloak (standard token exchange v2):

- Set `delegation.audience` to the client ID of a real Keycloak client.
  Otherwise Keycloak answers `Audience not found`.
- Make that audience available to Atlas's client: create a client scope with
  an Audience mapper for the target client, add it to Atlas's client as an
  optional scope, and request it in `delegation.scope`. Otherwise Keycloak
  answers `Requested audience not available`.
- Keycloak tokens have no `oid` claim. Set `user_id_claim` to the claim that
  holds the user's LiteLLM `user_id`, for example `sub`.

When those are in place, the exchanged token has `aud` set to the target
client, `azp` set to Atlas's client, `sub` set to the user, and Keycloak's
default lifetime of 300 s.

### Validation status

Testing of `auth_type: system` ran against the mock proxy, both in automated
tests and in an end-to-end run as two users. `auth_type: delegated` has unit
tests. The token exchange step was also run by hand against a real Keycloak.
No run has yet gone through a real identity provider, then a real LiteLLM
proxy (Enterprise JWT auth or an identity-aware front proxy), then a
completion. Validate that path in staging before relying on it.

## How It Works

- **Discovery.** The picker calls `GET /api/llm/gateways/<gateway>/teams`, which
  calls LiteLLM `GET /team/list?user_id=<id>`, then
  `GET /api/llm/gateways/<gateway>/models?team_id=<team>`, which calls
  `GET /models?team_id=<team>` and reads the OpenAI-style `data[].id`.
- **Selection.** The chosen model is the model name
  `<gateway>::<team_id>::<model_id>`. It is sent with each chat turn, saved with
  conversations, and accepted anywhere a model name is (including
  `atlas-chat --model`).
- **Calls.** For such a model Atlas calls `POST <base_url>/chat/completions`
  with the model id, the gateway credential as the bearer token, and
  `x-litellm-team-id: <team_id>`.
- **Team and model are checked on every call.** Before any request for a team
  model, Atlas confirms the gateway lists that team for the user and that the
  model is among the team's models (both cached for `discovery_cache_seconds`,
  re-checked once on a miss so a newly granted team or model works). A
  hand-crafted model name for someone else's team, or for a model outside the
  team, is refused ("You are not a member of the selected LiteLLM team" /
  "The selected model is not available to the selected LiteLLM team") and no
  request reaches LiteLLM. With a shared service key this check is what keeps
  users inside their teams, so removing a user from a team takes effect within
  `discovery_cache_seconds`.
- **Subagents:** `atlas_discover_subagent_options` lists the user's team models
  alongside the static ones, filtered by the same groups, team membership,
  allowlist and (at the turn's compliance level) data classifications as the
  picker, so a subagent can run on any model the user can chat with.
- **Access control** (`groups`) and **compliance** (`compliance_level`) apply
  to every gateway model exactly as they do to configured models. A gateway a
  user may not use is absent from `/api/config` and its endpoints answer 404.

### REST API

| Endpoint | Returns |
|---|---|
| `GET /api/config`, `GET /api/config/shell` | `model_picker_order` (`models_first` or `gateways_first`) and `default_model` (the top-level setting, or `null` when unset or not usable by this user's groups). `llm_gateways`: `[{name, display_name, description, supports_tools, supports_vision, supports_pdf, default_team_id?, default_model_id?, model_capabilities?, compliance_level?, compliance_levels?, model_compliance_levels?}]`. `supports_*` are the gateway's `model_defaults`; `model_capabilities` maps each allowlisted model id to its own `{supports_vision, supports_pdf, supports_tools}`. With compliance levels on, `compliance_levels` lists every level a gateway model can have, and `model_compliance_levels` maps each allowlisted model id to its level (`null` when the model is unleveled). `model_allowed_data_classifications` maps each allowlisted model id to its classifications and `model_classifications` lists them, which is what the picker filters on. |
| `GET /api/llm/default-model` | `{model, source, team_label}`: the model the current user starts on without a saved pick (see [Defaults and picker order](#defaults-and-picker-order)). `model` is a static model name, a gateway model key, or `null`; `source` is `configured`, `first_model`, or `null`; `team_label` is the LiteLLM team's label for a gateway model (else `null`), which the picker shows as "model (Team)". |
| `GET /api/llm/gateways/{gateway}/teams[?refresh=true]` | `{gateway, teams: [{team_id, label}]}` |
| `GET /api/llm/gateways/{gateway}/models?team_id=...[&refresh=true]` | `{gateway, team_id, team_label, models: [{name, model_id, label, supports_vision, supports_pdf, supports_tools, compliance_level?, allowed_data_classifications?}]}`, limited to the allowlist when one is set; each model's capabilities are its own ([Per-model settings](#per-model-settings)) |

Errors: `401` the gateway could not authenticate the user, `403` not a member
of the team, `404` unknown or restricted gateway, `502` LiteLLM unreachable.

## Local Testing with the Mock

`mocks/litellm-mock/` is a LiteLLM stand-in with three teams, a master key,
and JWT (`oid`) callers. It refuses chat requests without a valid team header
and records what it received at `GET /mock/requests`. See its
[README](../../mocks/litellm-mock/README.md) for the config snippet and a
walkthrough.
