/**
 * Build-time (VITE_FEATURE_RETRO_THEMES) and run-time
 * (FEATURE_RETRO_THEMES_ENABLED -> features.retro_themes) gates for the Retro
 * Design System gallery (issue #1119, maintainer request on PR #1175).
 */
import { readFileSync, readdirSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { execFileSync } from 'node:child_process'
import { act, render, screen } from '@testing-library/react'
import { useEffect } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import SettingsPanel from '../components/SettingsPanel'
import { ThemeProvider, useTheme } from '../contexts/ThemeContext'
import { useChat } from '../contexts/ChatContext'
import {
  MODERN_THEMES, THEME_REGISTRY, effectiveThemeId, isKnownThemeId, RETRO_THEMES_IN_BUILD,
} from '../themes/themeRegistry'
import { RETRO_THEME_MODES } from '../themes/retroThemeModes.generated'
import * as disabledModule from '../themes/retro/retroThemes.disabled'
import * as enabledModule from '../themes/retro/retroThemes.enabled'
import { retroThemesBuildEnabled, retroThemesModulePath } from '../themes/retro/retroThemesBuildFlag'
import { RETRO_CSS_SOURCES } from '../themes/retro/retroCssSplit'

vi.mock('../contexts/ChatContext', () => ({ useChat: vi.fn() }))
vi.mock('../hooks/useGlobusAuth', () => ({
  useGlobusAuth: () => ({
    authStatus: null, loading: false, error: null, fetchAuthStatus: vi.fn(),
    login: vi.fn(), logout: vi.fn(), isAuthenticated: false,
  }),
}))
vi.mock('../contexts/MarketplaceContext', () => ({
  useMarketplace: () => ({ isComplianceAccessible: () => true }),
}))
vi.mock('../components/ToolsPanel', () => ({ default: () => <div>tools</div> }))
vi.mock('../components/DataSourcesSelector', () => ({ default: () => <div>sources</div> }))
vi.mock('../components/admin/AdminQuickPanel', () => ({ default: () => <div>admin</div> }))
vi.mock('../components/PromptManager', () => ({ default: () => <div>prompts</div> }))

// Mirrors App.jsx's RetroThemeFeatureBridge with a controllable value.
function RuntimeFlag({ value }) {
  const { setRetroThemesEnabled } = useTheme()
  useEffect(() => { setRetroThemesEnabled(value) }, [value, setRetroThemesEnabled])
  return null
}
function ActiveTheme() {
  const { theme, selectedTheme } = useTheme()
  return <output data-testid="active-theme" data-selected={selectedTheme}>{theme}</output>
}
function renderSettings(runtimeFlag) {
  useChat.mockReturnValue({
    settings: { autoApproveTools: false }, updateSettings: vi.fn(),
    features: {}, agentModeAvailable: false, isInAdminGroup: false,
  })
  return render(
    <ThemeProvider>
      <RuntimeFlag value={runtimeFlag} />
      <ActiveTheme />
      <SettingsPanel isOpen onClose={vi.fn()} initialTab="general" />
    </ThemeProvider>,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  document.documentElement.removeAttribute('data-theme')
  document.documentElement.removeAttribute('data-atlas-theme')
  const policy = document.createElement('script')
  policy.id = 'test-theme-admin-policy'
  policy.setAttribute('data-allowed-themes', THEME_REGISTRY.map(theme => theme.id).join(','))
  document.head.appendChild(policy)
})
afterEach(() => document.getElementById('test-theme-admin-policy')?.remove())

describe('VITE_FEATURE_RETRO_THEMES build flag', () => {
  it('defaults on; only the literal "false" compiles the catalog out', () => {
    expect(retroThemesBuildEnabled({})).toBe(true)
    expect(retroThemesBuildEnabled({ VITE_FEATURE_RETRO_THEMES: 'true' })).toBe(true)
    expect(retroThemesBuildEnabled({ VITE_FEATURE_RETRO_THEMES: '' })).toBe(true)
    expect(retroThemesBuildEnabled({ VITE_FEATURE_RETRO_THEMES: 'false' })).toBe(false)
    expect(retroThemesBuildEnabled({ VITE_FEATURE_RETRO_THEMES: ' FALSE ' })).toBe(false)
  })

  it('resolves .env/.env.local with Vite mode loading and honors shell override', () => {
    const dir = mkdtempSync(join(tmpdir(), 'atlas-retro-env-'))
    try {
      writeFileSync(join(dir, '.env'), 'VITE_FEATURE_RETRO_THEMES=true\n')
      writeFileSync(join(dir, '.env.local'), 'VITE_FEATURE_RETRO_THEMES=false\n')
      // Run Vite's env loader in Node: Vitest's jsdom TextEncoder/Uint8Array
      // globals are intentionally incompatible with esbuild in this process.
      const env = { ...process.env }
      delete env.VITE_FEATURE_RETRO_THEMES
      const result = execFileSync(process.execPath, [
        '--input-type=module', '-e',
        "import {loadEnv} from 'vite'; process.stdout.write(JSON.stringify(loadEnv('production', process.argv[1], 'VITE_')))",
        dir,
      ], { cwd: process.cwd(), encoding: 'utf8', env })
      const loaded = JSON.parse(result)
      expect(loaded.VITE_FEATURE_RETRO_THEMES).toBe('false')
      expect(retroThemesBuildEnabled(loaded)).toBe(false)
      expect(retroThemesBuildEnabled({
        ...loaded, VITE_FEATURE_RETRO_THEMES: 'true',
      })).toBe(true)
      const config = readFileSync('vite.config.js', 'utf8')
      expect(config).toContain('loadEnv(mode,')
      expect(config).toContain('retroThemesBuildEnabled({ ...env, ...process.env })')
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })

  it('aliases @atlas/retro-themes to the enabled or the empty module', () => {
    expect(retroThemesModulePath(true)).toMatch(/retroThemes\.enabled\.js$/)
    expect(retroThemesModulePath(false)).toMatch(/retroThemes\.disabled\.js$/)
    const vite = readFileSync('vite.config.js', 'utf8')
    expect(vite).toContain("'@atlas/retro-themes': retroThemesModulePath(retroThemesEnabled)")
  })

  it('the compiled-out module ships no catalog and imports no stylesheet', () => {
    expect(disabledModule.RETRO_CATALOG).toEqual([])
    expect(disabledModule.RETRO_THEMES_BUILT).toBe(false)
    const source = readFileSync('src/themes/retro/retroThemes.disabled.js', 'utf8')
    expect(source).not.toMatch(/\bimport\b/)
    expect(enabledModule.RETRO_CATALOG).toHaveLength(53)
    expect(enabledModule.RETRO_THEMES_BUILT).toBe(true)
  })

  it('bundles no retro stylesheet: they load per theme from /assets/retro/', () => {
    // retroCssPlugin splits these three into /assets/retro/<id>.css, emitted
    // only when VITE_FEATURE_RETRO_THEMES is on; no module may import them.
    const sheets = ['tokens.css', 'retroCatalog.generated.css', 'retroChrome.generated.css']
    expect(RETRO_CSS_SOURCES.map(path => path.split('/').pop())).toEqual(sheets)
    const sources = readdirSync('src', { recursive: true })
      .filter(file => /\.(jsx?|css)$/.test(file) && !file.startsWith('test'))
    expect(sources).toContain('main.jsx')
    for (const file of sources) {
      const text = readFileSync(`src/${file}`, 'utf8')
      for (const sheet of sheets) {
        expect(text, `src/${file} must not import ${sheet}`).not.toMatch(
          new RegExp(`(import|@import)\\s+(url\\()?['"][^'"]*${sheet.replace('.', '\\.')}['"]`))
      }
    }
    expect(readFileSync('vite.config.js', 'utf8')).toContain('retroCssPlugin(retroThemesEnabled)')
    // Dark/Light content aliases stay in every build.
    expect(readFileSync('src/main.jsx', 'utf8')).toContain("import './themes/baseThemes.generated.css'")
  })

  it('this test build includes the catalog (70 registered themes: 2 base, 15 modern, 53 retro)', () => {
    expect(RETRO_THEMES_IN_BUILD).toBe(true)
    expect(THEME_REGISTRY).toHaveLength(70)
  })
})

describe('saved theme fallback', () => {
  it('maps every retro ID to its own base mode when retro themes are unavailable', () => {
    expect(Object.keys(RETRO_THEME_MODES)).toHaveLength(53)
    for (const [id, mode] of Object.entries(RETRO_THEME_MODES)) {
      expect(effectiveThemeId(id, true)).toBe(id)
      expect(effectiveThemeId(id, false)).toBe(mode)
      expect(isKnownThemeId(id)).toBe(true)
    }
    expect(effectiveThemeId('light', false)).toBe('light')
    expect(effectiveThemeId('dark', false)).toBe('dark')
    for (const bad of [null, '', 'removed-theme', '__proto__', 'constructor']) {
      expect(effectiveThemeId(bad, false)).toBe('dark')
      expect(effectiveThemeId(bad, true)).toBe('dark')
      expect(isKnownThemeId(bad)).toBe(false)
    }
  })
})

describe('FEATURE_RETRO_THEMES_ENABLED run-time flag', () => {
  it('shows the gallery when the server enables it', () => {
    renderSettings(true)
    expect(screen.getByRole('group', { name: 'Registered interface themes' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Switch to light mode/ })).toBeInTheDocument()
  })

  it('hides the retro section but keeps Light/Dark and the modern tier when the server disables it', () => {
    renderSettings(false)
    expect(screen.getByRole('group', { name: 'Registered interface themes' })).toBeInTheDocument()
    expect(screen.queryByRole('radio', { name: 'Windows 95' })).not.toBeInTheDocument()
    expect(screen.queryByRole('group', { name: 'Retro' })).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'NovusGFX Retro Design System' })).not.toBeInTheDocument()
    expect(screen.getByRole('radio', { name: 'Nord' })).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: 'High Contrast Dark' })).toBeInTheDocument()
    expect(screen.getAllByRole('radio')).toHaveLength(2 + MODERN_THEMES.length)
    expect(screen.getByRole('button', { name: /Switch to light mode/ })).toBeInTheDocument()
  })

  it('falls a saved retro theme back to its base mode and restores it when re-enabled', () => {
    localStorage.setItem('atlas-theme', 'windows-xp-luna')
    const { rerender } = renderSettings(false)
    expect(screen.getByTestId('active-theme')).toHaveTextContent('light')
    expect(document.documentElement.getAttribute('data-atlas-theme')).toBe('light')
    expect(document.documentElement.getAttribute('data-theme')).toBe('light')
    // The user's choice survives so turning the feature back on restores it.
    expect(localStorage.getItem('atlas-theme')).toBe('windows-xp-luna')
    expect(screen.getByText(/Currently using Light theme/)).toBeInTheDocument()

    rerender(
      <ThemeProvider>
        <RuntimeFlag value={true} />
        <ActiveTheme />
        <SettingsPanel isOpen onClose={vi.fn()} initialTab="general" />
      </ThemeProvider>,
    )
    expect(screen.getByTestId('active-theme')).toHaveTextContent('windows-xp-luna')
    expect(document.documentElement.getAttribute('data-atlas-theme')).toBe('windows-xp-luna')
  })

  it('a dark retro theme falls back to Dark, not the Light default of light retro themes', () => {
    localStorage.setItem('atlas-theme', 'crt-phosphor')
    renderSettings(false)
    expect(screen.getByTestId('active-theme')).toHaveTextContent('dark')
  })

  it('trusts the flag the backend stamped on the bootstrap tag over a stale cache', () => {
    const tag = document.createElement('script')
    tag.setAttribute('data-retro-runtime', 'false')
    document.head.appendChild(tag)
    try {
      localStorage.setItem('atlas-theme', 'beos')
      localStorage.setItem('chatui-config-cache', JSON.stringify({ features: { retro_themes: true } }))
      // useChat's features replay the stale cache (true) before /api/config
      // answers; the stamp still wins, so the retro theme never applies.
      renderSettings(true)
      expect(screen.getByTestId('active-theme')).toHaveTextContent('light')
      expect(document.documentElement.getAttribute('data-atlas-theme')).toBe('light')
    } finally {
      tag.remove()
    }
  })

  it('starts from the cached config so first paint and React agree before /api/config answers', () => {
    localStorage.setItem('atlas-theme', 'beos')
    localStorage.setItem('chatui-config-cache', JSON.stringify({ features: { retro_themes: false } }))
    renderSettings(undefined)
    expect(screen.getByTestId('active-theme')).toHaveTextContent('light')
  })

  it('ignores a config without the field (older backend) instead of hiding the gallery', () => {
    localStorage.setItem('atlas-theme', 'beos')
    renderSettings(undefined)
    expect(screen.getByTestId('active-theme')).toHaveTextContent('beos')
  })

  it('switching the runtime flag off live moves the document off the retro theme', () => {
    localStorage.setItem('atlas-theme', 'win95')
    function Harness() {
      const { setRetroThemesEnabled, theme } = useTheme()
      return (
        <>
          <output data-testid="t">{theme}</output>
          <button type="button" onClick={() => setRetroThemesEnabled(false)}>off</button>
        </>
      )
    }
    render(<ThemeProvider><Harness /></ThemeProvider>)
    expect(screen.getByTestId('t')).toHaveTextContent('win95')
    act(() => { screen.getByRole('button', { name: 'off' }).click() })
    expect(screen.getByTestId('t')).toHaveTextContent('light')
    expect(document.documentElement.getAttribute('data-atlas-theme')).toBe('light')
  })
})


