/**
 * Account-level working context (issue #1306).
 *
 * The working context is what a user has currently chosen -- active
 * workspace, tools, prompts, RAG sources and toggle, active prompt, model and
 * agent mode, and theme preferences. It is stored per user on the server (/api/user-settings) so it
 * follows the user across browsers and devices; browser storage is only a
 * cache of it. These helpers are pure so the sync hook stays thin and the
 * rules are unit-testable.
 */
import { parseGatewayModelKey } from './gatewayModels'
import { isNonMcpPromptKey, isLibraryDraftKey, isUserPromptKey, isLibraryPromptKey } from '../hooks/chat/useSelections'
import { CANVAS_TOOL } from '../constants/atlasTools'
import { SAVE_MODES } from './saveModeConfig'
import { revalidateThemeSettings, THEME_SETTING_KEYS } from '../themes/themeWorkingContext'

// Which account the browser's cached working context belongs to. Selection
// keys in localStorage are shared by everyone on a browser profile, so a new
// account must not inherit the previous one's tools and sources.
export const WORKING_CONTEXT_OWNER_KEY = 'chatui-working-context-owner'

// Every key the server stores. Adding a user setting that should roam means
// adding it here, to the server's closed shape (user_settings_repository.py)
// and to the snapshot/apply wiring in ChatContext.
export const WORKING_CONTEXT_KEYS = [
  'active_workspace_id',
  'selected_tools',
  'selected_prompts',
  'selected_data_sources',
  'rag_enabled',
  'active_prompt_key',
  'selected_model',
  'agent_mode_enabled',
  // The security-level filter governs which of the selections above may be
  // used, so it roams with them: a browser pruning restored selections by
  // its own remembered level would otherwise save the pruned set back.
  'compliance_level_filter',
  // Where conversations are kept ('none', 'local' or 'server').
  'save_mode',
  // Whether eligible tools run without asking: a security choice, so a
  // browser's cached "on" must never outrank the account's "off".
  'auto_approve_tools',
  // Whether the assistant may use built-in memory: also a security choice,
  // held back like auto-approval when the account says "on" and this
  // browser says "off".
  'use_memory',
  ...THEME_SETTING_KEYS,
]

const LIST_KEYS = new Set(['selected_tools', 'selected_prompts', 'selected_data_sources'])

// The keys a workspace sets. A conversation restoring its workspace names
// them as explicit choices, so the restore outranks a late load of the saved
// context even when the workspace is already the one shown.
export const WORKSPACE_CONTEXT_KEYS = [
  'active_workspace_id',
  'selected_tools',
  'selected_prompts',
  'selected_data_sources',
  'rag_enabled',
  'active_prompt_key',
]

// Order-insensitive form used to compare values: selections are sets.
function canonical(key, value) {
  if (LIST_KEYS.has(key)) {
    return JSON.stringify(Array.isArray(value) ? [...new Set(value)].sort() : [])
  }
  return JSON.stringify(value === undefined ? null : value)
}

export function sameValue(key, a, b) {
  return canonical(key, a) === canonical(key, b)
}

/**
 * The keys of `current` whose value differs from `baseline` (what the server
 * is known to hold), as a changes object ready to PATCH. Keys absent from
 * `current` are not synced from this client (e.g. agent mode while the
 * deployment hides it) and never appear.
 */
export function diffWorkingContext(current, baseline) {
  const changes = {}
  for (const key of WORKING_CONTEXT_KEYS) {
    if (!(key in current)) continue
    if (!baseline || !(key in baseline) || !sameValue(key, current[key], baseline[key])) {
      changes[key] = current[key]
    }
  }
  return changes
}

/**
 * The selection part of the working context, as it is synced.
 *
 * A library draft under test is transient and never roams. While one is
 * active `active_prompt_key` is left out entirely rather than sent as null:
 * a null would be diffed as an explicit clear and erase the account's saved
 * active prompt on every device merely because a draft was being tested.
 */
