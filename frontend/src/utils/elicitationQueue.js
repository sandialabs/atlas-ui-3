/**
 * Pending MCP elicitation requests, oldest first.
 *
 * A server may ask several questions in one round trip (MCP 2026-07-28 lets
 * an InputRequiredResult carry more than one request), and tools running in
 * parallel may each ask one. Only one dialog is shown at a time, so the rest
 * wait here instead of replacing the one on screen: a replaced request would
 * never be answered and its tool would sit until the elicitation timed out.
 */

/** Add a request, ignoring one that is already queued (a replayed event). */
export function enqueueElicitation(queue, request) {
  const list = Array.isArray(queue) ? queue : []
  if (!request || !request.elicitation_id) return list
  if (list.some(item => item.elicitation_id === request.elicitation_id)) return list
  return [...list, request]
}

/** Remove a request that was answered, expired, or is unknown to the server. */
export function settleElicitation(queue, elicitationId) {
  const list = Array.isArray(queue) ? queue : []
  if (!elicitationId) return list
  const next = list.filter(item => item.elicitation_id !== elicitationId)
  return next.length === list.length ? list : next
}

/**
 * Drop queued requests the run no longer holds.
 *
 * A run streams only to the connection that started it, so a tab that picked
 * a question up on reopening the conversation never hears that it was answered
 * elsewhere. `execution` is the run's execution snapshot, which every tab
 * reloads; a queued question of that run that is missing from its
 * `pending_requests` has been settled. Questions of other runs, questions with
 * no run, and questions that arrived after the snapshot was taken are kept.
 */
export function reconcileElicitations(queue, execution) {
  const list = Array.isArray(queue) ? queue : []
  if (!execution || !execution.run_id || typeof execution.revision !== 'number') return list
  const pending = new Set((Array.isArray(execution.pending_requests) ? execution.pending_requests : [])
    .map(request => request && request.elicitation_id)
    .filter(Boolean))
  const next = list.filter((item) => {
    if (item.run_id !== execution.run_id) return true
    // Without the revision its frame produced there is no telling whether the
    // snapshot was taken before the question was asked.
    if (typeof item.execution_revision !== 'number') return true
    if (item.execution_revision > execution.revision) return true
    return pending.has(item.elicitation_id)
  })
  return next.length === list.length ? list : next
}

/**
 * Keep only the questions that belong on screen with `conversationId`.
 *
 * Called when the user opens another conversation or starts a new chat. A
 * question of the conversation left behind would otherwise stay at the head
 * of the queue, over a conversation it has nothing to do with, and hold back
 * every later prompt. It is not lost: its run still holds it, and the server
 * sends it again when that conversation is reopened. A question with no
 * conversation cannot be re-sent that way, so it stays.
 */
export function scopeElicitations(queue, conversationId) {
  const list = Array.isArray(queue) ? queue : []
  const next = list.filter(item => !item.conversation_id || item.conversation_id === conversationId)
  return next.length === list.length ? list : next
}
