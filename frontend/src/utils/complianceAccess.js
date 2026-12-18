/**
 * The one compliance-access rule every surface applies.
 *
 * The header compliance selector filters tools, prompts, personas, data
 * sources and models. Each surface used to carry its own copy of the rule and
 * they drifted apart: the pickers honored the allowlist (HIPAA may use SOC2)
 * while the cleanup that runs on a level switch compared names for equality,
 * so a switch to HIPAA deselected SOC2 tools the panel still showed, and kept
 * untagged tools the panel hid. Keep the rule here so they cannot drift again.
 *
 * Rule (explicit data classifications, issue #1032):
 *   - no level selected            -> everything is accessible
 *   - level selected, resource declares nothing -> denied (an undeclared
 *     resource is approved for no classified session)
 *   - unknown selected level       -> denied
 *   - otherwise the selected level (aliases resolved) must be one of the
 *     resource's `allowed_data_classifications`. A legacy single
 *     `compliance_level` counts as a one-element list. `allowed_with` in the
 *     level definitions no longer widens access: a level never makes another
 *     level's resources valid by implication.
 *
 * The server applies the same rule to every chat turn, so this filtering is a
 * convenience, not the boundary.
 */

/**
 * The level definition whose canonical `name` — or one of its `aliases` —
 * equals `name`, or null. The one name/alias lookup so surfaces cannot
 * drift; presentation code resolves labels through
 * ``complianceDisplay.js``, which uses this.
 */
export const findComplianceLevel = (levels, name) => {
  if (!name) return null
  const list = Array.isArray(levels) ? levels : []
  return list.find(level => level && (
    level.name === name ||
    (Array.isArray(level.aliases) && level.aliases.includes(name))
  )) || null
}

const canonicalName = (levels, name) => findComplianceLevel(levels, name)?.name ?? name

/**
 * The classifications a resource (model, MCP server or prompt entry, RAG
 * server or source) is approved for: its `allowed_data_classifications`
 * (snake or camel case) when present, else its legacy level as a one-element
 * list, else null (undeclared).
 */
export const classificationsOf = resource => {
  if (!resource || typeof resource !== 'object') return null
  const allowed = resource.allowed_data_classifications ?? resource.allowedDataClassifications
  if (Array.isArray(allowed)) return allowed
  // An explicit null from the server is its effective answer (the server
  // already folded in any legacy level): the resource is undeclared. A RAG
  // corpus's own complianceLevel is display-only and must not stand in for it.
  if (resource.allowed_data_classifications === null || resource.allowedDataClassifications === null) {
    return null
  }
  const legacy = resource.compliance_level ?? resource.complianceLevel
  return legacy ? [legacy] : null
}

/**
 * `resourceClassifications` is a list of classifications, a single legacy
 * level string, or null/undefined when the resource declares nothing.
 */
export const isComplianceAccessible = (levels, userLevel, resourceClassifications) => {
  if (!userLevel) return true
  const declared = typeof resourceClassifications === 'string'
    ? [resourceClassifications]
    : resourceClassifications
  if (!Array.isArray(declared) || declared.length === 0) return false
  const list = Array.isArray(levels) ? levels : []
  const userName = canonicalName(list, userLevel)
  if (!list.some(l => l.name === userName)) return false
  return declared.some(name => canonicalName(list, name) === userName)
}

/**
 * Whether the level definitions needed to apply a filter are present.
 *
 * Until /api/compliance-levels answers, every check would deny (unknown
 * selected level), so callers that *remove* selections must wait for this --
 * otherwise a page load with a persisted filter would wipe every selection.
 */
export const complianceLevelsReady = (levels, userLevel) =>
  !userLevel || (Array.isArray(levels) && levels.some(l => l.name === canonicalName(levels, userLevel)))

/**
 * Level marker for resources no compliance level filters out: the built-in
 * `atlas` server runs in-process (canvas, sleep, search over sources that
 * are compliance-checked on their own), so hiding it under a non-Public
 * level would only take away `atlas_canvas`, which is always available.
 */
export const COMPLIANCE_EXEMPT = 'compliance-exempt'

/**
 * The subset of `keys` the active filter excludes.
 *
 * `levelOf(key)` returns the resource's classifications (null when undeclared),
 * COMPLIANCE_EXEMPT, or `undefined` when it cannot place the key at all --
 * an unknown key (config not loaded yet, server gone) is left alone here
 * rather than guessed at; the send path drops such keys separately.
 * Returns nothing until the level definitions are loaded.
 */
export const keysExcludedByCompliance = (keys, levels, userLevel, levelOf) => {
  if (!userLevel || !complianceLevelsReady(levels, userLevel)) return []
  return [...keys].filter(key => {
    const level = levelOf(key)
    return level !== undefined && level !== COMPLIANCE_EXEMPT &&
      !isComplianceAccessible(levels, userLevel, level)
  })
}

const modelEntry = m => (typeof m === 'string' ? { name: m } : (m || {}))

/** Whether the model named `modelName` is allowed under `userLevel`. */
export const isModelComplianceAccessible = (models, levels, userLevel, modelName) => {
  if (!userLevel || !modelName || !complianceLevelsReady(levels, userLevel)) return true
  const entry = (models || []).map(modelEntry).find(m => m.name === modelName)
  // A model the list does not know (stale persisted choice) cannot be placed.
  if (!entry) return true
  return isComplianceAccessible(levels, userLevel, classificationsOf(entry))
}

/**
 * Model to switch to under `userLevel`, or null: the first model approved for
 * that classification. Skips models that need a per-user API key the user has
 * not supplied, since they cannot be selected.
 */
export const firstCompliantModel = (models, levels, userLevel) => {
  const entry = (models || []).map(modelEntry).find(m =>
    m.name &&
    isComplianceAccessible(levels, userLevel, classificationsOf(m)) &&
    !(m.api_key_source === 'user' && m.user_has_key !== true)
  )
  return entry ? entry.name : null
}

/**
 * The one explanation shown on a resource the selected security level
 * disables (issue #1333). A model, MCP server or data source the user may
 * discover but the level does not permit stays listed, greyed out and
 * unselectable, with this text; resources the user is not authorized to
 * discover are never sent to the browser at all. Other availability problems
 * (a missing API key, a server waiting on sign-in) keep their own wording so
 * the two cannot be confused.
 */
export const SECURITY_LEVEL_UNAVAILABLE = 'Unavailable at the selected security level.'

/**
 * Whether `resource` is disabled by `userLevel`. False with no level
 * selected, and false until the level definitions have loaded -- every check
 * denies before then, which would grey out the whole list on page load.
 */
export const isSecurityLevelRestricted = (levels, userLevel, resource) => {
  if (!userLevel || !complianceLevelsReady(levels, userLevel)) return false
  return !isComplianceAccessible(levels, userLevel, classificationsOf(resource))
}
