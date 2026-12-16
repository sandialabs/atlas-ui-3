/**
 * Contrast guarantees of the generated modern themes and accent presets
 * (issue #1308), checked independently of the generator from the CSS that
 * actually ships. The browser check (scripts/check-retro-browser.py) measures
 * the rendered components; this test pins the token-level contract:
 *
 * - text steps, semantic tones, dim text, links and header accents reach
 *   4.5:1 on every surface they sit on (7:1 for the WCAG AAA themes);
 * - notice text reaches the same on its tinted notice fill;
 * - solid accent fills (send button, user bubble) keep their text legible;
 * - focus rings reach 3:1 (WCAG 1.4.11) on panels, controls and page;
 * - nothing in the modern CSS touches the fixed status badge colors.
 */
import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import { ACCENT_PRESETS, ACCENT_THEME_IDS, MODERN_THEMES } from '../themes/modernThemes.generated'

const css = readFileSync('src/themes/modernThemes.generated.css', 'utf8')
const indexCss = readFileSync('src/index.css', 'utf8')

function parseColor(value) {
  const v = value.trim()
  if (v.startsWith('#')) return [1, 3, 5].map(i => parseInt(v.slice(i, i + 2), 16))
  const parts = v.split(/\s+/).map(Number)
  if (parts.length !== 3 || parts.some(n => !Number.isFinite(n))) throw new Error(`Bad color ${value}`)
  return parts
}

function luminance(c) {
  return c.reduce((sum, v, i) => {
    const x = v / 255
    return sum + [0.2126, 0.7152, 0.0722][i] * (x <= 0.04045 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4)
  }, 0)
}

function contrast(a, b) {
  const [x, y] = [luminance(a), luminance(b)].sort((p, q) => q - p)
  return (x + 0.05) / (y + 0.05)
}

