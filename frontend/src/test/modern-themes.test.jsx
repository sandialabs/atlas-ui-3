/**
 * Modern, non-retro theme tier and safe customization (issue #1308).
 */
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { ThemeProvider, useTheme } from '../contexts/ThemeContext'
import ThemePicker from '../themes/ThemePicker'
import {
  MODERN_THEMES, THEME_GROUPS, THEME_REGISTRY, effectiveThemeId, isKnownThemeId,
  isThemePermitted, normalizeAllowedThemes, themeGroup,
} from '../themes/themeRegistry'
import { ACCENT_PRESETS, ACCENT_THEME_IDS } from '../themes/modernThemes.generated'
import {
  CUSTOMIZATION_KEYS, CUSTOMIZATION_OPTIONS, CUSTOMIZATION_STORAGE_KEY, DEFAULT_CUSTOMIZATION,
  applyCustomization, readCustomization,
  sanitizeCustomization,
} from '../themes/themeCustomization'

const REQUIRED = ['oled-black', 'warm-paper', 'high-contrast-dark', 'high-contrast-light', 'nord',
  'catppuccin-mocha', 'catppuccin-latte']
const ROOT_ATTRS = ['data-atlas-accent', 'data-atlas-density', 'data-atlas-width', 'data-atlas-font']

function clearRoot() {
  for (const name of ['data-theme', 'data-atlas-theme', ...ROOT_ATTRS]) {
    document.documentElement.removeAttribute(name)
  }
}

function ActiveTheme() {
  const { theme } = useTheme()
  return <output data-testid="active">{theme}</output>
}

function RetroOff() {
  const { setRetroThemesEnabled } = useTheme()
  return <button type="button" onClick={() => setRetroThemesEnabled(false)}>retro off</button>
}

beforeEach(() => {
  localStorage.clear()
  clearRoot()
})
afterEach(() => {
  localStorage.clear()
  clearRoot()
})

