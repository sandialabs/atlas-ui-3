/**
 * Safe, token-based theme customization (issue #1308).
 *
 * A user may layer a small set of preferences over the selected theme:
 * an accent preset, layout density, message column width and body font.
 * Every value is a member of a fixed enum; nothing a user types (or that a
 * tampered localStorage holds) can become CSS. Each choice is applied as a
 * data-atlas-* attribute on <html>, and only stylesheets bundled at build
 * time react to those attributes (modernThemes.generated.css for accents,
 * theme-customization.css for the layout and font options).
 *
 * Stored next to the theme ID ('atlas-theme') under its own key. The
 * first-paint bootstrap (public/theme-bootstrap.js, generated) applies the
 * same validated attributes before React mounts.
 */
import { ACCENT_PRESETS, ACCENT_THEME_IDS } from './modernThemes.generated'

export const CUSTOMIZATION_STORAGE_KEY = 'atlas-theme-customization'

// 'theme' / the first value of each list is the default: no attribute set.
export const CUSTOMIZATION_OPTIONS = Object.freeze({
  accent: Object.freeze([
    Object.freeze({ id: 'theme', name: 'Theme default' }),
    ...ACCENT_PRESETS,
  ]),
  density: Object.freeze([
    Object.freeze({ id: 'comfortable', name: 'Comfortable' }),
    Object.freeze({ id: 'compact', name: 'Compact' }),
  ]),
  width: Object.freeze([
    Object.freeze({ id: 'full', name: 'Full width' }),
    Object.freeze({ id: 'narrow', name: 'Narrow reading column' }),
  ]),
  font: Object.freeze([
    Object.freeze({ id: 'theme', name: 'Theme default' }),
    Object.freeze({ id: 'sans', name: 'System sans' }),
    Object.freeze({ id: 'serif', name: 'Editorial serif' }),
    Object.freeze({ id: 'mono', name: 'Monospace' }),
    Object.freeze({ id: 'readable', name: 'Readable (relaxed spacing)' }),
  ]),
})

export const CUSTOMIZATION_KEYS = Object.freeze(Object.keys(CUSTOMIZATION_OPTIONS))

export const DEFAULT_CUSTOMIZATION = Object.freeze(Object.fromEntries(
  CUSTOMIZATION_KEYS.map(key => [key, CUSTOMIZATION_OPTIONS[key][0].id]),
))

const accentThemes = new Set(ACCENT_THEME_IDS)

/** Whether an accent preset may apply over this theme (retro themes keep theirs). */
export function themeSupportsAccent(themeId) {
  return accentThemes.has(themeId)
}

export function isCustomizationOption(key, value) {
  return typeof value === 'string' && CUSTOMIZATION_OPTIONS[key].some(option => option.id === value)
}

/** Keep only known keys with enum values; everything else falls back to the default. */
export function sanitizeCustomization(value) {
  const source = value && typeof value === 'object' && !Array.isArray(value) ? value : {}
  return Object.freeze(Object.fromEntries(CUSTOMIZATION_KEYS.map(key => [
    key,
    Object.prototype.hasOwnProperty.call(source, key) && isCustomizationOption(key, source[key])
      ? source[key] : DEFAULT_CUSTOMIZATION[key],
  ])))
}

export function readCustomization() {
  try {
    return sanitizeCustomization(JSON.parse(localStorage.getItem(CUSTOMIZATION_STORAGE_KEY) || 'null'))
  } catch {
    return DEFAULT_CUSTOMIZATION
  }
}

export function writeCustomization(value) {
  const clean = sanitizeCustomization(value)
  try {
    const changed = CUSTOMIZATION_KEYS.some(key => clean[key] !== DEFAULT_CUSTOMIZATION[key])
    if (changed) localStorage.setItem(CUSTOMIZATION_STORAGE_KEY, JSON.stringify(clean))
    else localStorage.removeItem(CUSTOMIZATION_STORAGE_KEY)
  } catch {
    // Storage-denied contexts keep the preference for this session only.
  }
  return clean
}

/**
 * Mirror the preferences onto <html>. Default values remove the attribute,
 * and the accent is only set for themes that have generated accent rules.
 */
export function applyCustomization(root, value, themeId) {
  const clean = sanitizeCustomization(value)
  for (const key of CUSTOMIZATION_KEYS) {
    const attribute = `data-atlas-${key}`
    const active = clean[key] !== DEFAULT_CUSTOMIZATION[key] &&
      (key !== 'accent' || themeSupportsAccent(themeId))
    if (active) root.setAttribute(attribute, clean[key])
    else root.removeAttribute(attribute)
  }
}
