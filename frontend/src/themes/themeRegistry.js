/**
 * Developer-owned theme catalog (issue #1119).
 *
 * This list is assembled at build time.  A saved value never loads remote CSS
 * or executable content, and only registered IDs can become an active theme.
 * Light/dark specify the existing base stylesheet so older selectors continue
 * to work while we migrate to fully semantic component tokens.
 *
 * `@atlas/retro-themes` is a build-time alias (vite.config.js): with
 * VITE_FEATURE_RETRO_THEMES=false it resolves to an empty catalog, so no
 * retro themes are registered and no retro CSS is bundled.
 *
 * The modern tier (issue #1308: OLED Black, Warm Paper, developer palettes,
 * High Contrast, Colorblind-Safe) is generated alongside the retro catalog
 * but always bundled and always available, like Light and Dark: it needs no
 * extra stylesheet and is independent of both retro feature flags and of the
 * ATLAS_ALLOWED_THEMES retro allowlist.
 */
import { RETRO_CATALOG, RETRO_THEMES_BUILT } from '@atlas/retro-themes'
import { RETRO_THEME_MODES } from './retroThemeModes.generated'
import { MODERN_THEMES } from './modernThemes.generated'

export const BASE_THEMES = Object.freeze([
  Object.freeze({
    id: 'dark', name: 'Dark', era: 'Atlas', group: 'Standard',
    description: 'Original dark interface', mode: 'dark',
    preview: Object.freeze({ background: '#111827', surface: '#374151', foreground: '#f9fafb', accent: '#60a5fa' }),
  }),
  Object.freeze({
    id: 'light', name: 'Light', era: 'Atlas', group: 'Standard',
    description: 'Original light interface', mode: 'light',
    preview: Object.freeze({ background: '#f9fafb', surface: '#e5e7eb', foreground: '#111827', accent: '#2563eb' }),
  }),
])

export { MODERN_THEMES }

export const THEME_REGISTRY = Object.freeze([...BASE_THEMES, ...MODERN_THEMES, ...RETRO_CATALOG])

/** ThemePicker sections, in display order. Retro entries carry no group. */
export const THEME_GROUPS = Object.freeze(['Standard', 'Modern', 'Accessibility', 'Retro'])

export function themeGroup(entry) {
  return entry?.group ?? 'Retro'
}

/** True when this bundle ships the retro catalog (build-time flag). */
export const RETRO_THEMES_IN_BUILD = RETRO_THEMES_BUILT && RETRO_CATALOG.length > 0

export const DEFAULT_THEME_ID = 'dark'
export const BASE_ALLOWED_THEMES = Object.freeze(['dark', 'light'])
const themeById = new Map(THEME_REGISTRY.map(theme => [theme.id, theme]))

export function getRegisteredTheme(id) {
  return themeById.get(id) ?? null
}

export function resolveThemeId(id) {
  return themeById.has(id) ? id : DEFAULT_THEME_ID
}

/** True for the Atlas Light/Dark themes, which every build and config allows. */
export function isBaseThemeId(id) {
  return id === 'dark' || id === 'light'
}

const modernIds = new Set(MODERN_THEMES.map(theme => theme.id))

/** True for the modern/accessibility tier (issue #1308). */
export function isModernThemeId(id) {
  return typeof id === 'string' && modernIds.has(id)
}

/**
 * Light, Dark and the modern tier: every build, retro flag and allowlist
 * permits them, and none of them needs a lazily loaded stylesheet.
 */
export function isAlwaysAvailableThemeId(id) {
  return isBaseThemeId(id) || isModernThemeId(id)
}

function isRetroThemeId(id) {
  return typeof id === 'string' && Object.prototype.hasOwnProperty.call(RETRO_THEME_MODES, id)
}

/**
 * The theme actually applied for a saved ID.
 *
 * With retro themes allowed this is resolveThemeId(). Otherwise (catalog
 * compiled out, or FEATURE_RETRO_THEMES_ENABLED off) a retro ID falls back to
 * its own light/dark base mode, so a Windows 95 user lands on Light rather
 * than the default Dark; unknown values still fall back to the default.
 */
export function effectiveThemeId(id, retroAllowed = true, allowedThemes = undefined) {
  if (isAlwaysAvailableThemeId(id)) return id
  if (retroAllowed && themeById.has(id) &&
      (allowedThemes === undefined || isThemePermitted(id, retroAllowed, allowedThemes))) return id
  if (isRetroThemeId(id)) return RETRO_THEME_MODES[id]
  return DEFAULT_THEME_ID
}

/** Whether `id` is worth persisting: a base or modern theme, or any known retro ID. */
export function isKnownThemeId(id) {
  return isAlwaysAvailableThemeId(id) || isRetroThemeId(id)
}


// A server-provided policy may only add known, bundled retro identities.
// The base themes are always allowed, including for malformed or absent input;
// modern themes are always permitted and never need to be listed.
export function normalizeAllowedThemes(value) {
  const ids = Array.isArray(value) ? value
    : typeof value === 'string' ? value.split(',') : []
  const allowed = new Set(BASE_ALLOWED_THEMES)
  for (const raw of ids) {
    if (typeof raw !== 'string') continue
    const id = raw.trim().toLowerCase()
    if (isRetroThemeId(id)) allowed.add(id)
  }
  return [...allowed]
}

/** No CSS may apply for an ID that policy, build or runtime excludes. */
export function isThemePermitted(id, retroAllowed = true, allowedThemes = BASE_ALLOWED_THEMES) {
  if (isAlwaysAvailableThemeId(id)) return true
  return Boolean(retroAllowed && getRegisteredTheme(id) &&
    normalizeAllowedThemes(allowedThemes).includes(id))
}
