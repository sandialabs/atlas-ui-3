import { useChat } from '../contexts/ChatContext'
import { FOCUS_RING } from '../utils/focusRing'
import {
  AUDIO_PREFERENCE_KEYS,
  audioButtonPreference,
  audioCapabilityOffered,
  hasExplicitAudioPreference,
} from '../utils/audioControls'

const ROWS = [
  {
    capability: 'stt',
    id: 'show-dictation-button',
    label: 'Show microphone button',
    help: 'Adds a microphone to the message box. Your speech is transcribed into the draft so you can edit it; nothing is sent until you press Send.',
    autoSubmitHelp: 'Adds a microphone to the message box. Your speech is transcribed into the draft.',
  },
  {
    capability: 'tts',
    id: 'show-read-aloud-button',
    label: 'Show read-aloud button',
    help: 'Adds a speaker button to assistant replies, with pause, stop and playback speed.',
  },
]

// The automatic-send switch for dictation (issue #1269). An ordinary user
// preference: off until the user turns it on, with no administrator default.
const AUTO_SUBMIT_ROW = {
  id: 'auto-submit-dictation',
  key: 'autoSubmitDictation',
  label: 'Automatically submit voice queries',
  help: 'Sends the message as soon as your speech is transcribed, instead of waiting for you to press Send. Nothing is sent if the recording is cancelled, fails, or contains no speech.',
}

const SettingSwitch = ({ id, label, checked, onToggle, help }) => (
  <div>
    <div className="flex items-center justify-between mb-1">
      <label className="text-gray-200" htmlFor={id}>{label}</label>
      <button
        type="button"
        id={id}
        role="switch"
        aria-checked={checked}
        aria-label={label}
        onClick={onToggle}
        className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors ${FOCUS_RING} ${
          checked ? 'bg-green-600' : 'bg-gray-600'
        }`}
      >
        <span
          className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
            checked ? 'translate-x-6' : 'translate-x-1'
          }`}
        />
      </button>
    </div>
    {help && <p className="text-sm text-gray-400">{help}</p>}
  </div>
)

/**
 * The voice switches: show/hide for dictation and read-aloud (issue #1251),
 * and automatic sending of dictated messages (issue #1269).
 *
 * A capability the administrator has not made available to this user (or,
 * for dictation, whose service takes no format a browser records) has no
 * row at all: a preference cannot turn it on, so there is nothing to offer.
 * Until the user flips a show/hide switch it follows the administrator's
 * default; a flip is saved immediately, like the other context-owned
 * switches here.
 */
const AudioSettingsSection = ({ reduceHelpText = false }) => {
  const { audio, settings, updateSettings } = useChat()
  const rows = ROWS.filter(row => audioCapabilityOffered(audio?.[row.capability]))
  if (rows.length === 0) return null
  const autoSubmit = settings?.[AUTO_SUBMIT_ROW.key] === true

  return (
    <div className="bg-gray-700 rounded-lg p-4 space-y-4" data-testid="audio-settings">
      <div className="text-gray-50 font-medium">Voice</div>
      {rows.map(row => {
        const key = AUDIO_PREFERENCE_KEYS[row.capability]
        const preference = settings?.[key]
        const checked = audioButtonPreference(audio[row.capability], preference)
        const help = (autoSubmit && row.autoSubmitHelp) || row.help
        return [
          <SettingSwitch
            key={row.id}
            id={row.id}
            label={row.label}
            checked={checked}
            onToggle={() => updateSettings({ [key]: !checked })}
            help={reduceHelpText
              ? null
              : `${help}${hasExplicitAudioPreference(preference) ? '' : ' Currently following your administrator\'s default.'}`}
          />,
          // Directly under the microphone switch it qualifies, and only
          // while that button is shown: with no microphone it does nothing.
          row.capability === 'stt' && checked && (
            <SettingSwitch
              key={AUTO_SUBMIT_ROW.id}
              id={AUTO_SUBMIT_ROW.id}
              label={AUTO_SUBMIT_ROW.label}
              checked={autoSubmit}
              onToggle={() => updateSettings({ [AUTO_SUBMIT_ROW.key]: !autoSubmit })}
              help={reduceHelpText ? null : AUTO_SUBMIT_ROW.help}
            />
          ),
        ]
      })}
    </div>
  )
}

export default AudioSettingsSection