export function selectionWorkingContext({ selectedTools, selectedPrompts, selectedDataSources, ragEnabled, activePromptKey }) {
  const ctx = {
    selected_tools: [...(selectedTools || [])],
    selected_prompts: [...(selectedPrompts || [])],
    selected_data_sources: [...(selectedDataSources || [])],
    rag_enabled: !!ragEnabled,
  }
  if (!isLibraryDraftKey(activePromptKey)) ctx.active_prompt_key = activePromptKey || null
  return ctx
}

function modelNames(models) {
  return new Set((models || []).map(m => m?.name || m).filter(Boolean))
}

/**
 * Re-apply the edits a user made on top of `pristine` to `base` instead.
 *
 * Used when a cached context turns out to belong to another account after
 * the user already changed something: the cache is replaced by `base` (the
 * defaults), but the user's own edit survives. For a selection list only the
 * delta moves over (what they added, minus what they removed), so editing
 * one entry cannot carry the rest of the previous account's list along.
 * Returns only the keys that were edited.
 */
export function rebaseEdits(current, pristine, base) {
  const out = {}
  for (const key of Object.keys(diffWorkingContext(current, pristine || {}))) {
    if (LIST_KEYS.has(key)) {
      const before = new Set(Array.isArray(pristine?.[key]) ? pristine[key] : [])
      const now = Array.isArray(current[key]) ? current[key] : []
      const nowSet = new Set(now)
      const added = now.filter(k => !before.has(k))
      const removed = new Set([...before].filter(k => !nowSet.has(k)))
      const start = Array.isArray(base?.[key]) ? base[key] : []
      out[key] = [...new Set([...start, ...added])].filter(k => !removed.has(k))
    } else {
      out[key] = current[key]
    }
  }
  return out
}

/**
 * Drop restored selections this user cannot use here, and say which.
 *
 * The server stores references only; whether a tool, source, prompt or model
 * is usable is decided by the config this user was just served (already
 * filtered by group and compliance level), so a restore can never widen
 * access. The backend re-checks every turn anyway. A list missing from `cfg`
 * is left alone; a present but empty one drops every selection of its kind.
 */
