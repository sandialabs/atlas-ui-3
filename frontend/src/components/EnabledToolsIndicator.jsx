import { useChat } from '../contexts/ChatContext'
import { X, ChevronDown, ChevronUp, Wrench, Brain } from 'lucide-react'
import { useState } from 'react'
import { getMcpNameFromKey } from '../utils/mcpKeys'
import { describeAutoApprove } from '../utils/toolApproval'
import { FOCUS_RING } from '../utils/focusRing'
import { memoryBlockReason } from '../utils/memoryAvailability'
import { complianceDisplayName } from '../utils/complianceDisplay'

/**
 * Built-in memory status for the strip: whether the assistant may use memory
 * in this chat, and why not when the switch is on but the chat cannot use it.
 * The same switch as Settings > Memory > Use memory, next to Auto-approve so
 * what the assistant may do stays visible while chatting.
 */
const MemorySwitch = ({ on, setOn, reason, levelLabel, alignTop }) => {
  const state = !on ? 'off' : reason ? 'paused' : 'on'
  const description = state === 'off'
    ? 'Memory is off: the assistant does not read or save memories.'
    : state === 'paused'
      ? `Memory is on but not used in this chat. ${reason}`
      : `Memory is on: the assistant can search and save ${levelLabel ? `${levelLabel} ` : ''}memories in this chat.`
  const text = { off: 'Off', on: 'On', paused: 'Paused' }[state]
  return (
    <>
      <span id="active-tools-memory-help" className="sr-only">{description}</span>
      <button
        type="button"
        role="switch"
        aria-checked={on}
        aria-label="Use memory"
        aria-describedby="active-tools-memory-help"
        data-memory-state={state}
        onClick={() => setOn?.(!on)}
        title={`${description} Click to turn it ${on ? 'off' : 'on'}.`}
        className={`flex-shrink-0 flex items-center gap-1 px-2 py-1 rounded border transition-colors cursor-pointer ${FOCUS_RING} ${alignTop ? 'mt-0.5' : ''} ${
          state === 'on'
            ? 'bg-blue-600 text-white border-blue-500 hover:bg-blue-700'
            : state === 'paused'
              ? 'bg-gray-700 border-gray-600 hover:bg-gray-600 approval-warning-text'
              : 'bg-gray-700 text-gray-300 border-gray-600 hover:bg-gray-600 hover:text-gray-50'
        }`}
      >
        <Brain className="w-3 h-3 sm:hidden" aria-hidden="true" />
        <span className="sm:hidden">{text}</span>
        <span className="hidden sm:inline">Memory: {text}</span>
      </button>
    </>
  )
}

