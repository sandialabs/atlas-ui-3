/* eslint-disable react-refresh/only-export-components -- build-only contrast fixture, never hot-reloaded */
/**
 * Browser contrast fixture (PR #1175 review): mounts the shipped Atlas
 * components that carry themed text, so check-retro-browser.py measures the
 * real markup and classes instead of hand-copied class names.
 *
 * Built as one classic (IIFE) script by ./vite.config.js; the checker inlines
 * it next to the production stylesheet from `npm run build` and then calls
 * window.__atlasContrastFixture.setTheme(id) for every registered theme, so
 * theme-dependent markup (retro window glyphs, Settings captions) re-renders.
 *
 * Contexts that need a backend are replaced by inert stubs (./stubs); nothing
 * here fetches, opens a socket, or executes tools.
 */
import { useEffect } from 'react'
import { createRoot } from 'react-dom/client'
import { flushSync } from 'react-dom'
import { MemoryRouter } from 'react-router-dom'
import { ThemeProvider, useTheme } from '../../src/contexts/ThemeContext'
import { THEME_REGISTRY } from '../../src/themes/themeRegistry'
import ComplianceBanner from '../../src/components/ComplianceBanner'
import { ToastProvider, DialogProvider } from '../../src/components/ui/ToastProvider'
import { useToast } from '../../src/components/ui/toastContext'
import Header from '../../src/components/Header'
import Message from '../../src/components/Message'
import SettingsPanel from '../../src/components/SettingsPanel'
import AgentQuestionPrompt from '../../src/components/AgentQuestionPrompt'
import { ConversationTreeRow } from '../../src/components/ConversationTreeRow'
import { RetroWindow, RetroWorkbench, RetroButton } from '../../src/themes/RetroControls'
import { FixtureChatProvider, BASE_CHAT } from './stubs/ChatContext'
import { installFixtureFetch, fixtureFetchesPending, FIXTURE_FILES } from './stubs/fetchFixtures'
import ComposerNotice from '../../src/components/ComposerNotice'
import AgentModeNoToolsBanner from '../../src/components/AgentModeNoToolsBanner'
import AgentRunStatus from '../../src/components/AgentRunStatus'
import EnabledToolsIndicator from '../../src/components/EnabledToolsIndicator'
import EnabledDataSourcesIndicator from '../../src/components/EnabledDataSourcesIndicator'
import LogViewer from '../../src/components/LogViewer'
import FilesPage from '../../src/components/FilesPage'
import AllFilesView from '../../src/components/AllFilesView'
import SessionFilesView from '../../src/components/SessionFilesView'
import TelemetryDashboard from '../../src/components/TelemetryDashboard'
import AdminDashboard from '../../src/components/AdminDashboard'
import AdminModal from '../../src/components/AdminModal'
import HelpPage from '../../src/components/HelpPage'
import MarketplacePanel from '../../src/components/MarketplacePanel'
import { WifiOff, Wrench, Image } from 'lucide-react'
import ToolsPanel from '../../src/components/ToolsPanel'
import PromptSelector from '../../src/components/PromptSelector'
import WorkspaceSelector from '../../src/components/WorkspaceSelector'
import ToolSelector from '../../src/components/ToolSelector'
import GatewayModelPicker from '../../src/components/GatewayModelPicker'
import ContextUsageMeter from '../../src/components/ContextUsageMeter'
import ConversationLoadMore from '../../src/components/ConversationLoadMore'
import CanvasPanel from '../../src/components/CanvasPanel'
import ElicitationDialog from '../../src/components/ElicitationDialog'
import TokenInputModal from '../../src/components/TokenInputModal'
import PromptManager from '../../src/components/PromptManager'
import CaptureConsentSection from '../../src/components/CaptureConsentSection'

const noop = () => {}
const BASE_FEATURES = BASE_CHAT.features

const LOGS = ['error', 'warning', 'alert', 'info', 'notice', 'debug', 'trace'].map(level => ({
  role: 'system', type: 'tool_log', log_level: level,
  content: `${level} log line from the calculator tool`,
}))

