# Compliance and Data Security

Last updated: 2026-12-18

The compliance system is designed to prevent the unintentional mixing of data from different security environments. This is essential for organizations that handle sensitive information.

## Compliance Levels and Data Classifications

The levels themselves -- the data classifications a conversation can run at, such as `UUR`, `ITAR` or `ECI` -- are defined in `atlas/config/compliance-levels.json` (package default) and can be customized in `config/compliance-levels.json` (or `compliance-levels.json` in whatever directory `APP_CONFIG_DIR` names). A file in the user config directory replaces the package default entirely, so a custom file must list every level you use.

Every component that can receive conversation data -- LLM models (including LiteLLM gateways and their allowlisted models), MCP servers and RAG sources -- declares which classifications it is **explicitly approved to receive** with `allowed_data_classifications`:

```yaml
# llmconfig.yml
models:
  model-x:
    # ...
    allowed_data_classifications: [UUR, ITAR, ECI]
  model-y:
    # ...
    allowed_data_classifications: [UUR]
```

```json
// mcp.json (rag-sources.json takes the same field per source)
{
  "google-search":   { "url": "...", "allowed_data_classifications": ["UUR"] },
  "internal-search": { "url": "...", "allowed_data_classifications": ["UUR", "ITAR", "ECI"] }
}
```

Names are resolved through the level aliases at load. A name that matches no defined level is dropped with a warning, so a typo can only narrow what a component is approved for, never widen it.

## Friendly Display Names (optional)

Canonical level names double as identifiers in `allowed_data_classifications`, the APIs and saved-conversation records, so they can get long -- `CUI_no_ECI_no_ITAR_no_PII` is a fine key and a poor label. A level may carry a presentation-only `display_name` in `compliance-levels.json`:

```json
{
  "name": "CUI_no_ECI_no_ITAR_no_PII",
  "display_name": "CUI (Restricted)",
  "description": "CUI excluding ECI, ITAR, and PII",
  "aliases": ["CUI_RESTRICTED"],
  "banner": { "background_color": "#502B85" }
}
```

The level's identifier, its aliases, and its friendly label are three separate things: `CUI_no_ECI_no_ITAR_no_PII` stays the key, `CUI_RESTRICTED` (an alias) also resolves to it, and `CUI (Restricted)` is only what users see. The banner above deliberately omits `label`, so the marking reads `CUI (Restricted)` through the `display_name` fallback described below. A `banner` needs a valid `background_color` to be shown at all (see [Classification Banner](#classification-banner-optional)); `{"label": "..."}` alone is dropped at load.

Semantics:

- **`display_name` is presentation only.** Wherever ATLAS shows a compliance level -- the header security selector, model and data-source badges, MCP server badges, the conversation banner, history rows, and refusal/warning messages from the server -- it renders `display_name ?? name`. Canonical `name` stays the identifier: policies, allowlists, aliases, the session's classification, and every persisted record compare `name`, never the label. A display name is not an alias: a label that happens to spell another level's name matches nothing.
- **The banner label still wins on the banner.** A level's `banner.label` (issue #1045) overrides the wording on the banner itself; without one the banner falls back to `display_name`, then `name`.
- **Old configurations are unchanged.** A level without `display_name` renders `name`, exactly as before. A malformed value (wrong type, empty) is ignored with a warning.
- **Duplicate labels are legal but warned about.** Two levels may share a `display_name`; access still distinguishes them by `name`, and a WARNING at startup names the levels that share each label. Hovering a selector option shows the canonical name (then the description) whenever the label differs, so distinct levels stay identifiable.
- **Saved conversations keep resolving by their stored canonical key.** History records store `name`; reopening or listing them renders the level's current configured label. Records are never rewritten.

`GET /api/compliance-levels` returns `name` plus the resolved `display_name` (the configured label, or `name` when none is set) for each level; components such as models and MCP servers keep returning canonical classification strings, which the UI resolves through the level definitions.