export function revalidateWorkingContext(settings, cfg) {
  const out = { ...settings }
  const dropped = { tools: 0, prompts: 0, sources: 0, model: false }
  const filterList = (key, valid, counter) => {
    if (!(key in out) || !valid) return
    const list = Array.isArray(out[key]) ? out[key] : []
    const kept = list.filter(k => valid.has(k))
    dropped[counter] += list.length - kept.length
    out[key] = kept
  }

  // A list the config carries -- even an empty one -- is the allowlist: an
  // empty catalog means nothing is available, not "unknown". Callers
  // revalidate only after the full config has loaded.
  const validTools = Array.isArray(cfg?.tools)
    // The canvas tool is always available, listed or not.
    ? new Set([CANVAS_TOOL, ...cfg.tools.flatMap(s => (s.tools || []).map(t => `${s.server}_${t}`))])
    : null
  filterList('selected_tools', validTools, 'tools')

  const validPrompts = Array.isArray(cfg?.prompts)
    ? new Set(cfg.prompts.flatMap(s => (s.prompts || []).map(p => `${s.server}_${p.name}`)))
    : null
  filterList('selected_prompts', validPrompts, 'prompts')
  // An MCP active prompt is a reference like any selection: restoring one the
  // user cannot reach here would re-add it to selected_prompts and run the
  // turn without the instructions they expect. Custom, persona and library
  // keys live outside config.prompts and are checked by their own effects.
  const activeKey = out.active_prompt_key
  if (validPrompts && typeof activeKey === 'string' && activeKey
      && !isNonMcpPromptKey(activeKey) && !validPrompts.has(activeKey)) {
    out.active_prompt_key = null
    dropped.prompts += 1
  }
  // A custom or library prompt whose feature is off here cannot be used (the
  // feature-disabled effect would clear it, and that clear would be saved over
  // the account's choice). It is held back like an undefined security level:
  // not applied, and kept saved for when the feature is available again.
  if (typeof activeKey === 'string'
      && ((cfg?.customPromptsEnabled === false && isUserPromptKey(activeKey))
        || (cfg?.promptLibraryEnabled === false && isLibraryPromptKey(activeKey)))) {
    delete out.active_prompt_key
  }

  const validSources = Array.isArray(cfg?.ragServers)
    ? new Set(cfg.ragServers.flatMap(s => (s.sources || []).map(src => `${s.server}:${src.id}`)))
    : null
  filterList('selected_data_sources', validSources, 'sources')

  // Like the lists, the model is only checked against a catalog the config
  // carries; without one there is nothing to check it against.
  if (typeof out.selected_model === 'string' && out.selected_model) {
    if (Array.isArray(cfg?.models)) {
      const known = modelNames(cfg.models).has(out.selected_model)
        || !!parseGatewayModelKey(out.selected_model, cfg?.llmGateways || [])
      if (!known) {
        // Not offered here: fall back to the deployment default, as for a
        // cleared preference, so this browser's remembered pick is not
        // saved over the account's model (which stays saved for devices
        // that can use it).
        out.selected_model = null
        dropped.model = true
      }
    }
  } else if (out.selected_model === null || out.selected_model === '') {
    // An explicitly cleared preference: the caller returns the selection to
    // the deployment default instead of keeping a model this browser
    // remembers (which would then be saved back to the account).
    out.selected_model = null
  } else if ('selected_model' in out) {
    // A malformed value is not a choice.
    delete out.selected_model
  }

  // A security level this deployment does not define cannot be applied here;
  // this browser keeps its own level (the account's stays saved). Without a
  // loaded list of levels there is nothing to check against.
  const level = out.compliance_level_filter
  if ('compliance_level_filter' in out) {
    if (level === '' || (level !== null && typeof level !== 'string')) {
      delete out.compliance_level_filter
    } else if (typeof level === 'string' && Array.isArray(cfg?.complianceLevels) && cfg.complianceLevels.length
        && !cfg.complianceLevels.some(l => l?.name === level)) {
      delete out.compliance_level_filter
    } else if (level === null && cfg?.complianceRequired) {
      // "All levels" does not exist where a level is required: the browser
      // keeps its required level, and the account keeps its preference.
      delete out.compliance_level_filter
    }
  }

  // A save mode is only applied if it is one of ours and usable here: server
  // saving where chat history is off is held back (the account keeps it).
  if ('save_mode' in out) {
    if (!SAVE_MODES.includes(out.save_mode)
        || (out.save_mode === 'server' && cfg?.chatHistoryEnabled === false)) {
      delete out.save_mode
    }
  }

  revalidateThemeSettings(out)
  return { settings: out, dropped }
}

/** A short sentence for the user, or null when everything was restored. */
export function describeDropped(dropped) {
  if (!dropped) return null
  const parts = []
  const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`
  if (dropped.tools) parts.push(plural(dropped.tools, 'tool', 'tools'))
  if (dropped.prompts) parts.push(plural(dropped.prompts, 'prompt', 'prompts'))
  if (dropped.sources) parts.push(plural(dropped.sources, 'data source', 'data sources'))
  if (dropped.model) parts.push('the selected model')
  const notes = []
  if (parts.length) notes.push(`Some of your saved selections are not available here and were not restored: ${parts.join(', ')}.`)
  if (dropped.autoApprove) notes.push('Tool auto-approval is on in your account but stays off in this browser until you turn it on in Settings.')
  if (dropped.memory) notes.push('Memory is on in your account but stays off in this browser until you turn it on in Settings.')
  return notes.length ? notes.join(' ') : null
}