const TRANSCRIPT = [
  { role: 'user', content: 'Show me a link and a short code sample.' },
  {
    role: 'assistant',
    content: 'Here is the [theme registry doc](https://example.invalid/docs) and code:\n\n'
      + '```javascript\nconst theme = "win95" // comment\nrender({ id: theme, samples: 55 })\n```',
  },
  {
    role: 'system', type: 'tool_call', tool_name: 'calculator_evaluate', server_name: 'calculator',
    status: 'completed', arguments: { expression: '6 * 7' }, result: '{"result": 42}',
  },
  {
    role: 'system', type: 'tool_call', tool_name: 'calculator_evaluate', server_name: 'calculator',
    status: 'failed', arguments: { expression: '1 / 0' }, result: 'ZeroDivisionError: division by zero',
  },
  {
    role: 'system', type: 'tool_call', tool_name: 'atlas_sleep', server_name: 'atlas',
    status: 'interrupted', arguments: { seconds: 2 }, result: 'Stopped by the user',
  },
  ...LOGS,
  { role: 'system', type: 'system', subtype: 'file-attaching', text: 'Attaching report.pdf...' },
  { role: 'system', type: 'system', subtype: 'file-attached', text: 'Attached report.pdf' },
  { role: 'system', type: 'system', subtype: 'file-attach-error', text: 'Could not attach notes.bin' },
  { role: 'system', type: 'system', subtype: 'other', content: 'System notice: model switched' },
  { role: 'system', content: 'Plain system notice' },
  { role: 'system', type: 'agent_status', content: 'Agent step 2 of 5' },
  { role: 'system', type: 'agent_reason', content: 'Reasoning: compare the two results first.' },
]

const APPROVAL = {
  role: 'system', type: 'tool_approval_request', status: 'pending',
  tool_call_id: 'call-fixture', tool_name: 'calculator_evaluate', server_name: 'calculator',
  arguments: { expression: '2 ** 10', precision: 4 }, allow_edit: true,
  admin_required: false,
}

const CONVERSATIONS = [
  { id: 'c1', title: 'Quarterly numbers', preview: 'What were the totals?', updated_at: '2026-11-10T14:00:00Z', message_count: 12, _depth: 0, _childCount: 0 },
  { id: 'c2', title: 'Theme review', preview: 'Show me the gallery', updated_at: '2026-11-09T10:00:00Z', message_count: 4, _depth: 0, _childCount: 2 },
  { id: 'c3', title: 'Sub-run', preview: 'Child conversation', updated_at: '2026-11-08T09:00:00Z', message_count: 2, _depth: 1, _childCount: 0 },
]
const RUNS = ['queued', 'running', 'waiting_for_input', 'failed', 'cancelled']

// Composer state that shows every warning row and both indicator strips.
const COMPOSER_CHAT = {
  features: { tools: true, rag: true, chat_history: true, retro_themes: true },
  selectedTools: new Set(['calculator_evaluate', 'code_runner_run']),
  tools: [
    { server: 'calculator', description: 'Math', tools: ['evaluate'], tool_count: 1 },
    { server: 'code_runner', description: 'Run code', tools: ['run'], tool_count: 1 },
  ],
  ragSources: [{ serverName: 'docs', id: 'handbook', label: 'Team handbook' }],
  selectedDataSources: new Set(['docs:handbook']),
}
const PAGE_CHAT = {
  token: 'fixture', isInAdminGroup: true,
  tools: COMPOSER_CHAT.tools,
  prompts: [{ server: 'prompt_library', description: 'Shared prompts', prompts: [{ name: 'summarize', description: 'Summarize a document' }], prompt_count: 1 }],
  features: { ...COMPOSER_CHAT.features, marketplace: true },
}
const SESSION_FILES = {
  total_files: 2,
  files: FIXTURE_FILES.slice(0, 2).map(f => ({ ...f, name: f.filename, extension: f.filename.split('.').pop() })),
  categories: { document: [FIXTURE_FILES[0]], image: [FIXTURE_FILES[1]] },
}
const HEALTH = {
  title: 'System health',
  content: { type: 'health', overallStatus: 'warning', components: [
    { component: 'MCP servers', status: 'healthy', details: { connected: 1 } },
    { component: 'Chat history', status: 'warning' },
    { component: 'Object storage', status: 'error' },
  ] },
}
const MCP_HEALTH = {
  title: 'MCP health',
  content: { type: 'mcp-health', healthSummary: { overall_status: 'degraded', healthy_count: 1, total_count: 2, last_check: 1794340000, check_interval: 60, servers: {
    calculator: { status: 'healthy', last_check: 1794340000, response_time_ms: 12 },
    code_runner: { status: 'unhealthy', last_check: 1794340000, error_message: 'connection refused' },
  } } },
}