In the header the selected level renders its friendly label, and the classification banner at the top of the page falls back to it when the level's `banner` carries no `label` of its own:

![The security selector reads "CUI (Rest..." and the banner reads "CUI (RESTRICTED)" for a level whose canonical name is CUI_no_ECI_no_ITAR_no_PII](compliance-display-name-ui.png)

Models that declare `allowed_data_classifications` show the labels in their picker badge:

![The model picker badge reads "CUI (Restricted) +1"](compliance-display-name-model-badge.png)

RAG corpora carry their labels in the data-source picker the same way:

![The data source rows for Company Policies and Technical Documentation carry an "Internal (Company IP)" badge](compliance-display-name-data-sources.png)

> **Upgrade note:** define every classification you use in `config/compliance-levels.json` (for example, `CUI` is not in the bundled defaults). A component whose only classification is undefined -- in `allowed_data_classifications` or a legacy `compliance_level` -- ends up declaring nothing, so it is unavailable in **every** classified session.

## The Rule

The active conversation classification -- the level selected in the header -- is the authority. A component may be used only when that classification is a member of its `allowed_data_classifications`:

| Active classification | Model X (`UUR, ITAR, ECI`) | Model Y (`UUR`) | google-search (`UUR`) | internal-search (`UUR, ITAR, ECI`) |
|---|---|---|---|---|
| UUR  | yes | yes | yes | yes |
| ITAR | yes | no  | no  | yes |
| ECI  | yes | no  | no  | yes |

- **Deny by default.** A component that declares no classifications (neither `allowed_data_classifications` nor a legacy `compliance_level`), or an empty list, is approved for no classified session. This matters most for MCP servers, which can be data egress points.
- **No implication between levels.** `allowed_with` in `compliance-levels.json` no longer grants access across levels: an ITAR session never reaches a UUR-only model or tool because ITAR "allows" UUR. List every classification a component may receive on the component itself.
- With no level selected ("All Levels", only offered when a level is not required), nothing is filtered in the UI and no turn is refused for its components. RAG queries keep a floor: a source that declares classifications must share at least one with the selected model. Nothing else is checked: in particular, RAG results in a no-level turn can reach any tool server the user selected. If that matters for your deployment, turn on `FEATURE_COMPLIANCE_LEVEL_REQUIRED`. Use `FEATURE_COMPLIANCE_LEVEL_REQUIRED` (below) to remove the no-level choice.
- A level the deployment does not define is refused, rather than treated as no level.

## Server-Side Enforcement

The rule is enforced on the server, not only in the UI, so a stale bundle, the CLI, the Python client or a hand-crafted WebSocket client cannot bypass it. Before a chat turn runs, the server checks the selected model, the MCP server behind every selected tool, and every selected data source against the active classification. If any is not approved, the turn is refused with a message naming them, before the session is touched or anything is called. If the check itself cannot run (a broken configuration lookup), a classified turn is refused rather than run unchecked.

Tool calls are checked again when they execute. A call the model makes to a tool on a server not approved for the active classification is refused, even if that tool was never selected (a hallucinated or prompt-injected call). The same applies to a server that declares nothing.

