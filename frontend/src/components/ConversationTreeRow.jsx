// One row of the conversation history tree (issue #1081).
//
// Kept separate from Sidebar so the tree-specific markup -- indentation,
// chevron, child count, branch connector and the folded status marker -- does
// not grow the sidebar's already large component. Every row is still one
// conversation: navigation, context menu and active styling are the same for a
// root and for a grandchild.

const RUN_INDICATORS = {
  queued: { label: 'Queued', dot: 'bg-blue-400', text: 'atlas-fg-info', pulse: true },
  running: { label: 'Running', dot: 'bg-green-400', text: 'atlas-fg-success', pulse: true },
  waiting_for_input: { label: 'Needs approval', dot: 'bg-amber-400', text: 'atlas-fg-warning', pulse: true },
  failed: { label: 'Failed', dot: 'bg-red-400', text: 'atlas-fg-danger', pulse: false },
  cancelled: { label: 'Stopped', dot: 'bg-gray-500', text: 'text-gray-400', pulse: false },
}

export function RunIndicator({ run, count = 0 }) {
  // `completed` is deliberately absent: a finished run is just a conversation
  // with new messages in it, and a permanent green tick on every row it ever
  // touched would be noise.
  let style = run && RUN_INDICATORS[run.status]
  if (!style) return null
  // The server ended this run (its coordination service was lost) and its
  // turn was not saved: not an error the run itself hit (issue #1218).
  if (run.status === 'failed' && run.end_reason === 'fenced') {
    style = { ...style, label: 'Interrupted', hint: 'Interrupted because the server lost its coordination service. This response was not saved; send the message again.' }
  }
  // A collapsed parent folds its subtree's runs into one marker. The count
  // says how many conversations are in that state, not how many runs -- a
  // conversation has at most one non-terminal run.
  const label = count > 1 ? `${style.label} (${count})` : style.label
  return (
    <span className={`flex items-center gap-1 text-xs whitespace-nowrap ${style.text}`} title={style.hint || run.error || label}>
      <span className={`h-1.5 w-1.5 rounded-full ${style.dot} ${style.pulse ? 'animate-pulse' : ''}`} />
      {label}
    </span>
  )
}

// How a conversation was launched (issue #1187), from its saved metadata or,
// before the first save, from its live run. Only origins listed here are
// marked: a conversation the user started in the browser has none. The label
// says what the user cares about (it was started programmatically), not which
// interface did it; the tooltip names the interface.
const LAUNCH_ORIGINS = {
  agent_runs_api: { label: 'AUTO', description: 'Started programmatically via the Agent Runs API.' },
}

// Deliberately unlike the neighbouring markers: an outlined uppercase tag
// before the title, where the sub-conversation count and the classification
// are filled grey pills and a run state is a coloured dot with a word.
export function LaunchOriginBadge({ origin }) {
  const style = LAUNCH_ORIGINS[origin]
  if (!style) return null
  return (
    <span
      className="text-[10px] leading-4 font-semibold tracking-wide uppercase border border-cyan-700 text-cyan-300 px-1 rounded-sm flex-shrink-0"
      data-testid="conversation-launch-origin"
      title={style.description}
      aria-label={style.description}
    >
      {style.label}
    </span>
  )
}

export function ConversationTreeRow({
  conv,
  isActive,
  isGroupCollapsed,
  shownRun,
  refusal,
  classification,
  showClassification,
  formatDate,
  onOpen,
  onContextMenu,
  onToggleCollapsed,
}) {
  const childLabel = `${conv._childCount} sub-conversation${conv._childCount === 1 ? '' : 's'}`
  return (
    // Plain list semantics: the chevron is a real button with aria-expanded,
    // and indentation shows depth. A full ARIA tree pattern would promise
    // roving focus and arrow-key navigation this row does not implement.
    <div
      role="listitem"
      onClick={onOpen}
      onContextMenu={onContextMenu}
      title={refusal || undefined}
      style={{ paddingLeft: `${12 + conv._depth * 14}px` }}
      className={`py-2 pr-3 cursor-pointer border-l-2 border-b border-b-gray-700/50 transition-colors ${
        refusal ? 'opacity-50 ' : ''
      }${
        conv._optimistic
          ? 'bg-gray-750 border-l-blue-400 opacity-80'
          : isActive
            ? 'bg-gray-700 border-l-blue-500'
            : 'border-l-transparent hover:bg-gray-750 hover:border-l-gray-600'
      }`}
    >
      <div className="min-w-0 overflow-hidden">
        <div className="flex items-center gap-1 min-w-0">
          {conv._hasChildren ? (
            <button
              onClick={onToggleCollapsed}
              aria-label={isGroupCollapsed ? 'Expand sub-conversations' : 'Collapse sub-conversations'}
              aria-expanded={!isGroupCollapsed}
              title={isGroupCollapsed ? `Show ${childLabel}` : 'Hide sub-conversations'}
              className="p-0.5 -ml-1 rounded text-gray-400 hover:text-gray-200 hover:bg-gray-700 flex-shrink-0"
            >
              <svg
                xmlns="http://www.w3.org/2000/svg"
                className={`h-3.5 w-3.5 transition-transform ${isGroupCollapsed ? '' : 'rotate-90'}`}
                fill="none"
                viewBox="0 0 24 24"
                stroke="currentColor"
              >
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="m9 5 7 7-7 7" />
              </svg>
            </button>
          ) : conv._depth > 0 ? (
            <svg
              aria-hidden="true"
              xmlns="http://www.w3.org/2000/svg"
              className="h-3 w-3 atlas-text-gray-600 flex-shrink-0"
              fill="none"
              viewBox="0 0 24 24"
              stroke="currentColor"
            >
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 4v9a3 3 0 0 0 3 3h6m-4-4 4 4-4 4" />
            </svg>
          ) : null}
          <LaunchOriginBadge origin={conv.launch_origin} />
          <div className="text-sm text-gray-200 truncate" title={conv.title}>
            {conv.title || 'Untitled'}
          </div>
          {conv._hasChildren && (
            <span
              className="text-xs bg-gray-700 text-gray-300 px-1.5 py-0.5 rounded flex-shrink-0"
              data-testid="conversation-child-count"
              title={childLabel}
            >
              {conv._childCount}
            </span>
          )}
        </div>
        {conv.preview && (
          <div className={`text-xs truncate mt-0.5 ${conv._optimistic ? 'atlas-fg-info' : 'text-gray-400'}`}>
            {conv.preview}
          </div>
        )}
        <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 mt-1">
          <span className="text-xs atlas-text-gray-600 whitespace-nowrap">{formatDate(conv.updated_at)}</span>
          <span className="text-xs atlas-text-gray-600 whitespace-nowrap">{conv.message_count} msgs</span>
          {showClassification && classification && (
            <span
              className="text-xs bg-gray-700 text-gray-300 px-1.5 py-0.5 rounded"
              data-testid="conversation-classification"
            >
              {classification}
            </span>
          )}
          <RunIndicator run={shownRun} count={conv._hasChildren && isGroupCollapsed ? shownRun?.count : 0} />
        </div>
        {conv.tags && conv.tags.length > 0 && (
          <div className="flex flex-wrap gap-1 mt-1">
            {conv.tags.map(tag => (
              <span key={tag} className="text-xs bg-gray-700 text-gray-400 px-1.5 py-0.5 rounded">
                {tag}
              </span>
            ))}
          </div>
        )}
      </div>
    </div>
  )
}
