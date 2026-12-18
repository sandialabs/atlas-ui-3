import { X, RotateCcw, LogIn, LogOut, RefreshCw, CheckCircle, AlertCircle, Sparkles, SlidersHorizontal, UserCircle, Wrench, Shield, Sun, Moon, Database } from 'lucide-react'
import { useState, useEffect, useCallback, useMemo, useRef } from 'react'
import { useChat } from '../contexts/ChatContext'
import { useTheme } from '../contexts/ThemeContext'
import { useGlobusAuth } from '../hooks/useGlobusAuth'
import { useToast } from './ui/toastContext'
import PromptManager from './PromptManager'
import ToolsPanel from './ToolsPanel'
import DataSourcesSelector from './DataSourcesSelector'
import AdminQuickPanel from './admin/AdminQuickPanel'
import CaptureConsentSection from './CaptureConsentSection'
import UnsavedChangesDialog from './UnsavedChangesDialog'
import { useFocusTrap } from '../utils/focusTrap'
import { alwaysAllowedTools, describeAutoApprove, withoutToolAlwaysAllowed } from '../utils/toolApproval'
import ToolNameLabel from './ToolNameLabel'
import { FOCUS_RING } from '../utils/focusRing'
import ToolsSettingsIcon from './ToolsSettingsIcon'
import ThemePicker from '../themes/ThemePicker'
import { RetroButton, RetroWindow } from '../themes/RetroControls'
import AudioSettingsSection from './AudioSettingsSection'

// Every tab this panel can show, in display order. Which ones are actually
// visible depends on feature flags and admin membership (see visibleTabs).
const TABS = [
  { id: 'tools', label: 'Tools & Integrations', icon: Wrench },
  { id: 'dataSources', label: 'Data Sources', icon: Database },
  { id: 'prompts', label: 'Prompts', icon: Sparkles },
  { id: 'general', label: 'General', icon: SlidersHorizontal },
  { id: 'userInfo', label: 'User Info', icon: UserCircle },
  { id: 'admin', label: 'Admin', icon: Shield },
]

// The order close guards ask about unsaved work (issue #1309). The prompt
// draft comes first: it is free text, so it is the work most easily lost.
// Tools come last because their guard closes the panel itself once answered.
const CLOSE_GUARD_ORDER = ['prompts', 'general', 'tools']

// What a "Save and Close" that was held up by another tab's guard tells the
// user, since the panel may stay open (if they keep editing) with no in-place
// confirmation that the save happened.
const SAVED_MESSAGES = {
  tools: 'Tool selections saved.',
  general: 'Settings saved.',
  prompts: 'Prompt saved.',
}

// The General tab's draft-backed defaults.
const DEFAULT_SETTINGS = {
  llmTemperature: 0.7,
  maxIterations: 10,
  debugMode: false,
  reduceHelpText: false
}

/**
 * The combined "Tools and Settings" panel (issue #836).
 *
 * One wrench button in the header opens this; tools and integrations, the
 * prompt library, general settings (including the light/dark toggle that used
 * to sit in the top bar), and the most-used admin controls are tabs here
 * instead of separate top-bar entry points.
 */
