import { DEFAULT_THEME_ID, isKnownThemeId } from './themeRegistry'
import { CUSTOMIZATION_KEYS, DEFAULT_CUSTOMIZATION, isCustomizationOption } from './themeCustomization'

const settingKey = key => `theme_${key}`
export const THEME_SETTING_KEYS = ['theme', ...CUSTOMIZATION_KEYS.map(settingKey)]

// Each option is a separate PATCH key so editing (or clearing) one option
// cannot overwrite a different option changed on another device.
export function themeWorkingContext(theme, customization) {
  return {
    theme,
    ...Object.fromEntries(CUSTOMIZATION_KEYS.map(key => [settingKey(key), customization[key]])),
  }
}

export const THEME_SETTINGS_DEFAULTS = Object.freeze(themeWorkingContext(DEFAULT_THEME_ID, DEFAULT_CUSTOMIZATION))

export function revalidateThemeSettings(settings) {
  if ('theme' in settings && !isKnownThemeId(settings.theme)) delete settings.theme
  for (const key of CUSTOMIZATION_KEYS) {
    const setting = settingKey(key)
    if (setting in settings && !isCustomizationOption(key, settings[setting])) delete settings[setting]
  }
}

export function customizationFromSettings(settings) {
  return Object.fromEntries(CUSTOMIZATION_KEYS
    .filter(key => isCustomizationOption(key, settings[settingKey(key)]))
    .map(key => [key, settings[settingKey(key)]]))
}

// Every option a partial update names is edited: a recognized value is set,
// and anything else resets that option to its default (sanitizeCustomization).
export function customizationEditKeys(update) {
  const source = update && typeof update === 'object' && !Array.isArray(update) ? update : {}
  return CUSTOMIZATION_KEYS
    .filter(key => Object.prototype.hasOwnProperty.call(source, key))
    .map(settingKey)
}
