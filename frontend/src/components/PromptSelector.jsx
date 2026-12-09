import { useChat } from '../contexts/ChatContext'
import { useMarketplace } from '../contexts/MarketplaceContext'
import { classificationsOf } from '../utils/complianceAccess'
import { ChevronDown, Sparkles, User, Users, Pencil, Plus } from 'lucide-react'
import { useState, useRef, useEffect } from 'react'
import { userPromptKey, isUserPromptKey, userPromptIdFromKey, personaKey, isPersonaKey, personaIdFromKey, isLibraryPromptKey, isLibraryDraftKey, libraryPromptKey, parseLibraryPromptKey } from '../hooks/chat/useSelections'
import { libraryPromptLabel } from '../utils/libraryPromptSelection'
import { getMcpNameFromKey } from '../utils/mcpKeys'
import { openSettingsPanel } from '../utils/settingsPanelEvents'

// A persona with no description falls back to its prompt text, which the admin
// can make arbitrarily long. Only two clamped lines are ever visible, so trim
// before it reaches the DOM rather than rendering 100k characters per entry.
const PERSONA_PREVIEW_CHARS = 160
const personaPreview = (content = '') =>
  content.length > PERSONA_PREVIEW_CHARS
    ? `${content.slice(0, PERSONA_PREVIEW_CHARS)}...`
    : content