const SettingsPanel = ({ isOpen, onClose, initialTab = null, promptIntent = null, onPromptIntentConsumed = null }) => {
  const toast = useToast()
  // Tools open first when available -- it is what the wrench button reads as.
  // The effect below falls back to the first visible tab when it is not.
  const [activeTab, setActiveTab] = useState('tools')
  const [toolsDirty, setToolsDirty] = useState(false)
  const [promptDirty, setPromptDirty] = useState(false)
  const [showPromptDiscard, setShowPromptDiscard] = useState(false)
  const [showGeneralGuard, setShowGeneralGuard] = useState(false)
  const toolsCloseGuardRef = useRef(null)
  // A tab requested by a caller before the feature flags that make it visible
  // have arrived. Held until it becomes visible, then applied once; cleared as
  // soon as the user picks a tab themselves.
  const pendingTabRef = useRef(null)
  const dialogRef = useRef(null)
  // The admin tab is mounted on first visit and kept mounted after that: it
  // fetches on mount (so mounting it eagerly would cost every admin an admin
  // config fetch), but unmounting it on a tab switch throws away the save-result
  // notifications its cards raise.
  const [adminTabVisited, setAdminTabVisited] = useState(false)
  const { toggleTheme, themeDefinition } = useTheme()
  const darkBaseTheme = themeDefinition.mode === 'dark'
  // Only these keys belong to the General draft. Context-owned switches
  // (auto-approve, compact messages) are written immediately and must not be
  // copied back from a draft that was loaded when the panel opened.
  const generalDraft = (draft) => Object.fromEntries(
    ['llmTemperature', 'maxIterations', 'debugMode', 'reduceHelpText']
      .filter(key => key in draft)
      .map(key => [key, draft[key]])
  )

  // State for settings
  const [settings, setSettings] = useState(DEFAULT_SETTINGS)
  const [hasChanges, setHasChanges] = useState(false)
  // Synchronous twin of hasChanges for finishClose, which can run in the same
  // tick as a save (General's Save and Close) before the state has updated.
  const generalDirtyRef = useRef(false)
  const setGeneralDirty = useCallback((dirty) => {
    generalDirtyRef.current = dirty
    setHasChanges(dirty)
  }, [])

  // Also get live settings from ChatContext for always-in-sync fields
  const { settings: ctxSettings, updateSettings: updateCtxSettings, readLatestSettings, features, agentModeAvailable, isInAdminGroup, agentMaxStepsLimit, agentCeilingConfirmed } = useChat()
  // Optional explanatory copy and hover hints can be turned off by people who
  // already know the interface. Labels, state, and warnings always stay.
  const reduceHelpText = !!ctxSettings?.reduceHelpText
  // Admin-configured ceiling for the agent loop (issue #849); keeps the
  // slider's upper bound aligned with what the backend will actually honor.
  // Server default (10) until config lands.
  const maxStepsLimit = Number(agentMaxStepsLimit) > 0 ? Number(agentMaxStepsLimit) : 10
  const customPromptsEnabled = !!features?.custom_prompts
  const toolsEnabled = !!features?.tools
  const ragEnabled = !!features?.rag
  const visibleTabs = useMemo(() => TABS.filter(tab => {
    if (tab.id === 'prompts') return customPromptsEnabled
    if (tab.id === 'tools') return toolsEnabled
    if (tab.id === 'dataSources') return ragEnabled
    if (tab.id === 'admin') return !!isInAdminGroup
    return true
  }), [customPromptsEnabled, toolsEnabled, ragEnabled, isInAdminGroup])

  // An action to run once the panel has actually been dismissed -- "Full Admin
  // Page" navigates, and navigating before the unsaved-selection dialog is
  // answered would drop staged selections without ever showing the prompt.
  const afterCloseRef = useRef(null)
  // The tab whose changes a "Save and Close" just committed, so the guard
  // chain does not ask about them (see saveAndClose). Null for a plain close.
  const closeSkipRef = useRef(null)

  // Reverting the General draft is deferred until the panel really closes: a
  // later guard can abort the dismissal, and the panel staying open with the
  // user's in-progress General settings silently thrown away is worse than
  // not reverting at all. Once closed, an unsaved draft never outlives the
  // panel -- every close path either saved it or was told it is discarded.
  const revertGeneralSettings = useCallback(() => {
    if (!generalDirtyRef.current) return
    const savedSettings = localStorage.getItem('chatui-settings')
    if (savedSettings) {
      try {
        const parsed = JSON.parse(savedSettings)
        setSettings({ ...DEFAULT_SETTINGS, ...parsed })
      } catch {
        setSettings(DEFAULT_SETTINGS)
      }
    } else {
      setSettings(DEFAULT_SETTINGS)
    }
    setGeneralDirty(false)
  }, [setGeneralDirty])

  const finishClose = useCallback(() => {
    const afterClose = afterCloseRef.current
    afterCloseRef.current = null
    closeSkipRef.current = null
    revertGeneralSettings()
    onClose()
    afterClose?.()
  }, [onClose, revertGeneralSettings])

  // Walks the per-tab unsaved-work guards in CLOSE_GUARD_ORDER, starting at
  // `startAt` (a dialog that was just answered resumes the chain after its own
  // step). The first dirty tab switches into view and asks; its answer either
  // resumes the chain or aborts the close. Returns true when the panel closed.
  const runCloseGuards = useCallback((startAt = 0) => {
    const skip = closeSkipRef.current
    for (let i = startAt; i < CLOSE_GUARD_ORDER.length; i++) {
      const tab = CLOSE_GUARD_ORDER[i]
      if (tab === skip) continue
      if (tab === 'prompts' && promptDirty) {
        setActiveTab('prompts')
        setShowPromptDiscard(true)
        return false
      }
      if (tab === 'general' && hasChanges) {
        setActiveTab('general')
        setShowGeneralGuard(true)
        return false
      }
      const guard = toolsCloseGuardRef.current
      if (tab === 'tools' && guard && toolsDirty) {
        setActiveTab('tools')
        guard(() => { afterCloseRef.current = null })
        return false
      }
    }
    finishClose()
    return true
  }, [finishClose, toolsDirty, promptDirty, hasChanges])

  // Close attempts (X, backdrop, Escape, Done, "Full Admin Page") go through
  // every tab's guard, so unsaved work anywhere raises a confirmation.
  // `afterClose` is deferred until the panel really closes, and dropped if the
  // user cancels out of a dialog. Also used directly as an onClick handler,
  // hence the typeof check.
  const requestClose = useCallback((afterClose = null) => {
    afterCloseRef.current = typeof afterClose === 'function' ? afterClose : null
    closeSkipRef.current = null
    runCloseGuards(0)
  }, [runCloseGuards])

  // "Save and Close" from any tab (issue #1309): the tab has already committed
  // its changes, and this dismisses the whole panel. The saving tab's own guard
  // is skipped -- the commit that just ran is the reason the close is
  // happening, but the parent's copy of that tab's dirty flag only updates in
  // an effect, so the regular guard would read it as still dirty and ask about
  // changes that were just saved. Unsaved work on every *other* tab is still
  // asked about. Only called after a successful commit; a failed save stays
  // in the panel with its error showing.
  const saveAndClose = useCallback((tab) => {
    afterCloseRef.current = null
    closeSkipRef.current = tab
    if (!runCloseGuards(0)) toast.info(SAVED_MESSAGES[tab])
  }, [runCloseGuards, toast])

  const saveToolsAndClose = useCallback(() => saveAndClose('tools'), [saveAndClose])
  const savePromptAndClose = useCallback(() => saveAndClose('prompts'), [saveAndClose])

  // "Discard" on the prompt draft resumes the chain, so a close with several
  // kinds of unsaved work still asks about each.
  const discardPromptAndClose = useCallback(() => {
    // Deliberately does NOT clear promptDirty: the draft is only really gone
    // once the panel unmounts, and a later guard can still abort this close. If
    // it does, the next close must ask about the draft again.
    setShowPromptDiscard(false)
    runCloseGuards(CLOSE_GUARD_ORDER.indexOf('prompts') + 1)
  }, [runCloseGuards])

  const keepEditingPrompt = useCallback(() => {
    setShowPromptDiscard(false)
    afterCloseRef.current = null
    closeSkipRef.current = null
  }, [])

  // Globus auth state
  const {
    authStatus: globusStatus,
    loading: globusLoading,
    error: globusError,
    fetchAuthStatus: fetchGlobusStatus,
    login: globusLogin,
    logout: globusLogout,
    isAuthenticated: globusAuthenticated,
  } = useGlobusAuth()

  // Fetch Globus status when panel opens and feature is enabled
  const fetchGlobusIfEnabled = useCallback(() => {
    if (isOpen && features?.globus_auth) {
      fetchGlobusStatus()
    }
  }, [isOpen, features?.globus_auth, fetchGlobusStatus])

  useEffect(() => {
    fetchGlobusIfEnabled()
  }, [fetchGlobusIfEnabled])

  useEffect(() => {
    if (isOpen && activeTab === 'admin') setAdminTabVisited(true)
  }, [isOpen, activeTab])

  // Forget the visit once the panel closes, so the next open starts fresh.
  useEffect(() => {
    if (!isOpen) setAdminTabVisited(false)
  }, [isOpen])

  // Callers can open the panel straight onto a tab (header wrench, the
  // marketplace return trip, the prompt selector's edit buttons). The request
  // is recorded rather than applied directly: `/api/config` may not have
  // resolved yet, so the requested tab can still be invisible.
  useEffect(() => {
    if (isOpen && initialTab) {
      pendingTabRef.current = initialTab
      setActiveTab(initialTab)
    }
  }, [isOpen, initialTab])

  // Keep the active tab valid as feature flags/admin membership resolve, and
  // honour a still-pending request the moment its tab becomes visible.
  useEffect(() => {
    if (visibleTabs.length === 0) return
    const pending = pendingTabRef.current
    if (pending && visibleTabs.some(tab => tab.id === pending)) {
      pendingTabRef.current = null
      setActiveTab(pending)
      return
    }
    if (!visibleTabs.some(tab => tab.id === activeTab)) {
      setActiveTab(visibleTabs[0].id)
    }
  }, [activeTab, visibleTabs])

  // The strip scrolls horizontally once the tabs outgrow the panel, and
  // opening straight onto a tab only moves `activeTab` -- nothing scrolls. A
  // request for a later tab (Admin, and since the Data Sources tab was added,
  // General and User Info too on a narrow window) therefore rendered its panel
  // under a strip still parked at the far left, with no tab visibly selected.
  // Arrow-key navigation is unaffected: focus() scrolls on its own.
  useEffect(() => {
    if (!isOpen) return
    const el = document.getElementById(`settings-tab-${activeTab}`)
    // jsdom (and some older browsers) do not implement scrollIntoView.
    if (typeof el?.scrollIntoView === 'function') {
      el.scrollIntoView({ block: 'nearest', inline: 'nearest' })
    }
  }, [isOpen, activeTab])

  // A tab the user picks themselves supersedes any pending request.
  const selectTab = useCallback((tabId) => {
    pendingTabRef.current = null
    setActiveTab(tabId)
  }, [])

  // Roving tabindex: the tab strip is one stop in the tab order, and Left/Right
  // (plus Home/End) move between tabs, per the ARIA tabs pattern.
  const handleTabKeyDown = useCallback((event) => {
    const keys = ['ArrowRight', 'ArrowLeft', 'Home', 'End']
    if (!keys.includes(event.key)) return
    event.preventDefault()
    const index = visibleTabs.findIndex(tab => tab.id === activeTab)
    if (index === -1) return
    let next = index
    if (event.key === 'ArrowRight') next = (index + 1) % visibleTabs.length
    else if (event.key === 'ArrowLeft') next = (index - 1 + visibleTabs.length) % visibleTabs.length
    else if (event.key === 'Home') next = 0
    else next = visibleTabs.length - 1
    const target = visibleTabs[next]
    selectTab(target.id)
    document.getElementById(`settings-tab-${target.id}`)?.focus()
  }, [activeTab, visibleTabs, selectTab])

  // Forget a pending request once the panel closes, so reopening it does not
  // jump back to a tab asked for in a previous session of the panel.
  useEffect(() => {
    if (!isOpen) pendingTabRef.current = null
  }, [isOpen])

  // Check for Globus auth callback params in URL
  useEffect(() => {
    const params = new URLSearchParams(window.location.search)
    const globusAuth = params.get('globus_auth')
    const globusError = params.get('globus_error')
    if (globusAuth || globusError) {
      // Clean up URL params
      const url = new URL(window.location)
      url.searchParams.delete('globus_auth')
      url.searchParams.delete('globus_error')
      window.history.replaceState({}, '', url)

      // Refresh status after auth callback
      if (globusAuth === 'success') {
        fetchGlobusStatus()
      }
    }
  }, [fetchGlobusStatus])

  // Load settings from localStorage on mount
  useEffect(() => {
    const savedSettings = localStorage.getItem('chatui-settings')
    if (savedSettings) {
      try {
        const parsed = JSON.parse(savedSettings)
        setSettings({ ...DEFAULT_SETTINGS, ...parsed })
      } catch (error) {
        console.error('Failed to parse saved settings:', error)
        setSettings(DEFAULT_SETTINGS)
      }
    }
  }, [])

  // The stored max-iterations preference is retained unclamped (#849 review):
  // it is clamped only where the value is consumed -- the value chip and the
  // slider below (Math.min) and the send payload in ChatContext once a live
  // config response confirmed the ceiling. No state-mutating effect derives
  // anything from the response here, so a Save of unrelated settings can
  // never persist a config-derived rewrite of the saved number, and the
  // server clamps the payload authoritatively anyway.

  // ChatContext's useSettings hook is the single writer for
  // `chatui-settings`. Saving the draft through it keeps the hook's copy and
  // storage in step instead of letting two owners overwrite each other.
  const saveSettings = (newSettings) => {
    updateCtxSettings(generalDraft(newSettings))
    setSettings(newSettings)
    setGeneralDirty(false)
  }

  const handleSettingChange = (key, value) => {
    const newSettings = { ...settings, [key]: value }
    setSettings(newSettings)
    setGeneralDirty(true)
  }

  // General's "Save and Close". The draft is written through the settings
  // hook (local storage, no request), then the panel closes through the
  // other tabs' guards. A clean draft is not written: it is only loaded on
  // mount, so it can be older than a change another browser tab has saved
  // since, and writing it back would undo that change.
  const handleSaveAndClose = () => {
    if (generalDirtyRef.current) saveSettings(settings)
    saveAndClose('general')
  }

  // Answers to the General guard raised when the panel closes over an
  // unsaved General draft (e.g. Save and Close from the tools tab).
  const saveGeneralAndContinue = () => {
    saveSettings(settings)
    setShowGeneralGuard(false)
    runCloseGuards(CLOSE_GUARD_ORDER.indexOf('general') + 1)
  }

  // Discarding is the revert in finishClose; a later guard can still abort.
  const discardGeneralAndContinue = () => {
    setShowGeneralGuard(false)
    runCloseGuards(CLOSE_GUARD_ORDER.indexOf('general') + 1)
  }

  const keepEditingGeneral = () => {
    setShowGeneralGuard(false)
    afterCloseRef.current = null
    closeSkipRef.current = null
  }

  const handleReset = () => {
    // The reset defaults must also respect the admin ceiling (issue #849) --
    // but only once a live response has established it: a reset during the
    // pre-config window must not write a lower default than the same click
    // produces a moment later (#849 review).
    const defaults = agentCeilingConfirmed
      ? { ...DEFAULT_SETTINGS, maxIterations: Math.min(DEFAULT_SETTINGS.maxIterations, maxStepsLimit) }
      : { ...DEFAULT_SETTINGS }
    // Reset every default-backed preference, including the immediate
    // context-owned switches. updateSettings merges over the latest stored
    // snapshot, so the payload must name them explicitly.
    // The audio switches go back to "no choice made", so the administrator's
    // default visibility applies again (#1251); automatic dictation
    // sending goes back off (#1269).
    updateCtxSettings({ ...defaults, autoApproveTools: false, autoApproveToolNames: [], compactMessages: true, showSttButton: null, showTtsButton: null, autoSubmitDictation: false, ttsPlaybackRate: 1 })
    setSettings(defaults)
    setGeneralDirty(false)
  }

  // General's Cancel discards the draft and closes. The discard is what the
  // user asked for, so General's own guard is skipped; the revert itself
  // happens in finishClose, once no other guard can abort the close.
  const handleCancel = () => {
    afterCloseRef.current = null
    closeSkipRef.current = 'general'
    runCloseGuards(0)
  }

  // This panel is now the only route to tools, theme and admin controls, so it
  // carries proper dialog semantics (issue #839, unified into the shared hook
  // in #1039): focus moves in on open -- the close button is the dialog's
  // first focusable -- Escape closes through the same unsaved-work guard as
  // the X, and Tab is trapped inside, scoped to the innermost open dialog so
  // a nested prompt (unsaved changes, token input, admin config editor)
  // keeps both keys until it is answered. Focus returns to whoever had it
  // before the panel opened once it closes.
  //
  // The hook keys its effect on isOpen alone and reads onEscape through a
  // latest ref: requestClose changes whenever a tab goes dirty, and
  // re-running the effect would yank focus to Close mid-edit.
  useFocusTrap({
    containerRef: dialogRef,
    active: isOpen,
    onEscape: requestClose,
  })

  if (!isOpen) return null

  return (
    <div 
      className="atlas-theme-backdrop fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50"
      onClick={requestClose}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-label="Tools and Settings"
        className="bg-gray-800 rounded-lg shadow-xl max-w-5xl w-full h-[85vh] mx-4 flex flex-col atlas-theme-chrome"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="flex items-center justify-between px-6 py-4 border-b border-gray-700 flex-shrink-0 atlas-theme-titlebar">
          <span className="atlas-retro-traffic" aria-hidden="true">
            <span className="atlas-retro-traffic-dot atlas-retro-traffic-close" />
            <span className="atlas-retro-traffic-dot atlas-retro-traffic-min" />
            <span className="atlas-retro-traffic-dot atlas-retro-traffic-max" />
          </span>
          <h2 className="text-xl font-semibold text-gray-100 flex items-center gap-2">
            <ToolsSettingsIcon className="text-blue-400" />
            Tools and Settings
          </h2>
          <button
            onClick={requestClose}
            className="atlas-theme-close p-2 rounded-lg bg-gray-700 hover:bg-gray-600 transition-colors"
            aria-label="Close tools and settings"
          >
            <X className="w-6 h-6" />
          </button>
        </div>

        {/* Tab navigation */}
        <div
          role="tablist"
          aria-label="Tools and settings sections"
          onKeyDown={handleTabKeyDown}
          className="flex items-center gap-1 px-4 border-b border-gray-700 flex-shrink-0 overflow-x-auto"
        >
          {visibleTabs.map((tab) => {
            const Icon = tab.icon
            const isActive = activeTab === tab.id
            // Tools, Prompts, and a visited Admin stay mounted; the others only
            // exist while selected, and aria-controls must not dangle.
            const panelMounted = isActive
              || tab.id === 'tools'
              || tab.id === 'prompts'
              || (tab.id === 'admin' && adminTabVisited)
            return (
              <button
                key={tab.id}
                role="tab"
                id={`settings-tab-${tab.id}`}
                aria-selected={isActive}
                aria-controls={panelMounted ? `settings-tabpanel-${tab.id}` : undefined}
                tabIndex={isActive ? 0 : -1}
                onClick={() => selectTab(tab.id)}
                className={`flex items-center gap-2 px-4 py-3 text-sm font-medium border-b-2 transition-colors ${
                  isActive
                    ? 'border-blue-500 text-gray-50'
                    : 'border-transparent text-gray-400 hover:text-gray-200'
                }`}
              >
                <Icon className="w-4 h-4" />
                {tab.label}
              </button>
            )
          })}
        </div>

        <UnsavedChangesDialog
          isOpen={showPromptDiscard}
          title="Unsaved Prompt"
          message="You have an unfinished prompt in the editor. Closing now discards it."
          onDiscard={discardPromptAndClose}
          onCancel={keepEditingPrompt}
        />

        <UnsavedChangesDialog
          isOpen={showGeneralGuard}
          title="Unsaved Settings"
          message="You have unsaved changes to your general settings. What would you like to do?"
          onSave={saveGeneralAndContinue}
          onDiscard={discardGeneralAndContinue}
          onCancel={keepEditingGeneral}
        />

        {/* Tools & Integrations tab. Kept mounted for the life of the panel so
            pending tool selections survive switching tabs. */}
        {toolsEnabled && (
          <ToolsPanel
            embedded
            isOpen={isOpen}
            active={activeTab === 'tools'}
            onClose={finishClose}
            onNavigate={requestClose}
            closeGuardRef={toolsCloseGuardRef}
            onDirtyChange={setToolsDirty}
            onSaveAndClose={saveToolsAndClose}
          />
        )}

        {ragEnabled && activeTab === 'dataSources' && (
          <div
            role="tabpanel"
            id="settings-tabpanel-dataSources"
            aria-labelledby="settings-tab-dataSources"
            className="flex-1 flex flex-col min-h-0"
          >
            <p className="px-4 pt-4 text-xs text-gray-400 flex-shrink-0">
              Data source changes apply immediately, matching the Sources drawer.
            </p>
            <DataSourcesSelector />
          </div>
        )}

        {/* Admin quick controls tab (issue #836). "Full Admin Page" navigates
            away, so it goes through the same unsaved-selection guard as the X. */}
        {isInAdminGroup && adminTabVisited && (
          <div
            role="tabpanel"
            id="settings-tabpanel-admin"
            aria-labelledby="settings-tab-admin"
            hidden={activeTab !== 'admin'}
            className={`${activeTab === 'admin' ? 'flex-1 overflow-y-auto custom-scrollbar min-h-0 p-6' : ''}`}
          >
            <AdminQuickPanel isOpen={isOpen} onNavigate={requestClose} />
          </div>
        )}

        {/* Prompts tab (issue #153). Kept mounted for the life of the panel,
            like the tools tab, so a half-written prompt survives a tab switch. */}
        {customPromptsEnabled && (
          <div
            role="tabpanel"
            id="settings-tabpanel-prompts"
            aria-labelledby="settings-tab-prompts"
            hidden={activeTab !== 'prompts'}
            className={`${activeTab === 'prompts' ? 'flex-1 overflow-y-auto custom-scrollbar min-h-0 p-6' : ''}`}
          >
            <PromptManager
              intent={promptIntent}
              onIntentConsumed={onPromptIntentConsumed}
              onDirtyChange={setPromptDirty}
              onSaveAndClose={savePromptAndClose}
            />
          </div>
        )}

        {/* User Info tab (placeholder for issue #595) */}
        {activeTab === 'userInfo' && (
          <div
            role="tabpanel"
            id="settings-tabpanel-userInfo"
            aria-labelledby="settings-tab-userInfo"
            className="flex-1 overflow-y-auto custom-scrollbar min-h-0 p-6"
          >
            <div className="p-6 bg-gray-700 rounded-lg text-center">
              <UserCircle className="w-10 h-10 text-gray-500 mx-auto mb-3" />
              <h3 className="text-gray-200 font-medium">User Info — Coming Soon</h3>
              <p className="text-sm text-gray-400 mt-2 max-w-md mx-auto">
                A persistent profile (admin defaults plus AI-injected knowledge) that
                can be supplied to RAG and tool calls. Tracked in issue #595.
              </p>
            </div>
          </div>
        )}

        {/* General settings tab */}
        {activeTab === 'general' && (
        <div
          role="tabpanel"
          id="settings-tabpanel-general"
          aria-labelledby="settings-tab-general"
          className="flex-1 overflow-y-auto custom-scrollbar min-h-0 p-6 space-y-6"
        >
          {/* Appearance -- moved off the top bar in issue #836 */}
          <RetroWindow title="Appearance">
            <RetroButton
              onClick={toggleTheme}
              className="inline-flex items-center gap-2 text-sm"
              title={reduceHelpText ? undefined : (darkBaseTheme ? 'Switch to light mode' : 'Switch to dark mode')}
            >
              {darkBaseTheme ? <Sun className="w-4 h-4" /> : <Moon className="w-4 h-4" />}
              {darkBaseTheme ? 'Switch to light mode' : 'Switch to dark mode'}
            </RetroButton>
            {!reduceHelpText && (
              <p className="mt-2 text-sm">
                Currently using {themeDefinition.name} theme.
              </p>
            )}
          </RetroWindow>

          {/* The gallery always offers Light/Dark and the modern tier
              (issue #1308). Its Retro section stays gated twice (issue
              #1119): the VITE_FEATURE_RETRO_THEMES build flag and the
              run-time FEATURE_RETRO_THEMES_ENABLED setting. */}
          <ThemePicker />

          {/* LLM Temperature Setting */}
          <div className="space-y-3">
            <div className="flex items-center justify-between">
              <label className="text-gray-50 font-medium">LLM Temperature</label>
              <span className="text-sm text-gray-400 bg-gray-700 px-2 py-1 rounded">
                {settings.llmTemperature}
              </span>
            </div>
            <div className="space-y-2">
              <input
                type="range"
                min="0"
                max="1"
                step="0.1"
                value={settings.llmTemperature}
                onChange={(e) => handleSettingChange('llmTemperature', parseFloat(e.target.value))}
                className="w-full h-2 bg-gray-700 rounded-lg appearance-none cursor-pointer slider"
              />
              <div className="flex justify-between text-xs text-gray-400">
                <span>0 (Deterministic)</span>
                <span>0.5 (Balanced)</span>
                <span>1 (Creative)</span>
              </div>
              {!reduceHelpText && (
                <p className="text-sm text-gray-400">
                  Controls randomness in AI responses. Lower values are more focused and deterministic,
                  higher values are more creative and varied.
                </p>
              )}
            </div>
          </div>

          {agentModeAvailable && (
            <>
              {/* Plain-language framing for Agent Mode itself. The Max
                  Iterations slider only makes sense once the loop is
                  understood, and this is also where someone looks when they
                  want to know what the header toggle does. */}
              {!reduceHelpText && (
                <div className="bg-gray-700 rounded-lg p-4">
                  <h3 className="text-gray-50 font-medium">Agent Mode</h3>
                  <p className="mt-1 text-sm text-gray-400">
                    Agent Mode lets the assistant take multiple steps: it calls the tools you
                    select, inspects the results, and continues until the task is done. With no
                    tools selected it behaves like normal chat, and it always needs a model that
                    supports tool calling. Turn it on or off from the bot button in the header
                    (Ctrl+Alt+A).
                  </p>
                </div>
              )}

              {/* Max Iterations Setting */}
              <div className="space-y-3">
                <div className="flex items-center justify-between">
                  <label className="text-gray-50 font-medium">Max Agent Iterations</label>
                  <span className="text-sm text-gray-400 bg-gray-700 px-2 py-1 rounded">
                    {Math.min(settings.maxIterations, maxStepsLimit)} / {maxStepsLimit}
                  </span>
                </div>
                {maxStepsLimit === 1 ? (
                  // A ceiling of 1 (reachable: the server floors a misconfigured
                  // AGENT_MAX_STEPS at 1) leaves nothing to slide, so the inert
                  // control and its colliding "1 1 1" scale become static copy.
                  <p className="text-sm text-gray-400">
                    This deployment caps agent runs at a single iteration.
                  </p>
                ) : (
                  <div className="space-y-2">
                    <input
                      type="range"
                      min="1"
                      max={maxStepsLimit}
                      step="1"
                      value={Math.min(settings.maxIterations, maxStepsLimit)}
                      onChange={(e) => handleSettingChange('maxIterations', Math.min(parseInt(e.target.value), maxStepsLimit))}
                      className="w-full h-2 bg-gray-700 rounded-lg appearance-none cursor-pointer slider"
                    />
                    <div className="flex justify-between text-xs text-gray-400">
                      <span>1</span>
                      {/* The midpoint drops out when it would collide with an
                          endpoint (ceilings of 1 or 2). */}
                      {maxStepsLimit > 2 && <span>{Math.round(maxStepsLimit / 2)}</span>}
                      <span>{maxStepsLimit}</span>
                    </div>
                  </div>
                )}
                {!reduceHelpText && (
                  <p className="text-sm text-gray-400">
                    Maximum number of iterations an agent can perform when solving complex tasks.
                    Higher values allow for more thorough problem solving but may take longer.
                  </p>
                )}
              </div>
            </>
          )}

          {/* Auto-Approve Tools Setting (always in sync via context) */}
          <div className="bg-gray-700 rounded-lg p-4">
            <div className="flex items-center justify-between mb-2">
              <label className="text-gray-50 font-medium" htmlFor="auto-approve-tools">Auto-Approve Tool Calls</label>
              <button
                type="button"
                id="auto-approve-tools"
                role="switch"
                aria-checked={!!ctxSettings?.autoApproveTools}
                aria-label="Auto-Approve Tool Calls"
                aria-describedby="auto-approve-tools-help"
                onClick={() => {
                  const next = !ctxSettings?.autoApproveTools
                  updateCtxSettings({ autoApproveTools: next })
                  setSettings(previous => ({ ...previous, autoApproveTools: next }))
                }}
                className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors ${FOCUS_RING} ${
                  ctxSettings?.autoApproveTools ? 'bg-green-600' : 'bg-gray-600'
                }`}
              >
                <span
                  className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                    ctxSettings?.autoApproveTools ? 'translate-x-6' : 'translate-x-1'
                  }`}
                />
              </button>
            </div>
            {/* Scope disclosure, not onboarding copy: keep it visible even
                when the user has turned off helper text. */}
            <div id="auto-approve-tools-help" className="text-sm text-gray-400 space-y-1">
              <p>
                Controls whether tool calls wait for your confirmation before they run.
                It never approves tools an administrator has marked as requiring approval.
              </p>
              {/* Off is the safe default; on is the state worth a warning
                  colour, since tools then run with nobody looking. */}
              <p className={ctxSettings?.autoApproveTools ? 'approval-warning-text' : undefined}>
                <strong className={ctxSettings?.autoApproveTools ? undefined : 'text-gray-200'}>
                  {ctxSettings?.autoApproveTools ? 'Currently on.' : 'Currently off.'}
                </strong>{' '}
                {describeAutoApprove(!!ctxSettings?.autoApproveTools)}
                {ctxSettings?.autoApproveTools && ' This includes tool calls in conversations you are not currently viewing, and it keeps working after you close the browser.'}
              </p>
            </div>
            {/* Per-tool choices (#1310). Shown only once the user has made
                one, from an approval prompt's Always allow. They stay listed
                while the switch is on, since turning it off puts them back
                in charge. Same exclusions as the switch: an admin-required
                tool, a policy escalation or a launched agent still asks. */}
            {alwaysAllowedTools(ctxSettings).length > 0 && (
              <div className="mt-3 border-t border-gray-600 pt-3" data-testid="always-allowed-tools">
                <div className="flex items-center justify-between mb-1">
                  <span className="text-gray-50 text-sm font-medium" id="always-allowed-tools-label">
                    Always allowed tools
                  </span>
                  <button
                    type="button"
                    onClick={() => updateCtxSettings({ autoApproveToolNames: [] })}
                    className={`px-2 py-0.5 text-xs text-gray-300 hover:text-gray-50 rounded ${FOCUS_RING}`}
                  >
                    Remove all
                  </button>
                </div>
                <p className="text-xs text-gray-400 mb-2">
                  These run without asking, even with auto-approve off. Tools an administrator marked as requiring approval still ask.
                </p>
                <ul className="space-y-1" aria-labelledby="always-allowed-tools-label">
                  {alwaysAllowedTools(ctxSettings).map(name => (
                    <li key={name} className="flex items-center justify-between gap-2 text-sm text-gray-200">
                      <ToolNameLabel toolName={name} className="truncate font-mono text-xs" />
                      <button
                        type="button"
                        // From the latest settings, not render state, so a
                        // tool another tab just removed is not put back.
                        onClick={() => updateCtxSettings({ autoApproveToolNames: withoutToolAlwaysAllowed(readLatestSettings?.() || ctxSettings, name) })}
                        aria-label={`Stop always allowing ${name}`}
                        className={`px-2 py-0.5 text-xs bg-gray-600 hover:bg-gray-500 text-gray-100 rounded shrink-0 ${FOCUS_RING}`}
                      >
                        Remove
                      </button>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>

          {/* Compact Messages Setting (always in sync via context) */}
          <div className="bg-gray-700 rounded-lg p-4">
            <div className="flex items-center justify-between mb-2">
              <label className="text-gray-50 font-medium" htmlFor="compact-tool-messages">Compact Tool Messages</label>
              <button
                type="button"
                id="compact-tool-messages"
                role="switch"
                aria-checked={ctxSettings?.compactMessages !== false}
                aria-label="Compact Tool Messages"
                onClick={() => {
                  const next = !(ctxSettings?.compactMessages !== false)
                  updateCtxSettings({ compactMessages: next })
                  setSettings(previous => ({ ...previous, compactMessages: next }))
                }}
                className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors ${FOCUS_RING} ${
                  ctxSettings?.compactMessages !== false ? 'bg-green-600' : 'bg-gray-600'
                }`}
              >
                <span
                  className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                    ctxSettings?.compactMessages !== false ? 'translate-x-6' : 'translate-x-1'
                  }`}
                />
              </button>
            </div>
            {!reduceHelpText && (
              <p className="text-sm text-gray-400">
                When enabled (default), tool calls, approval prompts, and system notices render as dense,
                single-line rows. Turn it off to use the classic layout with avatars, author headers, and
                expanded message bubbles.
              </p>
            )}
          </div>

          {/* Helper text preference. On by default so first-time and occasional
              users still get the onboarding copy; experienced users can quiet
              the interface without losing labels, state, or warnings. */}
          <div className="bg-gray-700 rounded-lg p-4">
            <div className="flex items-center justify-between mb-2">
              <label className="text-gray-50 font-medium" htmlFor="reduce-help-text">Reduce helper text</label>
              <button
                id="reduce-help-text"
                role="switch"
                aria-checked={reduceHelpText}
                aria-label="Reduce helper text"
                onClick={() => {
                  const next = !reduceHelpText
                  // Keep the panel draft in step with the context: a later
                  // Save Changes must not overwrite the preference with the
                  // stale draft value.
                  updateCtxSettings({ reduceHelpText: next })
                  setSettings(previous => ({ ...previous, reduceHelpText: next }))
                }}
                className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors ${
                  reduceHelpText ? 'bg-green-600' : 'bg-gray-600'
                }`}
              >
                <span
                  className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                    reduceHelpText ? 'translate-x-6' : 'translate-x-1'
                  }`}
                />
              </button>
            </div>
            {!reduceHelpText && (
              <p className="text-sm text-gray-400">
                Hides optional explanations, help links, and hover hints in Agent Mode,
                conversation setup, and settings. Labels, selected values, and safety
                warnings stay visible.
              </p>
            )}
          </div>

          {/* Dictation and read-aloud buttons (#1251); renders nothing when
              neither capability is available to this user. */}
          <AudioSettingsSection reduceHelpText={reduceHelpText} />

          {/* Debug Mode Setting */}
          <div className="bg-gray-700 rounded-lg p-4">
            <div className="flex items-center justify-between mb-2">
              <label className="text-gray-50 font-medium">Debug Mode</label>
              <button
                onClick={() => {
                  const newVal = !settings.debugMode
                  // Immediate, like the other context-owned switches. Do not
                  // run saveSettings here: that would also persist unrelated
                  // unsaved General edits and Cancel could not undo them.
                  updateCtxSettings({ debugMode: newVal })
                  setSettings(previous => ({ ...previous, debugMode: newVal }))
                }}
                className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors ${
                  settings.debugMode ? 'bg-green-600' : 'bg-gray-600'
                }`}
              >
                <span
                  className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                    settings.debugMode ? 'translate-x-6' : 'translate-x-1'
                  }`}
                />
              </button>
            </div>
            {!reduceHelpText && (
              <p className="text-sm text-gray-400">
                When enabled, tool call messages will show raw input arguments and output results expanded by default,
                making it easier to debug tool interactions.
              </p>
            )}
          </div>

          {/* Globus Authentication Section (only shown when feature is enabled) */}
          {features?.globus_auth && (
            <div className="bg-gray-700 rounded-lg p-4">
              <div className="flex items-center justify-between mb-3">
                <label className="text-gray-50 font-medium">Globus Authentication</label>
                <div className="flex items-center gap-2">
                  {globusAuthenticated ? (
                    <span className="flex items-center gap-1 text-sm text-green-400">
                      <CheckCircle className="w-4 h-4" />
                      Connected
                    </span>
                  ) : (
                    <span className="flex items-center gap-1 text-sm text-gray-400">
                      <AlertCircle className="w-4 h-4" />
                      Not connected
                    </span>
                  )}
                </div>
              </div>
              <p className="text-sm text-gray-400 mb-3">
                Log in with Globus to automatically authenticate with ALCF inference endpoints
                and other Globus-scoped services. Your tokens are stored securely on the server.
              </p>

              {globusError && (
                <div className="p-3 atlas-notice-danger border rounded-lg text-sm mb-3">
                  {globusError}
                </div>
              )}

              {/* Show resource servers with token status */}
              {globusAuthenticated && globusStatus?.resource_servers?.length > 0 && (
                <div className="space-y-2 mb-3">
                  {globusStatus.resource_servers.map((rs) => (
                    <div
                      key={rs.resource_server}
                      className="flex items-center justify-between p-2 bg-gray-600 rounded text-sm"
                    >
                      <span className="text-gray-300 font-mono text-xs truncate max-w-[200px]" title={rs.resource_server}>
                        {rs.resource_server}
                      </span>
                      <span className={rs.is_expired ? 'text-red-400' : 'text-green-400'}>
                        {rs.is_expired ? 'Expired' : 'Valid'}
                      </span>
                    </div>
                  ))}
                </div>
              )}

              <div className="flex items-center gap-2">
                {!globusAuthenticated ? (
                  <button
                    onClick={globusLogin}
                    className="flex items-center gap-2 px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 text-white transition-colors text-sm font-medium"
                  >
                    <LogIn className="w-4 h-4" />
                    Log in with Globus
                  </button>
                ) : (
                  <>
                    <button
                      onClick={globusLogout}
                      disabled={globusLoading}
                      className="flex items-center gap-2 px-4 py-2 rounded-lg bg-red-700 hover:bg-red-800 text-white transition-colors text-sm font-medium"
                    >
                      <LogOut className="w-4 h-4" />
                      Disconnect
                    </button>
                    <button
                      onClick={fetchGlobusStatus}
                      disabled={globusLoading}
                      className="flex items-center gap-2 px-3 py-2 rounded-lg bg-gray-600 hover:bg-gray-500 text-gray-200 transition-colors text-sm"
                    >
                      <RefreshCw className={`w-4 h-4 ${globusLoading ? 'animate-spin' : ''}`} />
                      Refresh
                    </button>
                  </>
                )}
              </div>
            </div>
          )}

          {/* Help improve Atlas (fine-tune capture, issue #622) — only when the
              finetune_capture feature flag is enabled. */}
          {features?.finetune_capture && (
            <CaptureConsentSection isOpen={isOpen} />
          )}

        </div>
        )}

        {/* Footer actions (issue #1309). Every tab ends in the same place: a
            way out of the panel. Tools renders its own Save and Close footer;
            General stages a draft, so it gets Save and Close; the other tabs
            apply changes immediately (or save inside their own editors), so
            they get a plain Done that closes through the same guards as the X. */}
        {activeTab !== 'tools' && activeTab !== 'general' && (
        <div className="atlas-theme-footer flex items-center justify-end p-4 border-t border-gray-700 flex-shrink-0">
          <RetroButton variant="primary" onClick={() => requestClose()}>
            Done
          </RetroButton>
        </div>
        )}
        {activeTab === 'general' && (
        <div className="atlas-theme-footer flex items-center justify-between p-6 border-t border-gray-700 flex-shrink-0">
          <RetroButton
            onClick={handleReset}
            className="flex items-center gap-2"
          >
            <RotateCcw className="w-4 h-4" />
            Reset to Defaults
          </RetroButton>

          <div className="flex items-center gap-3">
            <RetroButton onClick={handleCancel}>
              Cancel
            </RetroButton>
            <RetroButton
              variant="primary"
              onClick={handleSaveAndClose}
            >
              Save and Close
            </RetroButton>
          </div>
        </div>
        )}
      </div>
    </div>
  )
}

export default SettingsPanel