// Chat-side panels (composer selectors, Tools tab, canvas, prompts) with
// synthetic servers, prompts, workspaces and usage. Popovers are opened by
// ready() (data-contrast-open) so their menus are measured, not just triggers.
const PANEL_CHAT = {
  features: { tools: true, rag: false, custom_prompts: true, workspaces: true, chat_history: true, retro_themes: true, compliance_levels: false },
  tools: [
    { server: 'calculator', description: 'Evaluate arithmetic expressions', short_description: 'Math', author: 'Atlas team', help_email: 'help@example.invalid', tools: ['evaluate', 'convert_units'], tool_count: 2 },
    { server: 'code_runner', description: 'Run short Python snippets in a sandbox', short_description: 'Run code', author: 'Atlas team', tools: ['run'], tool_count: 1, is_exclusive: true },
  ],
  prompts: [
    { server: 'prompt_library', description: 'Shared prompts', prompts: [{ name: 'summarize', description: 'Summarize a document in five bullets' }, { name: 'review', description: 'Review a pull request' }], prompt_count: 2 },
  ],
  selectedTools: new Set(['calculator_evaluate']),
  selectedPrompts: new Set(['prompt_library_summarize']),
  activePromptKey: 'prompt_library_summarize',
  userPrompts: [{ id: 'u1', name: 'Release notes', content: 'Write release notes for the attached changes.' }],
  personas: [{ id: 'p1', name: 'Careful reviewer', content: 'You review documents for errors and unclear wording.' }],
  workspaces: [
    { id: 'w1', name: 'Quarterly report', config: { tools: ['calculator_evaluate'], prompts: [] } },
    { id: 'w2', name: 'Code review', config: { tools: ['code_runner_run'], prompts: ['prompt_library_review'] } },
  ],
  activeWorkspaceId: 'w1',
  workspacesLoading: false,
  canvasContent: '# Canvas notes\n\nA **sample** canvas with a [link](https://example.invalid/doc) and code:\n\n```python\ntotal = sum([6, 7])  # comment\nprint(total)\n```\n\n> Quoted note\n\n| Item | Count |\n| --- | --- |\n| Tools | 2 |\n',
  canvasFiles: [],
  currentCanvasFileIndex: 0,
  userPromptsError: 'Could not load your prompts: the server returned 503. Try again shortly.',
  userPromptsLoading: false,
  personasError: null,
}
const CONTEXT_USAGE = {
  enabled: true, isCompacting: false, autoCompact: true, setAutoCompact: noop, compactNow: () => false,
  usage: { estimated_tokens: 5200, context_window: 8192, window_source: 'model_config', estimate_method: 'tokenizer', usable_tokens: 7168, threshold_tokens: 6100, provider_last_prompt_tokens: 4980, reported_calls: 3, cumulative_prompt_tokens: 12400, cumulative_completion_tokens: 2100, checkpoints: 1 },
}
const GATEWAY = { name: 'team_gateway', display_name: 'Team gateway', description: 'Models your LiteLLM teams may call', supports_tools: true, supports_vision: false }
const ELICITATION = {
  elicitation_id: 'el-1', tool_name: 'report_builder',
  message: 'The report tool needs a few details before it continues.',
  response_schema: {
    type: 'object', required: ['title', 'format'],
    properties: {
      title: { type: 'string', description: 'Report title' },
      pages: { type: 'number', description: 'Maximum pages', default: 4 },
      format: { type: 'string', enum: ['PDF', 'Markdown'], description: 'Output format' },
      include_charts: { type: 'boolean', description: 'Add charts' },
    },
  },
}