A RAG backend's discovery can also return `allowed_data_classifications` per corpus. A corpus can only narrow its server's list (entries the server does not list are ignored); one that sends no list inherits its server's. A per-corpus `compliance_level` from discovery is shown as a badge but is not a boundary by default, because existing backends send one (often `CUI`) for every corpus; a server can opt in to reading it as the corpus's one-element list with `legacy_corpus_classifications: true` (see [Legacy Per-Corpus Classifications](external-rag-api.md#legacy-per-corpus-classifications)). For a classified turn with selected data sources, the server runs discovery at the active level for just those servers and refuses any selected corpus it does not offer. A corpus whose backend does not answer, or that the user cannot see, is refused as unconfirmed rather than queried. RAG queries are checked again at query time against the active classification, server and each requested HTTP corpus alike (a batch is refused whole if any corpus fails, and a corpus the backend's discovery does not list is refused), which also covers `atlas_search` calls the model makes during a turn; discovery for the `atlas_search` tool only offers sources approved for it. The built-in `atlas` tools (canvas, sleep, search, discover sources) run in-process and are exempt from the tool check; search reaches only sources that pass their own checks.

## Saved Conversations Keep Their Classification

A saved conversation can only be continued under the classification it was created under (issue #1042). Without this rule, history saved at one level (say `ITAR`) could be reopened later at another (`UUR`) and sent to a model or tool approved only for the second. The component check above looks at the components, not at where the history came from.

**The record.** When the first turn of a conversation runs, the server stores the turn's validated active level in the conversation's metadata as `data_classification`. A conversation started with no level selected ("All Levels") records `null` (unclassified). While compliance levels are disabled nothing is recorded: those conversations are stored like legacy ones, so they can be stamped if you enable levels later. The value comes from the server's own validation, never from a client field, and it never changes: the repository refuses a save that would change it, drop it, or add one to a conversation that has none. `GET /api/conversations`, `/search` and `/{id}` return it as `data_classification` with `data_classification_state` (`classified`, `unclassified`, `legacy` or `invalid`).

**The rule.** The active level of a turn must equal the conversation's recorded level, after alias resolution. Levels have no order, so there is no "more sensitive". A conversation is never moved to another level, silently or otherwise. To continue a conversation, select its level. To work at another level, start a new conversation.

| Recorded | Active level | Compliance levels enabled | Result |
|---|---|---|---|
| `ITAR` | `ITAR` | yes | continues |
| `ITAR` | `UUR` or none | yes | refused |
| `ITAR` | (none) | no | refused |
| unclassified | none | yes | continues |
| unclassified | any level | yes | refused |
| legacy (no record) | anything | yes | refused |
| legacy (no record) | (none) | no | continues |
| a level no longer defined, or an unreadable record | anything | either | refused |

**Where it is enforced.** On the server, on every path that loads a conversation's history:

- **Every chat turn.** The history the session holds is bound to its conversation's record. This covers resuming from the sidebar, rehydration after a WebSocket reconnect, parallel conversation runs and sub-conversations, and switching the level, model or tools partway through a conversation. Omitting the conversation id does not detach the history. A refused turn sends nothing to a model or tool and is not saved.
- **Restore** (`restore_conversation`). When the frame carries the client's level (`compliance_level_filter`), a mismatch is refused before the session is touched. Either way the session is bound to the stored record, so an older client that leaves the level out is still stopped at its next turn.
- **REST fetch.** `GET /api/conversations/{id}?compliance_level=<level>` (an empty value means no level) answers a mismatch with `409` and the classification only, never the messages. The UI always sends it. Without the parameter the owner can still read the conversation, as with the export: viewing your own history does not send it anywhere.
- **Steering.** A message sent into a running agent loop is checked against that conversation's record with the same rule, and refused on a mismatch.
- **Store read failures.** If the stored record cannot be read when a turn needs it, the turn is refused (nothing is sent) and the next turn retries the load.

Refusals are logged at WARNING with the conversation id, user, recorded and active levels, and never the conversation content.

**The header selector locks.** The UI mirrors the rule so a user is never invited to make a change the server would refuse (issue #1044). Until a conversation begins, the level selector works as before. Once the server accepts the first turn -- or a saved conversation is opened -- the selector is disabled and shows that conversation's recorded classification, even if the global value differs. (A first turn the server refused left nothing behind, so the selector stays open to correct the level.) Opening a conversation also sets the selector to its recorded level, so the locked value and the level outbound frames carry agree; opening another conversation shows that conversation's record, and starting a new chat unlocks selection without carrying anything over. The lock is explained inline, not only on hover: a lock icon, *"Locked for this chat"*, and *"Start a new chat to change security level."* The lock is a usability safeguard only -- the server rule above is the boundary, so a modified client, stale state or a direct API call is still refused.

**Legacy conversations.** Conversations saved before this release, or while compliance levels were disabled, have no record. While compliance levels are enabled their provenance is unknown, so they are not assumed to be any level: they stay listed (marked "Unrecorded level") and exportable, but cannot be opened into the chat or continued. With compliance levels disabled they keep working as before and stay unrecorded. If you know what a set of legacy conversations holds, record it explicitly:

```bash
# Stop the app first when using DuckDB (exclusive file lock).
python scripts/stamp_conversation_classification.py --level UUR --user alice@example.com --dry-run
python scripts/stamp_conversation_classification.py --level UUR --user alice@example.com
python scripts/stamp_conversation_classification.py --unclassified --id <conversation-id>
```

The script only touches conversations with no record and never rewrites one.

**Browser-local history** (save mode "local"). The browser records the conversation's level in its local copy, and the UI applies the same rule. Local conversations saved before this release (or while levels were disabled) have no record, so once levels are enabled they are refused like legacy server conversations. The stamp script cannot reach them because they live only in the browser; users keep them in their local history and start new conversations to continue. The server has no stored record for client-held history, so it binds a restored local conversation to the level the client reopens it at, or treats it as legacy when the client sends none. This is no stronger than the user pasting the same text into a new conversation.

## Migrating from `compliance_level`

`compliance_level` is deprecated but still read:

1. A component with only `compliance_level: X` is treated as `allowed_data_classifications: [X]`.
2. When both are set, `allowed_data_classifications` wins and a deprecation warning is logged at load. Remove `compliance_level` once you have migrated.
3. For a LiteLLM gateway, the most specific declaration wins: the allowlisted model's `allowed_data_classifications`, then its `compliance_level`, then the gateway's `allowed_data_classifications`, then the gateway's `compliance_level`.
4. HTTP RAG discovery may return `allowed_data_classifications` per source alongside `compliance_level`; MCP RAG resources may return `allowedDataClassifications`. A resource that declares nothing inherits its server's classifications. For an HTTP backend that only sends a per-corpus `compliance_level`, set `legacy_corpus_classifications: true` on the server until the backend sends lists.

> **Behavior change:** before this release, a level's `allowed_with` list let a session use components at other levels (the bundled HIPAA level allowed SOC2 components), and a component with no level was usable from any session on the server side. Both now fail closed. To keep a component usable at several levels, list them all in its `allowed_data_classifications`. `allowed_with` is still accepted in `compliance-levels.json` (and returned by `/api/compliance-levels`) for compatibility, but it no longer affects access; a WARNING at startup names any level whose `allowed_with` lists other levels.

## Enabling the Compliance Selector

Set `FEATURE_COMPLIANCE_LEVELS_ENABLED=true`. The header then shows a compliance level selector, labelled **Security level**, listing every defined level, plus "All Levels" for no filter. The selector stays in the header as long as the header has room for it, in a compact form on narrow screens; only on the narrowest headers does it move into the overflow menu, where it remains available.

The UI uses "security level" in its own messages (model picker, data sources, conversation refusals) to match that label; its help popover explains that the security level is the deployment's compliance level. Messages that come from the server, and the API's `compliance_level` field, keep the "compliance level" name.

## Classification Banner (optional)

A level may carry a presentation-only `banner` object in `compliance-levels.json`. When it does, ATLAS shows a compact, full-viewport-width marking at the very top of the application, above the header and sidebar, persistent while scrolling. This is a security-context indicator only: it never grants or withholds access, cannot be dismissed, and never lets a user switch levels. Everything in this section is optional; **levels without a `banner` render exactly as before, and a deployment where no level defines one is completely unchanged.**

```json
{
  "name": "CUI",
  "description": "Controlled Unclassified Information",
  "aliases": [],
  "allowed_with": ["CUI"],
  "banner": {
    "label": "CONTROLLED UNCLASSIFIED INFORMATION",
    "background_color": "#502B85",
    "text_color": "#FFFFFF",
    "pattern": {
      "type": "edge_stripes",
      "color": "#9871B9",
      "width": 8,
      "angle": 45
    }
  }
}
```

| Field | Required | Meaning |
|---|---|---|
| `label` | no | Text shown, centered and uppercased. Defaults to the level name. |
| `background_color` | yes | CSS hex color for the banner body (`#rgb`, `#rgba`, `#rrggbb` or `#rrggbbaa`). A banner with no valid color is ignored. |
| `text_color` | no | CSS hex color for the label. Defaults to `#FFFFFF`. |
| `pattern` | no | Stripe configuration (below). Omit for a solid banner. |

`pattern` is optional; the default is `solid` (no stripes). Ignore the properties that do not apply to a type.

| `pattern.type` | Effect |
|---|---|
| `solid` | No stripes. |
| `diagonal_stripes` | Stripes across the whole banner. |
| `horizontal_stripes` | Horizontal stripes across the whole banner. |
| `edge_stripes` | Narrow striped bands at the top and bottom, leaving a solid center under the label. Prefer this for readability. |

| `pattern` field | Meaning |
|---|---|
| `color` | Secondary stripe color (CSS hex). Required for a striped pattern. |
| `width` | Stripe width in pixels, between 2 and 32. Defaults to 8. |
| `angle` | Stripe angle in degrees (0-360), used by `diagonal_stripes` and `edge_stripes`. Defaults to 45. |

Stripes use CSS gradients, not image assets. Invalid presentation is dropped safely: an unknown `type`, a non-hex `color`, or a `width` outside the range renders the banner solid (with a warning at startup); a malformed `angle` falls back to 45. A missing or malformed `label` falls back to the level's `display_name`, then the level name (see [Friendly Display Names](#friendly-display-names-optional)), and a missing or malformed `text_color` to white. A malformed banner is omitted from `/api/compliance-levels` and never changes enforcement.

The marking follows the conversation, not the selector:

- **New / empty conversation** uses the currently selected compliance level. A level with no banner shows nothing.
- **An open conversation** uses its server-recorded, immutable `data_classification` (see [Saved Conversations Keep Their Classification](#saved-conversations-keep-their-classification)), so switching the selector cannot relabel history. It updates when switching conversations, restoring, reloading, or reconnecting.
- If the recorded classification cannot be trusted (a legacy or unreadable record, a level the deployment no longer defines, or one not yet resolved), the banner shows a neutral **CLASSIFICATION UNAVAILABLE** marking rather than falling back to a less restrictive one.

Configure the markings to match your deployment's actual requirements; the colors and labels in the example are illustrative, not prescribed government markings.

## Requiring a Compliance Level

By default a user can pick "All Levels", which applies no filter. To require every chat turn to run under a concrete level, also set:

```bash
FEATURE_COMPLIANCE_LEVELS_ENABLED=true
FEATURE_COMPLIANCE_LEVEL_REQUIRED=true
# Optional: the level a session starts on. Must name a level (or alias) in
# compliance-levels.json; when unset or undefined, the first defined level is used.
COMPLIANCE_DEFAULT_LEVEL=Internal
```

`FEATURE_COMPLIANCE_LEVEL_REQUIRED` has no effect unless `FEATURE_COMPLIANCE_LEVELS_ENABLED` is also on. With both set:

- **UI:** the selector has no "All Levels" option. A user with no saved level, or with a saved level the deployment no longer defines, starts on `COMPLIANCE_DEFAULT_LEVEL` (or the first defined level). Sending is refused, with a message, while no level is set -- for example if the level definitions failed to load.
- **Server:** every chat turn must carry a level that names a defined level or alias. A turn with no level, or with an undefined one, is rejected with a validation error before any model, tool or data source is called. This covers the browser, stale or hand-crafted WebSocket clients, background runs, the Python `AtlasClient` (`compliance_level=`) and the `atlas-chat` CLI (`--compliance-level`).
- `/api/config` reports `features.compliance_level_required`, and `/api/compliance-levels` reports the resolved `default_level`.

If no `compliance-levels.json` can be loaded, the UI has no levels to offer and every turn is refused, so make sure the file is in place before enabling the requirement.

## What the Selector Does in the UI

Choosing a level applies the same rule everywhere -- the tools and prompts panels, the chat-bar tools menu, the data sources panel and the model picker: a resource is usable only when the selected level is one of its allowed data classifications. A resource with none is unusable while a level is selected. With "All Levels", nothing is restricted.

**Restricted resources are disabled, not hidden (issue #1333).** A model, MCP server (with its tools and prompts) or data source that the selected level does not permit stays in its list, greyed out, and cannot be selected or turned on. Each one carries the same explanation, as a tooltip and as visible text: *"Unavailable at the selected security level."* The lists are therefore the same at every level, so a user can tell a resource the level restricts from one that was removed or is misconfigured, and can see which level to choose to use it. Other availability problems keep their own wording (a model waiting on the user's API key says so; a server waiting on sign-in shows its connect control), so they are not confused with a level restriction. A selection that is still on when its resource becomes restricted can be turned off from the disabled row.

This applies only to resources the user is **authorized to discover**. Group-based authorization (`groups` on a model, MCP server or RAG source) is a different rule with a different result: a resource the user is not authorized for is never sent to the browser, so it does not appear at all, enabled or disabled, and none of its metadata (name, description, classifications) is exposed. Disabling in the UI is also not the boundary: the server refuses any turn that names a restricted model, tool server or data source (see Server-Side Enforcement), whatever the client shows or sends.

The persona picker still lists only the personas the selected level permits. Personas declare `allowed_data_classifications` (the legacy `compliance_level` is read as a one-element list) and must match the selected level; see [Preconfigured personas](./personas.md). The built-in `atlas` tools are exempt, as above: the tools panel badges their server "All classifications".

In `/api/config`, the `atlas` server entry reports `all_data_classifications: true`. When levels are defined, `allowed_data_classifications` also lists every configured level, so a client that filters on that list keeps the server at any level. `all_data_classifications` takes precedence over the list: when it is `true`, treat the server as permitted at every level even if `allowed_data_classifications` is `null`, which is what the entry carries when compliance levels are off, none are defined, or they could not be loaded.

Migration note for API clients (#1261): the entry used to carry `compliance_level: "Public"`, and it now carries `compliance_level: null`. A client that filtered on that field showed the server only at `Public`. Such a client should check `all_data_classifications` or `allowed_data_classifications` instead. The web UI never filtered this server out.

Selections follow the same rule, so what is sent is always what the panels show:

- Tool, prompt and data source selections the level excludes are deselected, and a notice says how many were deselected and that they are unavailable at that level (for example *"Deselected 2 tools and 1 data source: unavailable at the Internal security level."*). The resources themselves stay listed, disabled. A selection the UI cannot place yet (while the configuration is still loading) is held back from the message rather than sent unchecked -- on a level switch, when the page loads with a saved level, and when a workspace is restored. Selections the level allows are kept.
- An active persona or MCP prompt the level excludes is cleared.
- If the selected model is not approved for the level, the UI switches to the first approved model and says which model became unavailable and which one replaced it. If no allowed model exists, the model button is highlighted with a warning, every model in the picker is shown disabled, and sending is refused until you pick an allowed model or change the level.
- A saved level that the deployment no longer defines is dropped, rather than silently hiding everything. If the level definitions cannot be loaded at all, the selector stays visible with the saved level so it can still be cleared.

These rules apply both when you change the level and when the page loads with a saved level.

The server re-checks every turn (see Server-Side Enforcement), so what the UI disables is a convenience, not the boundary.

