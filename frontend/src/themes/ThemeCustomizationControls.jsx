import { useTheme } from '../contexts/ThemeContext'
import { CUSTOMIZATION_OPTIONS } from './themeCustomization'

const FIELDS = [
  { key: 'accent', label: 'Accent color' },
  { key: 'density', label: 'Density' },
  { key: 'width', label: 'Message width' },
  { key: 'font', label: 'Body font' },
]

/**
 * Safe personalization over the selected theme (issue #1308). Each control is
 * a native <select> over a fixed, build-time option list (the same labelled
 * select pattern as the gallery's category filter); values are validated
 * again in ThemeContext before they touch the document.
 */
export default function ThemeCustomizationControls() {
  const { customization, setCustomization, accentAvailable } = useTheme()

  return (
    <fieldset className="space-y-2" aria-label="Theme customization">
      <legend className="text-sm font-medium text-gray-100">Personalize</legend>
      <div className="atlas-theme-filter flex flex-wrap items-end gap-2">
        {FIELDS.map(({ key, label }) => {
          const disabled = key === 'accent' && !accentAvailable
          return (
            <label className="atlas-theme-category" key={key}>
              <span>{label}</span>
              <select
                value={customization[key]}
                disabled={disabled}
                onChange={event => setCustomization({ [key]: event.target.value })}
              >
                {CUSTOMIZATION_OPTIONS[key].map(option => (
                  <option value={option.id} key={option.id}>{option.name}</option>
                ))}
              </select>
            </label>
          )
        })}
      </div>
      {!accentAvailable && (
        <p className="text-xs text-gray-400">
          Retro themes keep their own accent colors.
        </p>
      )}
    </fieldset>
  )
}