function ThemeHandle() {
  const { setTheme, setAllowedThemes, setCustomization } = useTheme()
  // Browser contrast fixture intentionally enables every locally bundled
  // themes. Production still defaults to the administrator's Light/Dark policy.
  useEffect(() => {
    setAllowedThemes(THEME_REGISTRY.map(theme => theme.id))
  }, [setAllowedThemes])
  useEffect(() => {
    window.__atlasContrastFixture = {
      setTheme(id) { flushSync(() => setTheme(id)) },
      setAccent(accent) { flushSync(() => setCustomization({ accent })) },
      // Pages load their (stubbed) data in effects; resolve once every
      // stubbed fetch has settled and React has committed the result.
      async ready() {
        // Open composer popovers and Tools-tab rows like a user would.
        for (const region of document.querySelectorAll('[data-contrast-open]')) {
          const triggers = [...region.querySelectorAll('[aria-expanded="false"]')]
          const chosen = region.dataset.contrastOpen === 'all' ? triggers : triggers.slice(0, 1)
          flushSync(() => chosen.forEach(el => el.click()))
        }
        for (let i = 0; i < 200; i++) {
          await new Promise(resolve => setTimeout(resolve, 25))
          if (fixtureFetchesPending() === 0 && i > 8) return true
        }
        return false
      },
    }
  }, [setTheme, setCustomization])
  return null
}

// Persistent toasts of every kind, one with an inline action.
function ToastSamples() {
  const toast = useToast()
  useEffect(() => {
    toast.success('Conversation saved', { duration: 0 })
    toast.error('Upload failed: report.pdf is too large', { duration: 0, action: { label: 'Retry', onClick: noop } })
    toast.info('Theme changed to Windows XP Luna', { duration: 0, action: { label: 'Undo', onClick: noop } })
  }, []) // eslint-disable-line react-hooks/exhaustive-deps
  return null
}

function Region({ name, className = '', children, ...props }) {
  return <section data-contrast-region={name} className={className} {...props}>{children}</section>
}

