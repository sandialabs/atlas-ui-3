import { describe, expect, it } from 'vitest'
import {
  customizationEditKeys, customizationFromSettings, revalidateThemeSettings,
  THEME_SETTING_KEYS, THEME_SETTINGS_DEFAULTS, themeWorkingContext,
} from '../themes/themeWorkingContext'
import { revalidateWorkingContext, WORKING_CONTEXT_KEYS } from '../utils/workingContext'

describe('theme working-context helpers', () => {
  it('maps the theme and each option to its own setting key', () => {
    expect(THEME_SETTING_KEYS).toEqual(['theme', 'theme_accent', 'theme_density', 'theme_width', 'theme_font'])
    for (const key of THEME_SETTING_KEYS) expect(WORKING_CONTEXT_KEYS).toContain(key)
    expect(themeWorkingContext('nord', { accent: 'rose', density: 'compact', width: 'narrow', font: 'mono' })).toEqual({
      theme: 'nord', theme_accent: 'rose', theme_density: 'compact', theme_width: 'narrow', theme_font: 'mono',
    })
    expect(THEME_SETTINGS_DEFAULTS).toEqual({
      theme: 'dark', theme_accent: 'theme', theme_density: 'comfortable', theme_width: 'full', theme_font: 'theme',
    })
  })

  it('drops an unknown theme id or option value and keeps the valid ones', () => {
    const settings = {
      theme: 'no-such-theme', theme_accent: 'url(https://example.test)', theme_density: 'compact',
      theme_width: 7, theme_font: null, rag_enabled: true,
    }
    revalidateThemeSettings(settings)
    expect(settings).toEqual({ theme_density: 'compact', rag_enabled: true })
    const kept = { theme: 'win95', theme_font: 'theme' }
    revalidateThemeSettings(kept)
    expect(kept).toEqual({ theme: 'win95', theme_font: 'theme' })
    const absent = {}
    revalidateThemeSettings(absent)
    expect(absent).toEqual({})
  })

  it('is applied by the working-context revalidation', () => {
    const { settings } = revalidateWorkingContext({ theme: 'bogus', theme_font: 'serif', theme_width: 'wide' }, {})
    expect(settings.theme).toBeUndefined()
    expect(settings.theme_width).toBeUndefined()
    expect(settings.theme_font).toBe('serif')
  })

  it('reads only recognized option values out of saved settings', () => {
    expect(customizationFromSettings({
      theme: 'nord', theme_accent: 'rose', theme_density: 'huge', theme_width: 'narrow', theme_font: {},
    })).toEqual({ accent: 'rose', width: 'narrow' })
    expect(customizationFromSettings({})).toEqual({})
  })

  it('names every option an update touches, valid or not', () => {
    expect(customizationEditKeys({ font: 'mono', density: 'compact' })).toEqual(['theme_density', 'theme_font'])
    // An unrecognized value resets the option to its default: still an edit.
    expect(customizationEditKeys({ font: 'not-a-font' })).toEqual(['theme_font'])
    expect(customizationEditKeys({ unknown: 'x' })).toEqual([])
    for (const update of [null, undefined, 'mono', ['font']]) expect(customizationEditKeys(update)).toEqual([])
  })
})