const PromptSelector = () => {
  const {
    prompts, selectedPrompts, activePromptKey, makePromptActive, clearActivePrompt, removePrompts,
    userPrompts = [],
    personas = [],
    personasError = null,
    fetchPersonas,
    complianceLevelFilter = null,
    features = {},
    libraryPrompts = [],
    promptLibrary = null,
  } = useChat()
  const { isComplianceAccessible } = useMarketplace()
  const customPromptsEnabled = !!features.custom_prompts
  const [isOpen, setIsOpen] = useState(false)
  const dropdownRef = useRef(null)

  // Personas are filtered by the current compliance context exactly like MCP
  // tools and prompts: with a filter active, the selected level must be one of
  // the persona's allowed_data_classifications (the legacy compliance_level
  // counts as a one-element list; a persona that declares nothing is hidden).
  // The server re-checks the same rule when resolving the turn's persona_id.
  const complianceEnabled = !!features.compliance_levels
  const visiblePersonas = (complianceEnabled && complianceLevelFilter)
    ? personas.filter(p => isComplianceAccessible(complianceLevelFilter, classificationsOf(p)))
    : personas

  // Get all selected prompt keys as an array (these are the "loaded" prompts)
  const selectedPromptKeys = selectedPrompts && selectedPrompts.size > 0
    ? Array.from(selectedPrompts)
    : []

  // Get only the prompts that are actually selected (loaded from Tools panel)
  const allPrompts = []
  prompts.forEach(server => {
    if (server.prompts && server.prompts.length > 0) {
      server.prompts.forEach(prompt => {
        const promptKey = `${server.server}_${prompt.name}`
        // Only include prompts that are loaded (in selectedPrompts)
        if (selectedPromptKeys.includes(promptKey)) {
          allPrompts.push({
            key: promptKey,
            server: server.server,
            name: prompt.name,
            description: prompt.description || '',
            compliance_level: server.compliance_level,
            allowed_data_classifications: server.allowed_data_classifications
          })
        }
      })
    }
  })

  // Check if default prompt is active (no active prompt key)
  const isDefaultActive = !activePromptKey

  // Close dropdown when clicking outside
  useEffect(() => {
    const handleClickOutside = (event) => {
      if (dropdownRef.current && !dropdownRef.current.contains(event.target)) {
        setIsOpen(false)
      }
    }

    if (isOpen) {
      document.addEventListener('mousedown', handleClickOutside)
      return () => document.removeEventListener('mousedown', handleClickOutside)
    }
  }, [isOpen])

  // Jump straight to the prompt's editor in the Tools and Settings panel so
  // users can find and fix their own prompts without hunting (issue #836).
  const editUserPrompt = (id) => {
    setIsOpen(false)
    openSettingsPanel({ tab: 'prompts', promptIntent: { type: 'edit', id } })
  }

  const createUserPrompt = () => {
    setIsOpen(false)
    openSettingsPanel({ tab: 'prompts', promptIntent: { type: 'create' } })
  }

  const openLibrary = () => {
    setIsOpen(false)
    openSettingsPanel({ tab: 'prompts' })
  }

  // Team library (issue #1169). A selection the loaded list no longer has is
  // shown as unavailable (and the send path refuses it) rather than quietly
  // replaced -- see utils/libraryPromptSelection.js.
  const activeLibrary = parseLibraryPromptKey(activePromptKey)
  // Only a complete list can say an entry is gone (an entry past the first
  // page is not missing).
  const libraryReady = !!promptLibrary?.loaded && !promptLibrary?.error && promptLibrary?.complete !== false
  const activeLibraryUnavailable = !!activeLibrary && libraryReady &&
    !libraryPrompts.some(p => p.id === activeLibrary.promptId && p.latest_version)
  const usableLibraryPrompts = libraryPrompts.filter(p => p.latest_version)
  // Loading, a failed request and a genuinely empty library are different
  // answers; only the last may say "no prompts". A failure keeps whatever an
  // earlier load returned (and the user's selection) and offers a retry.
  const libraryError = promptLibrary?.error || null
  const libraryLoading = !!promptLibrary?.loading && !promptLibrary?.loaded && !libraryError
  const retryLibrary = () => { if (typeof promptLibrary?.refresh === 'function') promptLibrary.refresh() }

  const handlePromptSelect = (promptKey) => {
    // Just make this prompt active without reordering
    if (makePromptActive) {
      makePromptActive(promptKey)
    }
  }

  // Get display text for the button - show the active prompt name or "Default Prompt"
  const getButtonText = () => {
    if (!activePromptKey) return 'Default Prompt'
    if (isUserPromptKey(activePromptKey)) {
      if (!customPromptsEnabled) return 'Default Prompt'
      const id = userPromptIdFromKey(activePromptKey)
      const match = userPrompts.find(p => p.id === id)
      return match ? match.title : 'Custom Prompt'
    }
    if (isPersonaKey(activePromptKey)) {
      const id = personaIdFromKey(activePromptKey)
      const match = personas.find(p => p.id === id)
      return match ? match.name : 'Persona'
    }
    if (isLibraryPromptKey(activePromptKey) || isLibraryDraftKey(activePromptKey)) {
      if (activeLibrary && !libraryReady) return 'Team prompt'
      return libraryPromptLabel(activePromptKey, libraryPrompts) || 'Team prompt'
    }
    return getMcpNameFromKey(activePromptKey, prompts)
  }

  return (
    <div ref={dropdownRef} className="composer-toolbar-anchor relative">
      <button
        type="button"
        onClick={() => setIsOpen(!isOpen)}
        aria-expanded={isOpen}
        aria-haspopup="true"
        className={`flex items-center gap-1 text-xs ${activeLibraryUnavailable ? 'atlas-fg-warning' : 'text-gray-400'} hover:text-gray-100 transition-colors max-sm:h-8 max-sm:px-2 max-sm:rounded max-sm:bg-gray-700/70 flex-shrink-0`}
        title={`Select custom prompts (active: ${getButtonText()})`}
      >
        <Sparkles className="w-3 h-3" />
        {/* Phones and narrow composers (a canvas or split screen, #1268)
            show the icon only; the prompt name stays in the title and the
            accessible name. */}
        <span className="composer-narrow-sr sr-only sm:not-sr-only sm:underline sm:decoration-dotted">
          {getButtonText()}
        </span>
        <ChevronDown aria-hidden="true" className={`composer-xnarrow-hide w-3 h-3 transition-transform ${isOpen ? 'rotate-180' : ''}`} />
      </button>

      {isOpen && (
        <div className="composer-toolbar-popover absolute bottom-full left-0 mb-1 w-80 bg-gray-800 border border-gray-600 rounded-lg shadow-lg max-h-96 overflow-y-auto z-50">
          {/* Section heading, not an option. It used to read "Custom Prompts"
              in the same weight as the rows below it and looked selectable
              (issue #839 review); it is now an uppercase, muted, non-interactive
              label that says what the section is for. */}
          <div className="p-2 border-b border-gray-700 bg-gray-750 cursor-default select-none">
            <div className="text-[11px] font-semibold uppercase tracking-wide text-gray-400 flex items-center gap-2">
              <Sparkles className="w-3 h-3 atlas-fg-agent" />
              Add Custom Prompts
            </div>
            <div className="text-xs text-gray-300 mt-1">
              Pick one below to customize AI behavior
            </div>
          </div>

          {/* Default Prompt option - always available */}
          <button
            onClick={() => {
              // Clear the active prompt to use default (but keep prompts loaded)
              if (clearActivePrompt) {
                clearActivePrompt()
              }
              setIsOpen(false)
            }}
            className={`w-full px-3 py-2 text-left hover:bg-gray-700 transition-colors border-b border-gray-700 ${
              isDefaultActive ? 'atlas-notice-info' : ''
            }`}
          >
            <div className="flex items-center justify-between gap-2">
              <div className="flex-1 min-w-0">
                <div className="font-medium text-gray-200 flex items-center gap-2">
                  {isDefaultActive && <span className="atlas-fg-info">✓</span>}
                  <span className="truncate">Default Prompt</span>
                  {isDefaultActive && <span className="text-xs atlas-fg-info">(active)</span>}
                </div>
                <div className="text-xs text-gray-300 mt-1">
                  Use the standard system prompt without customization
                </div>
              </div>
            </div>
          </button>

          {/* Clear all selection option - only show if prompts are selected */}
          {selectedPromptKeys.length > 1 && (
            <button
              onClick={() => {
                if (removePrompts) {
                  removePrompts(selectedPromptKeys)
                }
                setIsOpen(false)
              }}
              className="w-full px-3 py-2 text-left hover:bg-gray-700 transition-colors border-b border-gray-700 text-sm"
            >
              <div className="font-medium text-gray-400 italic">
                Clear All ({selectedPromptKeys.length})
              </div>
            </button>
          )}

          {/* Prompt list */}
          {allPrompts.map((prompt) => {
            const isActive = prompt.key === activePromptKey
            return (
              <button
                key={prompt.key}
                onClick={() => handlePromptSelect(prompt.key)}
                className={`w-full px-3 py-2 text-left hover:bg-gray-700 transition-colors border-b border-gray-700 last:border-b-0 ${
                  isActive ? 'atlas-notice-info' : ''
                }`}
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex-1 min-w-0">
                    <div className="font-medium text-gray-200 flex items-center gap-2">
                      {isActive && <span className="atlas-fg-info">✓</span>}
                      <span className="truncate">{prompt.name}</span>
                      {isActive && <span className="text-xs atlas-fg-info">(active)</span>}
                    </div>
                    {prompt.description && (
                      <div className="text-xs text-gray-300 mt-1 line-clamp-2">
                        {prompt.description}
                      </div>
                    )}
                    <div className="text-xs text-gray-300 mt-1">
                      from {prompt.server}
                    </div>
                  </div>
                </div>
              </button>
            )
          })}

          {/* Admin-preconfigured personas (issue #880) */}
          {/* A failed load must not look like "no personas configured": say so
              and offer a retry instead of rendering nothing at all. */}
          {personasError && personas.length === 0 && (
            <div className="p-2 border-b border-t border-gray-700 bg-gray-750">
              <div className="text-xs font-semibold text-gray-300 flex items-center gap-2">
                <Users className="w-3 h-3 atlas-fg-warning" />
                Personas
              </div>
              <div className="text-xs atlas-fg-danger mt-1">
                Could not load personas ({personasError})
              </div>
              {fetchPersonas && (
                <button
                  onClick={fetchPersonas}
                  className="mt-1 text-xs atlas-fg-info hover:underline underline"
                >
                  Retry
                </button>
              )}
            </div>
          )}
          {visiblePersonas.length > 0 && (
            <>
              <div className="p-2 border-b border-t border-gray-700 bg-gray-750">
                <div className="text-xs font-semibold text-gray-300 flex items-center gap-2">
                  <Users className="w-3 h-3 atlas-fg-warning" />
                  Personas
                </div>
                <div className="text-xs text-gray-300 mt-1">
                  Preconfigured prompts provided by your administrator
                </div>
              </div>
              {visiblePersonas.map((p) => {
                const key = personaKey(p.id)
                const isActive = key === activePromptKey
                return (
                  <button
                    key={key}
                    onClick={() => handlePromptSelect(key)}
                    className={`w-full px-3 py-2 text-left hover:bg-gray-700 transition-colors border-b border-gray-700 last:border-b-0 ${
                      isActive ? 'atlas-notice-info' : ''
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex-1 min-w-0">
                        <div className="font-medium text-gray-200 flex items-center gap-2">
                          {isActive && <span className="atlas-fg-info">✓</span>}
                          <span className="truncate">{p.name}</span>
                          {isActive && <span className="text-xs atlas-fg-info">(active)</span>}
                        </div>
                        <div className="text-xs text-gray-300 mt-1 line-clamp-2">
                          {p.description || p.preview || personaPreview(p.content)}
                        </div>
                      </div>
                    </div>
                  </button>
                )
              })}
            </>
          )}

          {/* Team-shared prompt library (issue #1169); null when its flag is off */}
          {customPromptsEnabled && promptLibrary && (
            <>
              <div className="p-2 border-b border-t border-gray-700 bg-gray-750">
                <div className="flex items-center justify-between gap-2">
                  <div className="text-[11px] font-semibold uppercase tracking-wide text-gray-400 flex items-center gap-2">
                    <Users className="w-3 h-3 atlas-fg-info" />
                    Team Library
                  </div>
                  <button
                    type="button"
                    onClick={openLibrary}
                    className="px-2 py-1 rounded bg-gray-700 hover:bg-gray-600 text-gray-200 text-xs font-medium transition-colors"
                  >
                    Browse library
                  </button>
                </div>
                {libraryLoading ? (
                  <div role="status" className="text-xs text-gray-400 mt-1">Loading team prompts...</div>
                ) : (
                  (usableLibraryPrompts.length > 0 || !libraryError) && (
                    <div className="text-xs text-gray-400 mt-1">
                      {usableLibraryPrompts.length > 0
                        ? 'Published prompts you own or that are shared with you'
                        : 'No published team prompts available'}
                    </div>
                  )
                )}
                {libraryError && (
                  <div role="alert" className="text-xs atlas-fg-danger mt-1 flex items-center justify-between gap-2">
                    <span>Team prompts could not be loaded{usableLibraryPrompts.length > 0 ? ' (showing the last list)' : ''}.</span>
                    <button
                      type="button"
                      onClick={retryLibrary}
                      aria-label="Retry loading team prompts"
                      className="px-2 py-0.5 rounded bg-gray-700 hover:bg-gray-600 text-gray-200 font-medium"
                    >
                      Retry
                    </button>
                  </div>
                )}
                {activeLibraryUnavailable && (
                  <div role="alert" className="text-xs atlas-fg-warning mt-1">
                    The selected team prompt is no longer available. Choose another prompt.
                  </div>
                )}
              </div>
              {usableLibraryPrompts.map((p) => {
                const isActive = !!activeLibrary && activeLibrary.promptId === p.id
                return (
                  <button
                    key={`lib-${p.id}`}
                    onClick={() => handlePromptSelect(libraryPromptKey(p.id))}
                    className={`w-full px-3 py-2 text-left hover:bg-gray-700 transition-colors border-b border-gray-700 last:border-b-0 ${
                      isActive ? 'atlas-notice-info' : ''
                    }`}
                  >
                    <div className="font-medium text-gray-200 flex items-center gap-2">
                      {isActive && <span className="atlas-fg-info">✓</span>}
                      <span className="truncate">{p.title}</span>
                      <span className="text-xs text-gray-400 flex-shrink-0">v{p.latest_version.version_number}</span>
                      {isActive && <span className="text-xs atlas-fg-info">(active)</span>}
                    </div>
                    <div className="text-xs text-gray-400 mt-1 line-clamp-2">
                      {p.description || (p.is_owner ? 'Yours' : (p.owner_email ? `Shared by ${p.owner_email}` : 'Shared with you'))}
                    </div>
                  </button>
                )
              })}
            </>
          )}

          {/* User-authored custom prompts (issue #153) */}
          {customPromptsEnabled && (
            <>
              <div className="p-2 border-b border-t border-gray-700 bg-gray-750">
                <div className="flex items-center justify-between gap-2">
                  <div className="text-[11px] font-semibold uppercase tracking-wide text-gray-400 flex items-center gap-2">
                    <User className="w-3 h-3 atlas-fg-success" />
                    My Prompts
                  </div>
                  <button
                    onClick={createUserPrompt}
                    title="Create a new system prompt"
                    className="flex items-center gap-1 px-2 py-1 rounded bg-emerald-700 hover:bg-emerald-800 text-xs font-medium transition-colors text-white"
                  >
                    <Plus className="w-3 h-3" />
                    New system prompt
                  </button>
                </div>
                <div className="text-xs text-gray-300 mt-1">
                  {userPrompts.length > 0
                    ? 'Your saved prompts -- use the pencil to edit one'
                    : 'No saved prompts yet'}
                </div>
              </div>
              {userPrompts.map((p) => {
                const key = userPromptKey(p.id)
                const isActive = key === activePromptKey
                return (
                  <div
                    key={key}
                    className={`flex items-center border-b border-gray-700 last:border-b-0 ${
                      isActive ? 'atlas-notice-info' : ''
                    }`}
                  >
                    <button
                      onClick={() => handlePromptSelect(key)}
                      className="flex-1 min-w-0 px-3 py-2 text-left hover:bg-gray-700 transition-colors"
                    >
                      <div className="font-medium text-gray-200 flex items-center gap-2">
                        {isActive && <span className="atlas-fg-info">✓</span>}
                        <span className="truncate">{p.title}</span>
                        {isActive && <span className="text-xs atlas-fg-info">(active)</span>}
                      </div>
                      <div className="text-xs text-gray-300 mt-1 line-clamp-2">
                        {p.content}
                      </div>
                    </button>
                    <button
                      onClick={() => editUserPrompt(p.id)}
                      title={`Edit "${p.title}"`}
                      aria-label={`Edit prompt ${p.title}`}
                      className="mr-2 p-1.5 rounded bg-gray-700 hover:bg-gray-600 text-gray-200 transition-colors flex-shrink-0 hover:text-gray-50"
                    >
                      <Pencil className="w-3.5 h-3.5" />
                    </button>
                  </div>
                )
              })}
            </>
          )}
        </div>
      )}
    </div>
  )
}

export default PromptSelector