function Fixture() {
  return (
    <ThemeProvider>
      <ThemeHandle />
      <MemoryRouter>
        <ToastProvider>
          <DialogProvider>
            <FixtureChatProvider value={{}}>
              {/* App.jsx desktop shell classes, so retro desktop fills apply. */}
              <div className="atlas-theme-desktop flex flex-col w-full bg-gray-900 text-gray-200">
                {/* The real top-of-shell classification component; never a
                    themed or hand-copied visual approximation. */}
                <FixtureChatProvider value={{
                  complianceEnabled: true,
                  complianceLevels: [{
                    name: 'CUI', aliases: [], allowed_with: ['CUI'],
                    banner: { label: 'CONTROLLED UNCLASSIFIED INFORMATION',
                      background_color: '#502B85', text_color: '#FFFFFF',
                      pattern: { type: 'edge_stripes', color: '#9871B9', width: 8, angle: 45 } },
                  }],
                  activeComplianceFilter: 'CUI', activeConversationId: null,
                  messages: [], activeConversationClassification: null,
                }}>
                  <Region name="classification-banner"><ComplianceBanner /></Region>
                </FixtureChatProvider>
                <Region name="header">
                  <Header
                    onToggleSidebar={noop} onToggleRag={noop} onToggleFiles={noop}
                    onToggleCanvas={noop} onCloseCanvas={noop} onToggleSettings={noop}
                  />
                </Region>
                <div className="flex">
                  {/* Sidebar.jsx <aside> surface around the real conversation rows. */}
                  <Region name="conversation-metadata" className="bg-gray-800 border-r border-gray-700 w-72">
                    <div className="py-1" role="list" aria-label="Conversations">
                      {CONVERSATIONS.map((conv, i) => (
                        <ConversationTreeRow
                          key={conv.id} conv={conv} isActive={i === 0} isGroupCollapsed={false}
                          shownRun={i === 1 ? { status: 'running' } : null}
                          classification={i === 0 ? 'Public' : null} showClassification={i === 0}
                          formatDate={value => value.slice(0, 10)}
                          onOpen={noop} onContextMenu={noop} onToggleCollapsed={noop}
                        />
                      ))}
                      {RUNS.map(status => (
                        <ConversationTreeRow
                          key={status}
                          conv={{ id: status, title: `Run ${status}`, preview: '', updated_at: '2026-11-07T00:00:00Z', message_count: 1, _depth: 0, _childCount: 0 }}
                          isActive={false} isGroupCollapsed={false} shownRun={{ status }}
                          formatDate={value => value.slice(0, 10)}
                          onOpen={noop} onContextMenu={noop} onToggleCollapsed={noop}
                        />
                      ))}
                    </div>
                  </Region>
                  <main className="flex-1 min-w-0 p-4 space-y-4">
                    <Region name="transcript" className="space-y-4">
                      {TRANSCRIPT.map((message, index) => <Message key={index} message={message} />)}
                    </Region>
                    <Region name="approval-prompt-compact">
                      <Message message={APPROVAL} />
                    </Region>
                    <FixtureChatProvider value={{ settings: { compactMessages: false } }}>
                      <Region name="approval-prompt-classic" className="space-y-4">
                        <Message message={{ ...APPROVAL, tool_call_id: 'call-classic' }} />
                        <Message message={TRANSCRIPT[2]} />
                        <Message message={LOGS[0]} />
                      </Region>
                    </FixtureChatProvider>
                    <Region name="agent-input">
                      <AgentQuestionPrompt question="Which report should I summarize?" onAnswer={noop} />
                    </Region>
                    <Region name="retro-controls">
                      <RetroWindow title="Fixture window">
                        <RetroButton>Plain action</RetroButton>
                        <RetroButton variant="primary">Primary action</RetroButton>
                        <RetroButton disabled>Disabled action</RetroButton>
                      </RetroWindow>
                      <RetroWorkbench />
                    </Region>
                  </main>
                </div>
                {/* ChatArea composer plate with its warning rows (real components). */}
                <FixtureChatProvider value={COMPOSER_CHAT}>
                  <Region name="composer-notices" className="atlas-composer-plate p-4 border-t border-gray-700">
                    <ComposerNotice tone="info" role="status"><span>Choose a model to start chatting.</span></ComposerNotice>
                    {/* Remaining generated notice tones (used by toasts, admin status pills, log levels). */}
                    <ComposerNotice tone="success"><span>Success tone notice</span></ComposerNotice>
                    <ComposerNotice tone="alert"><span>Alert tone notice</span></ComposerNotice>
                    <ComposerNotice tone="agent"><span>Agent tone notice</span></ComposerNotice>
                    <ComposerNotice tone="danger" icon={WifiOff} role="status">
                      <span>Your session ended. <a href="#signin" className="underline font-medium hover:decoration-2">Sign in again</a> to continue chatting.</span>
                    </ComposerNotice>
                    <ComposerNotice tone="warning" icon={Wrench}><span><strong>Mock model</strong> does not support tool/function calling.</span></ComposerNotice>
                    <ComposerNotice tone="warning" icon={Image}><span><strong>Mock model</strong> does not support vision/image input.</span></ComposerNotice>
                    <AgentRunStatus isAgentRunning currentAgentStep={2} onStop={noop} />
                    <AgentRunStatus isAgentRunning waitingForAnswer onStop={noop} />
                    <EnabledToolsIndicator />
                    <EnabledDataSourcesIndicator />
                    <AgentModeNoToolsBanner toolsEnabled currentModelToolSupport={false} currentModelLabel="Mock model" onTurnOff={noop} />
                    <AgentModeNoToolsBanner toolsEnabled={false} onTurnOff={noop} />
                  </Region>
                </FixtureChatProvider>
                {/* Routed pages and admin views outside the chat. */}
                <FixtureChatProvider value={PAGE_CHAT}>
                  <Region name="page-logviewer"><LogViewer /></Region>
                  <Region name="page-files"><FilesPage /></Region>
                  <Region name="files-panel-all" className="bg-gray-800"><AllFilesView /></Region>
                  <Region name="files-panel-session" className="bg-gray-800">
                    <SessionFilesView files={SESSION_FILES} onDownloadFile={noop} onDeleteFile={noop} taggedFiles={new Set()} onToggleFileTag={noop} />
                  </Region>
                  {['overview', 'tools', 'llm', 'rag', 'session'].map(tab => (
                    <Region key={tab} name={`page-telemetry-${tab}`}><TelemetryDashboard initialTab={tab} /></Region>
                  ))}
                  <Region name="page-admin"><AdminDashboard /></Region>
                  <Region name="admin-modal-health"><AdminModal data={HEALTH} onClose={noop} onSave={noop} onDownload={noop} addNotification={noop} /></Region>
                  <Region name="admin-modal-mcp"><AdminModal data={MCP_HEALTH} onClose={noop} onSave={noop} onDownload={noop} addNotification={noop} /></Region>
                  <Region name="page-help"><HelpPage /></Region>
                  <Region name="page-marketplace"><MarketplacePanel /></Region>
                </FixtureChatProvider>
                {/* Chat-side panels: composer selectors (popovers opened), the
                    Tools tab, canvas, prompt manager, dialogs and error boxes. */}
                <FixtureChatProvider value={PANEL_CHAT}>
                  <div className="atlas-composer-plate p-4 border-t border-gray-700 space-y-56 pb-72">
                    <Region name="composer-tool-selector" data-contrast-open="first" className="relative pt-80"><ToolSelector /></Region>
                    <Region name="composer-prompt-selector" data-contrast-open="first" className="relative pt-96"><PromptSelector /></Region>
                    <Region name="composer-workspace-selector" data-contrast-open="first" className="relative"><WorkspaceSelector placement="down" /></Region>
                    <Region name="composer-context-meter" data-contrast-open="first" className="relative pt-96"><ContextUsageMeter contextCompaction={CONTEXT_USAGE} /></Region>
                  </div>
                  <Region name="model-gateway-picker" className="bg-gray-800 w-96">
                    <GatewayModelPicker gateway={GATEWAY} currentModel="team_gateway::team-a::review-mock" onSelect={noop} user="reviewer@example.com" />
                    <GatewayModelPicker gateway={{ ...GATEWAY, name: 'broken_gateway', display_name: 'Broken gateway' }} currentModel="" onSelect={noop} user="reviewer@example.com" />
                  </Region>
                  <Region name="sidebar-load-more" className="bg-gray-800 w-72">
                    <ConversationLoadMore hasMore loading={false} error={null} onLoadMore={noop} />
                    <ConversationLoadMore hasMore loading error={null} onLoadMore={noop} />
                    <ConversationLoadMore hasMore loading={false} error="Could not load more conversations." onLoadMore={noop} />
                  </Region>
                  <Region name="settings-tools" data-contrast-open="all" className="bg-gray-800">
                    <ToolsPanel isOpen embedded onClose={noop} />
                  </Region>
                  <Region name="settings-prompts" className="bg-gray-800 p-6"><PromptManager /></Region>
                  <Region name="settings-capture-consent" className="bg-gray-800 p-6"><CaptureConsentSection isOpen /></Region>
                  <Region name="canvas-panel"><CanvasPanel isOpen onClose={noop} onWidthChange={noop} onToggleSize={noop} onToggleOrientation={noop} /></Region>
                  <FixtureChatProvider value={{ ...PANEL_CHAT, canvasContent: '', customUIContent: { type: 'error', content: 'Custom UI from report_builder failed to render.' } }}>
                    <Region name="canvas-panel-error"><CanvasPanel isOpen onClose={noop} onWidthChange={noop} onToggleSize={noop} onToggleOrientation={noop} /></Region>
                  </FixtureChatProvider>
                  <Region name="elicitation-dialog"><ElicitationDialog elicitation={ELICITATION} /></Region>
                  <Region name="token-modal">
                    <TokenInputModal isOpen serverName="code_runner" onClose={noop} onUpload={noop} isLoading={false} error="That token was rejected by code_runner (401). Check it and try again." />
                  </Region>
                </FixtureChatProvider>
                <Region name="toasts"><ToastProvider><ToastSamples /></ToastProvider></Region>
                <Region name="settings">
                  <SettingsPanel isOpen onClose={noop} initialTab="general" />
                </Region>
                {/* General tab with the Globus section and its error box. */}
                <FixtureChatProvider value={{ features: { ...BASE_FEATURES, globus_auth: true } }}>
                  <Region name="settings-globus-error">
                    <SettingsPanel isOpen onClose={noop} initialTab="general" />
                  </Region>
                </FixtureChatProvider>
              </div>
            </FixtureChatProvider>
          </DialogProvider>
        </ToastProvider>
      </MemoryRouter>
    </ThemeProvider>
  )
}

