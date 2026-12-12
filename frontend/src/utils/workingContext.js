/**
 * Account-level working context (issue #1306).
 *
 * The working context is what a user has currently chosen -- active
 * workspace, tools, prompts, RAG sources and toggle, active prompt, model and
 * agent mode. It is stored per user on the server (/api/user-settings) so it
 * follows the user across browsers and devices; browser storage is only a
 * cache of it. These helpers are pure so the sync hook stays thin and the
 * rules are unit-testable.
 */
import { parseGatewayModelKey } from './gatewayModels'
import { isNonMcpPromptKey } from '../hooks/chat/useSelections'
import { CANVAS_TOOL } from '../constants/atlasTools'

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
]

const LIST_KEYS = new Set(['selected_tools', 'selected_prompts', 'selected_data_sources'])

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

function modelNames(models) {
  return new Set((models || []).map(m => m?.name || m).filter(Boolean))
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

  const validSources = Array.isArray(cfg?.ragServers)
    ? new Set(cfg.ragServers.flatMap(s => (s.sources || []).map(src => `${s.server}:${src.id}`)))
    : null
  filterList('selected_data_sources', validSources, 'sources')

  if (typeof out.selected_model === 'string' && out.selected_model) {
    const known = modelNames(cfg?.models).has(out.selected_model)
      || !!parseGatewayModelKey(out.selected_model, cfg?.llmGateways || [])
    if (!known) {
      delete out.selected_model
      dropped.model = true
    }
  } else if ('selected_model' in out) {
    delete out.selected_model
  }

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
  if (parts.length === 0) return null
  return `Some of your saved selections are not available here and were not restored: ${parts.join(', ')}.`
}