describe('ATLAS_ALLOWED_THEMES run-time administrator policy', () => {
  it('hides denied themes and falls back without destroying saved preference', () => {
    document.getElementById('test-theme-admin-policy')
      .setAttribute('data-allowed-themes', 'dark,light,windows-xp-luna')
    localStorage.setItem('atlas-theme', 'win95')
    renderSettings(true)
    expect(screen.getByTestId('active-theme')).toHaveTextContent('light')
    expect(document.documentElement.getAttribute('data-atlas-theme')).toBe('light')
    expect(screen.queryByRole('radio', { name: 'Windows 95' })).not.toBeInTheDocument()
    expect(screen.getByRole('radio', { name: 'Windows XP Luna' })).toBeInTheDocument()
    // Light, Dark, the always-available modern tier and the one allowed retro theme.
    expect(screen.getAllByRole('radio')).toHaveLength(3 + MODERN_THEMES.length)
    expect(localStorage.getItem('atlas-theme')).toBe('win95')
  })

  it('rejects injected setTheme calls when the target is not permitted', () => {
    document.getElementById('test-theme-admin-policy')
      .setAttribute('data-allowed-themes', 'dark,light')
    function Attempt() {
      const { setTheme, theme } = useTheme()
      return <><output data-testid="chosen">{theme}</output>
        <button onClick={() => setTheme('win95')}>Unauthorized selection</button></>
    }
    render(<ThemeProvider><Attempt /></ThemeProvider>)
    act(() => { screen.getByRole('button', { name: 'Unauthorized selection' }).click() })
    expect(screen.getByTestId('chosen')).toHaveTextContent('dark')
    expect(localStorage.getItem('atlas-theme')).toBe('dark')
  })

  it('does not trust a stale cached policy over the current server stamp', () => {
    document.getElementById('test-theme-admin-policy')
      .setAttribute('data-allowed-themes', 'dark,light')
    localStorage.setItem('atlas-theme', 'win95')
    localStorage.setItem('chatui-config-cache', JSON.stringify({
      features: { retro_themes: true, allowed_themes: ['dark', 'light', 'win95'] },
    }))
    renderSettings(true)
    expect(screen.getByTestId('active-theme')).toHaveTextContent('light')
    expect(screen.queryByRole('radio', { name: 'Windows 95' })).not.toBeInTheDocument()
  })

  it('updates allowed choices from the bridge when no authoritative stamp exists', () => {
    document.getElementById('test-theme-admin-policy')?.remove()
    localStorage.setItem('atlas-theme', 'win95')
    function PolicyBridge({ value }) {
      const { setAllowedThemes } = useTheme()
      useEffect(() => { setAllowedThemes(value) }, [setAllowedThemes, value])
      return null
    }
    const { rerender } = render(<ThemeProvider>
      <PolicyBridge value={['dark', 'light', 'win95']} />
      <ActiveTheme />
    </ThemeProvider>)
    expect(screen.getByTestId('active-theme')).toHaveTextContent('win95')
    rerender(<ThemeProvider>
      <PolicyBridge value={['dark', 'light']} />
      <ActiveTheme />
    </ThemeProvider>)
    expect(screen.getByTestId('active-theme')).toHaveTextContent('light')
    expect(localStorage.getItem('atlas-theme')).toBe('win95')
  })
})