// A focused render-only view for classification-banner screenshot evidence.
// It mounts the real shell/banner/chrome; the context contains synthetic CUI
// metadata and never connects to a backend or stores real protected data.
function BannerProofView() {
  const { themeDefinition } = useTheme()
  return (
    <FixtureChatProvider value={{
      ...BASE_CHAT,
      complianceEnabled: true,
      complianceLevels: [{
        name: 'CUI', aliases: [], allowed_with: ['CUI'],
        banner: {
          label: 'CONTROLLED UNCLASSIFIED INFORMATION',
          background_color: '#502B85', text_color: '#FFFFFF',
          pattern: { type: 'edge_stripes', color: '#9871B9', width: 8, angle: 45 },
        },
      }],
      activeComplianceFilter: 'CUI',
      activeConversationId: null, messages: [], activeConversationClassification: null,
    }}>
      <div className="atlas-theme-desktop flex flex-col w-full min-h-screen bg-gray-900 text-gray-200">
        <ComplianceBanner />
        <Header
          onToggleSidebar={noop} onToggleRag={noop} onToggleFiles={noop}
          onToggleCanvas={noop} onCloseCanvas={noop} onToggleSettings={noop}
        />
        <main className="p-8 space-y-5 max-w-4xl mx-auto w-full">
          <h1 className="text-2xl font-semibold">Theme policy verification</h1>
          <p className="text-sm text-gray-200">
            Synthetic CUI classification banner. The banner stays independently
            configured while the application theme changes.
          </p>
          <RetroWindow title={'Atlas UI 3 · ' + themeDefinition.name}>
            <div className="space-y-3">
              <p>Representative application content and native themed controls.</p>
              <div className="flex gap-3">
                <RetroButton>Secondary action</RetroButton>
                <RetroButton variant="primary">Primary action</RetroButton>
              </div>
            </div>
          </RetroWindow>
          <RetroWorkbench />
        </main>
      </div>
    </FixtureChatProvider>
  )
}
function BannerProofRoot() {
  return (
    <ThemeProvider>
      <ThemeHandle />
      <MemoryRouter>
        <ToastProvider>
          <DialogProvider>
            <BannerProofView />
          </DialogProvider>
        </ToastProvider>
      </MemoryRouter>
    </ThemeProvider>
  )
}

// Expand tool-call details (input arguments + output) like a user who opened them.
try { localStorage.setItem('toolDetailsCollapsed', 'false') } catch { /* file:// storage */ }
installFixtureFetch()
const root = createRoot(document.getElementById('fixture-root'))
flushSync(() => root.render(window.__atlasBannerOnly ? <BannerProofRoot /> : <Fixture />))