function declarations(selector, source = css) {
  const escaped = selector.replace(/[[\]"().*+?^$|\\]/g, '\\$&')
  const match = source.match(new RegExp(`(?:^|\\n)${escaped} \\{([^}]*)\\}`))
  if (!match) throw new Error(`Missing rule ${selector}`)
  return Object.fromEntries([...match[1].matchAll(/--([\w-]+):\s*([^;]+);/g)].map(m => [m[1], m[2]]))
}

function baseVars(mode) {
  const match = indexCss.match(new RegExp(`\\[data-theme="${mode}"\\] \\{([^}]*)\\}`))
  return Object.fromEntries([...match[1].matchAll(/--([\w-]+):\s*([^;]+);/g)].map(m => [m[1], m[2]]))
}

// Merged custom properties for a theme (base gray ramp for Light/Dark).
function themeVars(id) {
  if (id === 'dark' || id === 'light') return baseVars(id)
  return declarations(`[data-atlas-theme="${id}"]`)
}

const MODES = { dark: 'dark', light: 'light', ...Object.fromEntries(MODERN_THEMES.map(t => [t.id, t.mode])) }
const minimumFor = id => (MODERN_THEMES.find(t => t.id === id)?.contrast === 'AAA' ? 7 : 4.5)
const TONES = ['danger', 'warning', 'alert', 'info', 'success', 'agent']

function expectRatio(fg, bg, minimum, label) {
  const ratio = contrast(parseColor(fg), parseColor(bg))
  expect(ratio, `${label}: ${fg} on ${bg} = ${ratio.toFixed(2)}`).toBeGreaterThanOrEqual(minimum)
}

describe.each(MODERN_THEMES.map(t => [t.id]))('modern theme %s', id => {
  const vars = themeVars(id)
  const min = minimumFor(id)
  const gray = step => vars[`gray-${step}`]
  const transcript = [gray(900), gray(800), gray(700)]

  it('declares its base mode and a complete gray ramp', () => {
    expect(css).toContain(`[data-atlas-theme="${id}"] {\n  color-scheme: ${MODES[id]};`)
    for (const step of [50, 100, 200, 300, 400, 500, 600, 700, 800, 900]) expect(gray(step)).toBeTruthy()
  })

  it('keeps every text step legible on page, panel and control surfaces', () => {
    for (const step of [50, 100, 200, 300, 400, 500]) {
      for (const bg of transcript) expectRatio(gray(step), bg, min, `gray-${step}`)
    }
    // Hovered controls (gray-600) still carry body text.
    expectRatio(gray(200), gray(600), min, 'gray-200 on hover')
  })

  it('keeps semantic tones, dim text and notices legible', () => {
    for (const tone of TONES) {
      for (const bg of transcript) expectRatio(vars[`atlas-fg-${tone}`], bg, min, `fg-${tone}`)
      expectRatio(vars[`atlas-notice-${tone}-fg`], vars[`atlas-notice-${tone}-bg`], min, `notice-${tone}`)
    }
    for (const step of [600, 700]) {
      for (const bg of transcript) expectRatio(vars[`atlas-text-gray-${step}`], bg, min, `text-gray-${step}`)
    }
    for (const key of ['keyword', 'string', 'number', 'comment']) {
      expectRatio(vars[`atlas-syntax-${key}`], gray(900), min, `syntax-${key}`)
    }
  })

  if (minimumFor(id) === 7) {
    it('draws explicit 3:1 borders and a 3px focus outline', () => {
      const border = css.match(new RegExp(`\\[data-atlas-theme="${id}"\\] \\{\\n  --atlas-border: (#[0-9a-f]{6});`))[1]
      for (const bg of transcript) expectRatio(border, bg, 3, 'border')
      expect(css).toContain(`:root[data-atlas-theme="${id}"] :focus-visible {\n  outline: 3px solid`)
    })
  }
})

describe('accent colors over every accent-capable theme', () => {
  const cases = ACCENT_THEME_IDS.flatMap(themeId => [
    [themeId, 'theme default'],
    ...ACCENT_PRESETS.map(preset => [themeId, preset.id]),
  ]).filter(([themeId, accent]) => !(accent === 'theme default' && (themeId === 'dark' || themeId === 'light')))

  it('covers Light, Dark and every modern theme, and no retro theme', () => {
    expect(ACCENT_THEME_IDS).toEqual(['dark', 'light', ...MODERN_THEMES.map(t => t.id)])
    expect(css).not.toMatch(/data-atlas-theme="win95"/)
  })

  it.each(cases)('%s with %s accent keeps links, header accents, fills and focus rings accessible',
    (themeId, accent) => {
      const vars = themeVars(themeId)
      const accentVars = accent === 'theme default'
        ? vars : declarations(`[data-atlas-theme="${themeId}"][data-atlas-accent="${accent}"]`)
      const min = minimumFor(themeId)
      const gray = step => vars[`gray-${step}`]
      expectRatio(accentVars['atlas-link'], gray(800), min, 'link on panel')
      expectRatio(accentVars['atlas-link'], gray(900), min, 'link on page')
      expectRatio(accentVars['atlas-header-menu-accent'], gray(800), min, 'header menu accent')
      expectRatio(accentVars['atlas-header-accent'], gray(700), min, 'header accent')
      expectRatio(accentVars['atlas-header-hover-accent'], gray(600), min, 'header hover accent')
      expectRatio(accentVars['atlas-accent-fill-fg'], accentVars['atlas-accent-fill-bg'], min, 'accent fill')
      expectRatio(accentVars['atlas-user-bubble-fg'], accentVars['atlas-user-bubble-bg'], min, 'user bubble')
      for (const step of [900, 800, 700]) {
        expectRatio(accentVars['atlas-focus-ring'], gray(step), 3, `focus ring on gray-${step}`)
      }
    })
})

describe('security and status indicators stay theme-invariant', () => {
  it('never restyles status badges or the compliance banner', () => {
    expect(css).not.toMatch(/atlas-status-|compliance|classification/i)
    const customization = readFileSync('src/themes/theme-customization.css', 'utf8')
    expect(customization).not.toMatch(/atlas-status-|compliance-banner|classification/i)
  })

  it('keeps hover feedback on enabled accent-filled header toggles only', () => {
    const customization = readFileSync('src/themes/theme-customization.css', 'utf8')
    // The accent rule outranks Tailwind's hover:bg-blue-700, so it must ship its own hover shade.
    expect(customization).toMatch(
      /:root\[data-atlas-accent\] \.atlas-theme-header \[class\*="bg-blue-600"\]:not\(:disabled\):hover \{\s*background-color: color-mix\(in srgb, var\(--atlas-accent-fill-bg\) 85%, #000000\);/)
    // Darkening is only safe because every preset fill carries white text.
    const fills = [...css.matchAll(/data-atlas-accent="[a-z]+"\] \{[^}]*--atlas-accent-fill-fg: (#[0-9a-f]{6});/g)].map(m => m[1])
    expect(fills.length).toBe(ACCENT_THEME_IDS.length * ACCENT_PRESETS.length)
    expect(new Set(fills)).toEqual(new Set(['#ffffff']))
  })

  it('loads no remote or executable styling', () => {
    for (const file of ['src/themes/modernThemes.generated.css', 'src/themes/theme-customization.css']) {
      const text = readFileSync(file, 'utf8').replace(/\/\*[\s\S]*?\*\//g, '')
      expect(text).not.toMatch(/url\(|@import|@font-face|expression\(|javascript:/i)
    }
  })
})
