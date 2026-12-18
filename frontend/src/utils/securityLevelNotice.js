/**
 * The notice shown when a security-level change deselects resources
 * (issue #1333).
 *
 * A resource the selected level does not permit is disabled in its picker,
 * and a selection that becomes incompatible is removed. Removing it silently
 * would leave the user wondering where it went, so the change is announced
 * once, naming what was deselected and why.
 */
const plural = (count, one, many) => `${count} ${count === 1 ? one : many}`

const joinParts = parts => (parts.length <= 1
  ? parts.join('')
  : `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]}`)

/**
 * `removed` counts what the level deselected: `{ tools, prompts, sources }`.
 * Returns null when nothing was.
 */
export const describeSecurityLevelDeselection = (removed, levelLabel) => {
  const parts = []
  if (removed?.tools) parts.push(plural(removed.tools, 'tool', 'tools'))
  if (removed?.prompts) parts.push(plural(removed.prompts, 'prompt', 'prompts'))
  if (removed?.sources) parts.push(plural(removed.sources, 'data source', 'data sources'))
  if (parts.length === 0) return null
  const where = levelLabel ? `the ${levelLabel} security level` : 'the selected security level'
  return `Deselected ${joinParts(parts)}: unavailable at ${where}.`
}
