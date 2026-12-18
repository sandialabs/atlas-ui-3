/**
 * Why built-in memory will not run in the current chat, or null when it can.
 *
 * Display only: the server decides every turn (`turn_memory_refusal` in
 * atlas/modules/memory/memory_partition.py) and refuses memory tools on its
 * own. This mirrors the checks the user can act on, so the UI can say why a
 * switched-on memory is not being used instead of failing silently.
 *
 * `saveMode` undefined means unknown (not yet loaded): no reason is given.
 */
export function memoryBlockReason({ complianceEnabled = false, memoryLevel = null, saveMode } = {}) {
  if (saveMode && saveMode !== 'server') {
    return 'Memory is used only in chats saved to the server. Choose "Saved to server" under Save this chat to use it.'
  }
  if (complianceEnabled && !memoryLevel) {
    return 'Memory needs a compliance level. Select a level to use memory.'
  }
  return null
}

// Calendar date of an ISO timestamp, shown as the server stored it (UTC), so
// a memory set to expire on 2026-12-31 reads as that day in every time zone
// and matches the date in the editor.
export function memoryDateLabel(value) {
  if (!value) return ''
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return String(value)
  return d.toLocaleDateString(undefined, { timeZone: 'UTC', year: 'numeric', month: 'short', day: 'numeric' })
}