describe('modern theme registry', () => {
  it('ships the required modern and accessibility themes outside the retro catalog', () => {
    const ids = MODERN_THEMES.map(theme => theme.id)
    for (const id of REQUIRED) expect(ids).toContain(id)
    for (const entry of MODERN_THEMES) {
      expect(entry.reference).toBeUndefined()
      expect(['Modern', 'Accessibility']).toContain(entry.group)
      expect(['dark', 'light']).toContain(entry.mode)
      for (const color of Object.values(entry.preview)) expect(color).toMatch(/^#[0-9a-f]{6}$/)
    }
    expect(MODERN_THEMES.find(t => t.id === 'high-contrast-dark').contrast).toBe('AAA')
  })

  it('keeps modern themes available with retro off and a Light/Dark-only allowlist', () => {
    for (const { id } of MODERN_THEMES) {
      expect(isKnownThemeId(id)).toBe(true)
      expect(isThemePermitted(id, false, ['dark', 'light'])).toBe(true)
      expect(effectiveThemeId(id, false, ['dark', 'light'])).toBe(id)
    }
    // The administrator allowlist stays a retro-only policy.
    expect(normalizeAllowedThemes('dark,light,nord,win95')).toEqual(['dark', 'light', 'win95'])
  })

  it('groups every registered theme into Standard, Modern, Accessibility or Retro', () => {
    expect(THEME_GROUPS).toEqual(['Standard', 'Modern', 'Accessibility', 'Retro'])
    for (const entry of THEME_REGISTRY) expect(THEME_GROUPS).toContain(themeGroup(entry))
    expect(themeGroup(THEME_REGISTRY.find(t => t.id === 'dark'))).toBe('Standard')
    expect(themeGroup(THEME_REGISTRY.find(t => t.id === 'win95'))).toBe('Retro')
  })
})

describe('ThemePicker groups', () => {
  it('renders one radiogroup sectioned in tier order', () => {
    const policy = document.createElement('script')
    policy.setAttribute('data-allowed-themes', 'dark,light,win95')
    document.head.appendChild(policy)
    render(<ThemeProvider><ThemePicker /></ThemeProvider>)
    policy.remove()
    const radiogroup = screen.getByRole('radiogroup', { name: 'Interface theme' })
    const headings = within(radiogroup).getAllByRole('heading').map(h => h.textContent)
    expect(headings).toEqual(['Standard', 'Modern', 'Accessibility', 'Retro'])
    expect(within(screen.getByRole('group', { name: 'Modern' })).getByRole('radio', { name: 'Nord' }))
      .toBeInTheDocument()
    expect(within(screen.getByRole('group', { name: 'Accessibility' }))
      .getByRole('radio', { name: 'High Contrast Light' })).toBeInTheDocument()
    // All radios share one name so arrow keys move across sections.
    const names = new Set(screen.getAllByRole('radio').map(radio => radio.name))
    expect([...names]).toEqual(['atlas-interface-theme'])
  })

  it('selects and persists a modern theme while retro themes are off', () => {
    render(<ThemeProvider><RetroOff /><ActiveTheme /><ThemePicker /></ThemeProvider>)
    fireEvent.click(screen.getByRole('button', { name: 'retro off' }))
    expect(screen.queryByRole('group', { name: 'Retro' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('radio', { name: 'Warm Paper' }))
    expect(screen.getByTestId('active')).toHaveTextContent('warm-paper')
    expect(document.documentElement.getAttribute('data-atlas-theme')).toBe('warm-paper')
    expect(document.documentElement.getAttribute('data-theme')).toBe('light')
    expect(localStorage.getItem('atlas-theme')).toBe('warm-paper')
  })

  it('filters modern themes by the shared category select', () => {
    render(<ThemeProvider><ThemePicker /></ThemeProvider>)
    fireEvent.change(screen.getByRole('combobox', { name: 'Design category' }),
      { target: { value: 'Accessibility' } })
    expect(screen.getAllByRole('radio')).toHaveLength(
      MODERN_THEMES.filter(t => t.group === 'Accessibility').length)
    expect(screen.getAllByRole('heading').map(h => h.textContent)).toEqual(['Accessibility'])
  })
})

describe('safe customization values', () => {
  it('drops unknown keys, non-enum values and CSS-looking input', () => {
    expect(sanitizeCustomization({
      accent: 'red; background:url(https://x.invalid)', density: 'compact', width: 'huge',
      font: 'Comic Sans', __proto__: { accent: 'rose' }, extra: 'x',
    })).toEqual({ ...DEFAULT_CUSTOMIZATION, density: 'compact' })
    expect(sanitizeCustomization(null)).toEqual(DEFAULT_CUSTOMIZATION)
    expect(sanitizeCustomization(['rose'])).toEqual(DEFAULT_CUSTOMIZATION)
    expect(sanitizeCustomization({ accent: '#ff0000' }).accent).toBe('theme')
  })

  it('reads tampered or malformed storage as defaults', () => {
    localStorage.setItem(CUSTOMIZATION_STORAGE_KEY, '{not json')
    expect(readCustomization()).toEqual(DEFAULT_CUSTOMIZATION)
    localStorage.setItem(CUSTOMIZATION_STORAGE_KEY, JSON.stringify({ accent: 'violet', font: 'serif' }))
    expect(readCustomization()).toEqual({ ...DEFAULT_CUSTOMIZATION, accent: 'violet', font: 'serif' })
  })

  it('only sets the accent attribute on themes with generated accent rules', () => {
    const root = document.documentElement
    applyCustomization(root, { accent: 'rose', density: 'compact' }, 'win95')
    expect(root.hasAttribute('data-atlas-accent')).toBe(false)
    expect(root.getAttribute('data-atlas-density')).toBe('compact')
    applyCustomization(root, { accent: 'rose' }, 'nord')
    expect(root.getAttribute('data-atlas-accent')).toBe('rose')
    expect(root.hasAttribute('data-atlas-density')).toBe(false)
  })
})

describe('customization controls', () => {
  it('applies and persists accent, density, width and font next to the theme ID', () => {
    render(<ThemeProvider><ThemePicker /></ThemeProvider>)
    const root = document.documentElement
    fireEvent.change(screen.getByRole('combobox', { name: 'Accent color' }), { target: { value: 'emerald' } })
    fireEvent.change(screen.getByRole('combobox', { name: 'Density' }), { target: { value: 'compact' } })
    fireEvent.change(screen.getByRole('combobox', { name: 'Message width' }), { target: { value: 'narrow' } })
    fireEvent.change(screen.getByRole('combobox', { name: 'Body font' }), { target: { value: 'readable' } })
    expect(root.getAttribute('data-atlas-accent')).toBe('emerald')
    expect(root.getAttribute('data-atlas-density')).toBe('compact')
    expect(root.getAttribute('data-atlas-width')).toBe('narrow')
    expect(root.getAttribute('data-atlas-font')).toBe('readable')
    expect(JSON.parse(localStorage.getItem(CUSTOMIZATION_STORAGE_KEY))).toEqual({
      accent: 'emerald', density: 'compact', width: 'narrow', font: 'readable',
    })
    expect(localStorage.getItem('atlas-theme')).toBe('dark')

    // Back to defaults removes the attributes and the stored record.
    for (const [name, value] of [['Accent color', 'theme'], ['Density', 'comfortable'],
      ['Message width', 'full'], ['Body font', 'theme']]) {
      fireEvent.change(screen.getByRole('combobox', { name }), { target: { value } })
    }
    for (const attr of ROOT_ATTRS) expect(root.hasAttribute(attr)).toBe(false)
    expect(localStorage.getItem(CUSTOMIZATION_STORAGE_KEY)).toBeNull()
  })

  it('keeps a saved accent but disables it while a retro theme is applied', () => {
    localStorage.setItem(CUSTOMIZATION_STORAGE_KEY, JSON.stringify({ accent: 'amber' }))
    localStorage.setItem('atlas-theme', 'win95')
    const policy = document.createElement('script')
    policy.setAttribute('data-allowed-themes', 'dark,light,win95')
    document.head.appendChild(policy)
    try {
      render(<ThemeProvider><ActiveTheme /><ThemePicker /></ThemeProvider>)
      expect(screen.getByTestId('active')).toHaveTextContent('win95')
      expect(document.documentElement.hasAttribute('data-atlas-accent')).toBe(false)
      expect(screen.getByRole('combobox', { name: 'Accent color' })).toBeDisabled()
      act(() => { fireEvent.click(screen.getByRole('radio', { name: 'Solarized Dark' })) })
      expect(document.documentElement.getAttribute('data-atlas-accent')).toBe('amber')
      expect(screen.getByRole('combobox', { name: 'Accent color' })).not.toBeDisabled()
    } finally {
      policy.remove()
    }
  })
})

const bootstrap = readFileSync('public/theme-bootstrap.js', 'utf8')

function firstPaint(storage, { retroBuild = 'true', runtime = 'false', allowed = 'dark,light' } = {}) {
  const attributes = {}
  runInNewContext(bootstrap, {
    setTimeout() { return 0 },
    clearTimeout() {},
    localStorage: { getItem: key => storage[key] ?? null },
    document: {
      currentScript: {
        getAttribute: name => ({
          'data-retro-themes': retroBuild, 'data-retro-runtime': runtime,
          'data-allowed-themes': allowed, 'data-retro-css': null,
        })[name] ?? null,
      },
      documentElement: { style: {}, setAttribute(key, value) { attributes[key] = value } },
      readyState: 'complete',
      createElement() { throw new Error('no stylesheet expected') },
      head: { appendChild() { throw new Error('no stylesheet expected') } },
    },
  })
  return attributes
}

describe('first paint for modern themes and customization', () => {
  it.each(MODERN_THEMES)('restores $id with retro off and a Light/Dark-only allowlist', ({ id, mode }) => {
    expect(firstPaint({ 'atlas-theme': id }, { retroBuild: 'false' }))
      .toEqual({ 'data-theme': mode, 'data-atlas-theme': id })
  })

  it('copies only validated customization values before React mounts', () => {
    const attrs = firstPaint({
      'atlas-theme': 'nord',
      [CUSTOMIZATION_STORAGE_KEY]: JSON.stringify({
        accent: 'violet', density: 'compact', width: 'narrow', font: 'x;color:red',
      }),
    })
    expect(attrs).toEqual({
      'data-theme': 'dark', 'data-atlas-theme': 'nord', 'data-atlas-accent': 'violet',
      'data-atlas-density': 'compact', 'data-atlas-width': 'narrow',
    })
  })

  it('never sets an accent for a retro theme and survives malformed storage', () => {
    expect(firstPaint({ 'atlas-theme': 'win95', [CUSTOMIZATION_STORAGE_KEY]: '{"accent":"rose"}' },
      { runtime: 'true', allowed: 'dark,light,win95' }))
      .toEqual({ 'data-theme': 'light', 'data-atlas-theme': 'win95' })
    expect(firstPaint({ 'atlas-theme': 'oled-black', [CUSTOMIZATION_STORAGE_KEY]: '[[' }))
      .toEqual({ 'data-theme': 'dark', 'data-atlas-theme': 'oled-black' })
  })

  it('accepts exactly the runtime non-default enum values for every customization key', () => {
    const match = bootstrap.match(/var choices = (\{.*?\});/)
    expect(match).not.toBeNull()
    const choices = JSON.parse(match[1])
    expect(Object.keys(choices).sort()).toEqual([...CUSTOMIZATION_KEYS].sort())
    for (const key of CUSTOMIZATION_KEYS) {
      expect(choices[key], key).toEqual(CUSTOMIZATION_OPTIONS[key].slice(1).map(option => option.id))
    }
  })

  it('offers the same accent presets and accent themes as the runtime', () => {
    expect(bootstrap).toContain(JSON.stringify(ACCENT_PRESETS.map(p => p.id)))
    for (const id of ACCENT_THEME_IDS) expect(bootstrap).toContain(`"${id}":true`)
  })
})