const EnabledToolsIndicator = () => {
  const {
    selectedTools, toggleTool, settings, updateSettings, tools = [],
    features, useMemory: memoryOn = false, setUseMemory, memoryLevel = null,
    complianceEnabled = false, complianceLevels, saveMode,
  } = useChat()
  const [isExpanded, setIsExpanded] = useState(false)
  const autoApproveOn = Boolean(settings?.autoApproveTools)

  const allTools = Array.from(selectedTools).map(key => {
    return { name: getMcpNameFromKey(key, tools), key, type: 'tool' }
  })

  // Memory shows whenever the strip does, and on its own while it is on, so
  // a chat the assistant may write memories from always says so.
  const memoryAvailable = !!features?.memory
  const showMemory = memoryAvailable && (memoryOn || allTools.length > 0)
  const memoryLevelLabel = complianceEnabled && memoryLevel
    ? (complianceDisplayName(complianceLevels, memoryLevel) || memoryLevel)
    : null
  const memoryReason = memoryOn ? memoryBlockReason({ complianceEnabled, memoryLevel, saveMode }) : null

  // Only show tools (prompts are now in the PromptSelector)
  if (allTools.length === 0) {
    if (!showMemory) return null
    return (
      <div className="flex gap-2 text-xs text-gray-400 mb-2 items-center">
        <MemorySwitch on={memoryOn} setOn={setUseMemory} reason={memoryReason} levelLabel={memoryLevelLabel} />
      </div>
    )
  }

  // Threshold for showing compact view
  const COMPACT_THRESHOLD = 5
  const shouldShowCompact = allTools.length > COMPACT_THRESHOLD
  // Removing tools can drop the count back under the threshold while
  // isExpanded is still true, which takes the "Show less" button away with it
  // (review on #876). Derive the layout from both, so the strip falls back to
  // the collapsed single row rather than getting stuck wrapped with no control
  // that can collapse it.
  const isExpandedLayout = shouldShowCompact && isExpanded
  const displayTools = shouldShowCompact && !isExpanded 
    ? allTools.slice(0, COMPACT_THRESHOLD) 
    : allTools

  // Collapsed, the strip is a single row on every viewport (#870): the pill
  // row never wraps — it scrolls horizontally instead, like the follow-up
  // suggestions. Expanded, it wraps into a capped, vertically scrolling block
  // (#876) — with nowrap the extra pills only lengthened a row that already
  // scrolled, so "+N more" looked like it did nothing. The "+N more" toggle
  // and the auto-approve toggle sit outside the scroll region so they stay
  // reachable even when the pills overflow (review).
  return (
    <div className={`flex gap-2 text-xs text-gray-400 mb-2 ${isExpandedLayout ? 'items-start' : 'items-center'}`}>
      <span className={`flex-shrink-0 flex items-center ${isExpandedLayout ? 'mt-1' : ''}`} aria-label="Active Tools">
        <Wrench className="w-3.5 h-3.5 sm:hidden" aria-hidden="true" />
        <span className="hidden sm:inline">Active Tools:</span>
      </span>
      <div
        className={`flex-1 min-w-0 flex items-center gap-1 scrollbar-hide ${
          isExpandedLayout
            ? 'flex-wrap max-h-24 overflow-y-auto'
            : 'flex-nowrap overflow-x-auto'
        }`}
        tabIndex={0}
        aria-label={
          isExpandedLayout
            ? 'Selected tools; scroll vertically to see more'
            : 'Selected tools; scroll horizontally to see more'
        }
      >
        {displayTools.map(item => (
          <div
            key={item.key}
            className="flex-shrink-0 px-2 py-1 rounded flex items-center gap-1 bg-gray-700 text-gray-300"
          >
            <span className="max-w-40 truncate" title={item.name}>{item.name}</span>
            <button
              type="button"
              onClick={() => toggleTool(item.key)}
              className={`hover:bg-red-600 hover:bg-opacity-50 rounded p-0.5 transition-colors flex-shrink-0 ${FOCUS_RING}`}
              title={`Remove ${item.name}`}
              aria-label={`Remove ${item.name}`}
            >
              <X className="w-3 h-3" aria-hidden="true" />
            </button>
          </div>
        ))}
      </div>
      {shouldShowCompact && (
        <button
          type="button"
          onClick={() => setIsExpanded(!isExpanded)}
          aria-expanded={isExpanded}
          className={`flex-shrink-0 px-2 py-1 rounded flex items-center gap-1 bg-gray-600 hover:bg-gray-700 transition-colors text-gray-50 ${FOCUS_RING} ${
            isExpandedLayout ? 'mt-0.5' : ''
          }`}
          title={isExpanded ? 'Show less' : `Show ${allTools.length - COMPACT_THRESHOLD} more`}
        >
          {isExpanded ? (
            <>
              <ChevronUp className="w-3 h-3" />
              <span>Show less</span>
            </>
          ) : (
            <>
              <span>+{allTools.length - COMPACT_THRESHOLD} more</span>
              <ChevronDown className="w-3 h-3" />
            </>
          )}
        </button>
      )}
      {/* Auto-approve lives here rather than on every approval row (#762).
          This strip is the persistent per-conversation status bar, so one
          indicator replaces one pill per tool call — and it stays on screen
          instead of scrolling away with the transcript. A switch with a fixed
          name, so a screen reader hears "Auto-approve tool calls, off" rather
          than a label that rewrites itself; the description says what off and
          on actually do. */}
      <span id="active-tools-auto-approve-help" className="sr-only">
        {describeAutoApprove(autoApproveOn)}
      </span>
      <button
        type="button"
        role="switch"
        aria-checked={autoApproveOn}
        aria-label="Auto-approve tool calls"
        aria-describedby="active-tools-auto-approve-help"
        onClick={() => {
          try {
            updateSettings?.({ autoApproveTools: !autoApproveOn })
          } catch (e) {
            console.error('Failed to toggle auto-approve from the Active Tools strip', e)
          }
        }}
        className={`flex-shrink-0 px-2 py-1 rounded border transition-colors cursor-pointer ${FOCUS_RING} ${
          isExpandedLayout ? 'mt-0.5' : ''
        } ${
          autoApproveOn
            ? 'bg-blue-600 text-white border-blue-500 hover:bg-blue-700'
            : 'bg-gray-700 text-gray-300 border-gray-600 hover:bg-gray-600 hover:text-gray-50'
        }`}
        title={`Auto-approve tool calls is ${autoApproveOn ? 'on' : 'off'}. ${describeAutoApprove(autoApproveOn)} Click to turn it ${autoApproveOn ? 'off' : 'on'}.`}
      >
        {/* Shorter label on phones so the strip leaves room for the pills;
            the switch keeps its full accessible name either way. */}
        <span className="sm:hidden">{autoApproveOn ? 'Auto: On' : 'Auto: Off'}</span>
        <span className="hidden sm:inline">{autoApproveOn ? 'Auto-approve: On' : 'Auto-approve: Off'}</span>
      </button>
      {showMemory && (
        <MemorySwitch on={memoryOn} setOn={setUseMemory} reason={memoryReason} levelLabel={memoryLevelLabel} alignTop={isExpandedLayout} />
      )}
    </div>
  )
}

export default EnabledToolsIndicator