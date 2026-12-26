import { FOCUS_RING } from '../utils/focusRing'
import ToolNameLabel from './ToolNameLabel'

/**
 * The tools the user set to Always allow (issue #1310), in General settings.
 *
 * Hidden until there is one, or until the list could not be read: a user who
 * wants to take a permission back must be told when that did not work. It stays
 * while the all-tools switch is on, since turning that off puts these back in
 * charge.
 */
const AlwaysAllowedTools = ({ tools, error, onRemove, onRemoveAll, onRetry }) => {
  if (tools.length === 0 && !error) return null
  return (
    <div className="mt-3 border-t border-gray-600 pt-3" data-testid="always-allowed-tools">
      <div className="flex items-center justify-between mb-1">
        <span className="text-gray-50 text-sm font-medium" id="always-allowed-tools-label">
          Always allowed tools
        </span>
        {tools.length > 0 && (
          <button
            type="button"
            onClick={onRemoveAll}
            className={`px-2 py-0.5 text-xs text-gray-300 hover:text-gray-50 rounded ${FOCUS_RING}`}
          >
            Remove all
          </button>
        )}
      </div>
      {error && (
        <p role="alert" className="text-xs approval-warning-text mb-2">
          {error}{' '}
          <button type="button" onClick={onRetry} className={`underline rounded ${FOCUS_RING}`}>
            Reload the list
          </button>
        </p>
      )}
      {tools.length > 0 && (
        <>
          <p className="text-xs text-gray-400 mb-2">
            These run without asking, even with auto-approve off, on every device you sign in on. A tool asks again if its definition changes. Tools an administrator marked as requiring approval still ask.
          </p>
          <ul className="space-y-1" aria-labelledby="always-allowed-tools-label">
            {tools.map(name => (
              <li key={name} className="flex items-center justify-between gap-2 text-sm text-gray-200">
                <ToolNameLabel toolName={name} className="truncate font-mono text-xs" />
                <button
                  type="button"
                  onClick={() => onRemove(name)}
                  aria-label={`Stop always allowing ${name}`}
                  className={`px-2 py-0.5 text-xs bg-gray-600 hover:bg-gray-500 text-gray-100 rounded shrink-0 ${FOCUS_RING}`}
                >
                  Remove
                </button>
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  )
}

export default AlwaysAllowedTools
