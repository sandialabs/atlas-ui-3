import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createWebSocketHandler, cleanupStreamState } from './websocketHandlers'

const makeDeps = () => {
  return {
    addMessage: vi.fn(),
    mapMessages: vi.fn(fn => {
      // simple helper to let tests inspect mapping function behavior
      const sample = [{ tool_call_id: 'call-1', status: 'calling' }]
      fn(sample)
    }),
    setIsThinking: vi.fn(),
    setIsAgentRunning: vi.fn(),
    setCurrentAgentStep: vi.fn(),
    setAgentPendingQuestion: vi.fn(),
    setCanvasContent: vi.fn(),
    setCanvasFiles: vi.fn(),
    setCurrentCanvasFileIndex: vi.fn(),
    setCustomUIContent: vi.fn(),
    setIsCanvasOpen: vi.fn(),
    setSessionFiles: vi.fn(),
    getFileType: vi.fn(),
    triggerFileDownload: vi.fn(),
    addAttachment: vi.fn(),
    resolvePendingFileEvent: vi.fn(),
    setIsSynthesizing: vi.fn(),
    streamToken: vi.fn(),
    streamEnd: vi.fn(),
  }
}

describe('createWebSocketHandler – intermediate updates', () => {
  it('adds a rich system message for system_message updates', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    const payload = {
      type: 'intermediate_update',
      update_type: 'system_message',
      data: {
        message: 'Stage 1 complete',
        subtype: 'success',
        tool_call_id: 'tool-123',
        tool_name: 'progress_tool',
      },
    }

    handler(payload)

    expect(deps.addMessage).toHaveBeenCalledTimes(1)
    const msg = deps.addMessage.mock.calls[0][0]
    expect(msg).toMatchObject({
      role: 'system',
      content: 'Stage 1 complete',
      type: 'system',
      subtype: 'success',
      tool_call_id: 'tool-123',
      tool_name: 'progress_tool',
    })
    expect(typeof msg.timestamp).toBe('string')
  })

  it('updates canvas files and respects display hints for progress_artifacts', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    const payload = {
      type: 'intermediate_update',
      update_type: 'progress_artifacts',
      data: {
        artifacts: [
          {
            name: 'ignore.txt',
            b64: 'AAA',
            mime: 'text/plain',
          },
          {
            name: 'chart.html',
            b64: 'BASE64',
            mime: 'text/html',
            viewer: 'html',
            description: 'Chart artifact',
          },
        ],
        display: {
          open_canvas: true,
          primary_file: 'chart.html',
        },
      },
    }

    handler(payload)

    // Should convert artifacts with viewer hints into canvas files
    expect(deps.setCanvasFiles).toHaveBeenCalledTimes(1)
    const canvasFiles = deps.setCanvasFiles.mock.calls[0][0]
    expect(canvasFiles).toEqual([
      {
        filename: 'chart.html',
        content_base64: 'BASE64',
        mime_type: 'text/html',
        type: 'html',
        description: 'Chart artifact',
        isInline: true,
      },
    ])

    // Should select primary file and clear text/cutom UI when open_canvas
    expect(deps.setCurrentCanvasFileIndex).toHaveBeenCalledWith(0)
    expect(deps.setCanvasContent).toHaveBeenCalledWith('')
    expect(deps.setCustomUIContent).toHaveBeenCalledWith(null)

    // Should open the canvas panel when display.open_canvas is true
    expect(deps.setIsCanvasOpen).toHaveBeenCalledWith(true)
  })

  it.each(['webp', 'bmp', 'png'])('shows a tool-generated .%s file from files_update in the canvas', (extension) => {
    const deps = makeDeps()
    deps.setSessionFiles = vi.fn(update => update())
    deps.getFileType = vi.fn(() => 'image')
    const handler = createWebSocketHandler(deps)
    const filename = `mcp_image_0_1a2b3c4d.${extension}`

    handler({
      type: 'intermediate_update',
      update_type: 'files_update',
      data: { files: [{ filename, source: 'tool' }] },
    })

    expect(deps.setCanvasFiles).toHaveBeenCalledWith(
      [{ filename, source: 'tool', type: 'image' }],
      { origin: 'files_update' },
    )
  })

  it('creates iframe canvas file from display config with type=iframe', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    const payload = {
      type: 'intermediate_update',
      update_type: 'canvas_files',
      data: {
        files: [],
        display: {
          type: 'iframe',
          url: 'https://example.com/dashboard',
          title: 'Analytics Dashboard',
          sandbox: 'allow-scripts allow-same-origin',
          open_canvas: true
        }
      }
    }

    handler(payload)

    // Should create a virtual iframe canvas file
    expect(deps.setCanvasFiles).toHaveBeenCalledTimes(1)
    const canvasFiles = deps.setCanvasFiles.mock.calls[0][0]
    expect(canvasFiles).toEqual([
      {
        filename: 'Analytics Dashboard',
        type: 'iframe',
        url: 'https://example.com/dashboard',
        sandbox: 'allow-scripts allow-same-origin',
        isInline: true
      }
    ])

    // Should select the iframe file
    expect(deps.setCurrentCanvasFileIndex).toHaveBeenCalledWith(0)
    expect(deps.setCanvasContent).toHaveBeenCalledWith('')
    expect(deps.setCustomUIContent).toHaveBeenCalledWith(null)

    // Should open the canvas panel when display.open_canvas is true
    expect(deps.setIsCanvasOpen).toHaveBeenCalledWith(true)
  })
})

describe('createWebSocketHandler – agent message handling', () => {
  it('agent_control messages are silently ignored (#54)', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)
    const consoleSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})

    handler({ type: 'agent_control', action: 'stop' })

    // Should NOT log an unknown message warning
    expect(consoleSpy).not.toHaveBeenCalled()
    // Should NOT add any message
    expect(deps.addMessage).not.toHaveBeenCalled()
    consoleSpy.mockRestore()
  })

  it('agent_completion clears state but does not add a message (#62)', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({
      type: 'agent_update',
      update_type: 'agent_completion',
      steps: 3
    })

    // Should clear agent UI state
    expect(deps.setCurrentAgentStep).toHaveBeenCalledWith(0)
    expect(deps.setIsThinking).toHaveBeenCalledWith(false)
    expect(deps.setIsAgentRunning).toHaveBeenCalledWith(false)
    expect(deps.setIsSynthesizing).toHaveBeenCalledWith(false)
    expect(deps.setAgentPendingQuestion).toHaveBeenCalledWith(null)
    // Should NOT add a duplicate completion message
    expect(deps.addMessage).not.toHaveBeenCalled()
  })

  // Regression: the native agentic loop clears isThinking the moment the first
  // token streams, so the agent Stop button must hang off the separate
  // isAgentRunning flag instead. token_stream must NOT clear that flag mid-run;
  // only the terminal agent_completion (or agent_error / agent_max_steps) may.
  it('keeps isAgentRunning across token streaming and clears it only on completion', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    try {
      // First token of the (streamed) answer: clears isThinking but must leave
      // the agent-run flag untouched so the Stop button stays visible.
      handler({ type: 'token_stream', is_first: true, token: 'Hel' })
      expect(deps.setIsThinking).toHaveBeenCalledWith(false)
      expect(deps.setIsAgentRunning).not.toHaveBeenCalled()

      // The run actually ends -> flag clears.
      handler({ type: 'agent_update', update_type: 'agent_completion', steps: 2 })
      expect(deps.setIsAgentRunning).toHaveBeenCalledWith(false)
    } finally {
      // The first token schedules a module-level real setTimeout to flush the
      // buffer. This test runs outside the fake-timers harness, so clear that
      // state here to avoid leaking a timer into later (order-dependent) tests.
      cleanupStreamState()
    }
  })

  it('clears isAgentRunning on agent_error and agent_max_steps', () => {
    const errDeps = makeDeps()
    createWebSocketHandler(errDeps)({
      type: 'agent_update', update_type: 'agent_error', turn: 1, message: 'boom',
    })
    expect(errDeps.setIsAgentRunning).toHaveBeenCalledWith(false)
    // A question from a run that has ended can no longer be answered.
    expect(errDeps.setAgentPendingQuestion).toHaveBeenCalledWith(null)

    const maxDeps = makeDeps()
    createWebSocketHandler(maxDeps)({
      type: 'agent_update', update_type: 'agent_max_steps', message: 'hit cap',
    })
    expect(maxDeps.setIsAgentRunning).toHaveBeenCalledWith(false)
    expect(maxDeps.setAgentPendingQuestion).toHaveBeenCalledWith(null)
  })

  it('agent_start adds only the small "Agent" marker (issue #849)', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({
      type: 'agent_update',
      update_type: 'agent_start',
      strategy: 'agentic',
      max_steps: 30
    })

    expect(deps.addMessage).toHaveBeenCalledTimes(1)
    const msg = deps.addMessage.mock.calls[0][0]
    expect(msg.type).toBe('agent_status')
    expect(msg.role).toBe('system')
    expect(msg.agent_mode).toBe(true)
    expect(msg.content).toBe('')
    // The server's acknowledgement is what arms steering sends and the agent
    // Stop button -- a downgraded turn never sends agent_start (#849 review).
    expect(deps.setIsAgentRunning).toHaveBeenCalledWith(true)
  })

  it('agent_start still works when the run-flag setter is absent (older deps)', () => {
    const deps = makeDeps()
    delete deps.setIsAgentRunning
    const handler = createWebSocketHandler(deps)

    handler({ type: 'agent_update', update_type: 'agent_start' })

    expect(deps.addMessage).toHaveBeenCalledTimes(1)
  })
})

describe('createWebSocketHandler - token streaming', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    cleanupStreamState()
  })

  afterEach(() => {
    vi.runOnlyPendingTimers()
    vi.useRealTimers()
  })

  it('buffers tokens and flushes after FLUSH_INTERVAL_MS', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({ type: 'token_stream', token: 'Hello', is_first: true })
    handler({ type: 'token_stream', token: ' world' })

    // Not flushed yet
    expect(deps.streamToken).not.toHaveBeenCalled()

    // Advance past flush interval (30ms)
    vi.advanceTimersByTime(35)

    expect(deps.streamToken).toHaveBeenCalledTimes(1)
    expect(deps.streamToken).toHaveBeenCalledWith('Hello world')
  })

  it('calls streamEnd on is_last and flushes remaining buffer', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({ type: 'token_stream', token: 'Hi', is_first: true })
    handler({ type: 'token_stream', token: ' there' })
    handler({ type: 'token_stream', is_last: true })

    // is_last triggers immediate flush + streamEnd
    expect(deps.streamToken).toHaveBeenCalledWith('Hi there')
    expect(deps.streamEnd).toHaveBeenCalledTimes(1)
  })

  it('clears thinking state on first token', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({ type: 'token_stream', token: 'X', is_first: true })

    expect(deps.setIsThinking).toHaveBeenCalledWith(false)
  })

  it('calls streamEnd on response_complete', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({ type: 'token_stream', token: 'partial', is_first: true })
    handler({ type: 'response_complete' })

    expect(deps.streamToken).toHaveBeenCalledWith('partial')
    expect(deps.streamEnd).toHaveBeenCalledTimes(1)
  })

  it('cleanupStreamState clears pending timer', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({ type: 'token_stream', token: 'leaked', is_first: true })

    // Timer is pending but not fired
    cleanupStreamState()
    vi.advanceTimersByTime(35)

    // streamToken should NOT have been called because cleanup cleared the timer
    expect(deps.streamToken).not.toHaveBeenCalled()
  })

  it('calls streamEnd on error event', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({ type: 'token_stream', token: 'start', is_first: true })
    handler({ type: 'error', message: 'auth failed' })

    expect(deps.streamEnd).toHaveBeenCalledTimes(1)
    expect(deps.setIsThinking).toHaveBeenCalledWith(false)
  })

  it('clears synthesizing state on is_last', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({ type: 'token_stream', token: 'done', is_first: true })
    handler({ type: 'token_stream', is_last: true })

    expect(deps.setIsSynthesizing).toHaveBeenCalledWith(false)
  })
})

describe('createWebSocketHandler - stream replay on reopen (issue #957)', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    cleanupStreamState()
  })

  afterEach(() => {
    vi.runOnlyPendingTimers()
    vi.useRealTimers()
  })

  it('replays the open segment as a replacement, not an append', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({
      type: 'token_stream', token: 'The answer begins', is_first: true, replay: true,
      run_id: 'run-1', conversation_id: 'conv-1',
    })

    expect(deps.streamToken).toHaveBeenCalledWith('The answer begins', true)
    expect(deps.streamEnd).not.toHaveBeenCalled()
    expect(deps.setIsThinking).toHaveBeenCalledWith(false)
  })

  it('continues streaming live tokens onto the replayed bubble', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({
      type: 'token_stream', token: 'prefix', is_first: true, replay: true,
      run_id: 'run-1', conversation_id: 'conv-1',
    })
    handler({ type: 'token_stream', token: ' and', is_first: false })
    vi.advanceTimersByTime(35)

    // First dispatch is the replay (replace); the second is a normal
    // buffered append flushed after the interval.
    expect(deps.streamToken).toHaveBeenNthCalledWith(1, 'prefix', true)
    expect(deps.streamToken).toHaveBeenLastCalledWith(' and')
  })

  it('a replayed bubble still closes on is_last', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({
      type: 'token_stream', token: 'mid-run text', is_first: true, replay: true,
      run_id: 'run-1', conversation_id: 'conv-1',
    })
    handler({ type: 'token_stream', is_last: true })

    expect(deps.streamEnd).toHaveBeenCalledTimes(1)
  })

  it('drops a replay frame for a conversation that is not on screen', () => {
    const deps = makeDeps()
    deps.getVisibleConversationId = vi.fn(() => 'conv-other')
    const handler = createWebSocketHandler(deps)

    handler({
      type: 'token_stream', token: 'lost while away', is_first: true, replay: true,
      run_id: 'run-1', conversation_id: 'conv-1',
    })

    expect(deps.streamToken).not.toHaveBeenCalled()
  })
})

describe('createWebSocketHandler – a stopped tool call', () => {
  // The row is created on tool_start and nothing else arrives once the turn is
  // cancelled, so it would spin as "calling" until a reload replaced it with
  // the persisted interrupted row (#755).
  const mapped = (deps) => deps.mapMessages.mock.calls.at(-1)[0]([
    { tool_call_id: 'call-1', status: 'calling' },
  ])[0]

  it('closes the in-flight row on tool_interrupted', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({
      type: 'tool_interrupted',
      tool_call_id: 'call-1',
      tool_name: 'calc_add',
      status: 'interrupted',
      result: 'Stopped before the tool result was recorded.',
    })

    const row = mapped(deps)
    expect(row.status).toBe('interrupted')
    expect(row.result).toMatch(/Stopped before/)
    expect(row.content).toMatch(/Stopped/)
  })

  it('does not map an interrupted intermediate result onto success or failure', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({
      type: 'intermediate_update',
      update_type: 'tool_result',
      data: {
        tool_call_id: 'call-1',
        tool_name: 'calc_add',
        status: 'interrupted',
        success: false,
        result: 'Stopped before the tool result was recorded.',
      },
    })

    const row = mapped(deps)
    expect(row.status).toBe('interrupted')
    expect(row.content).not.toMatch(/Failed/)
  })

  it('ignores a tool_interrupted frame with no tool_call_id', () => {
    // Without the falsy-id guard every ordinary user and assistant message
    // (which carry no tool_call_id) would be rewritten to a stopped tool row.
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({ type: 'tool_interrupted', tool_name: 'calc_add' })

    const rows = deps.mapMessages.mock.calls.at(-1)[0]([
      { role: 'user', content: 'hello' },
      { tool_call_id: 'call-1', status: 'calling' },
    ])
    expect(rows[0]).toEqual({ role: 'user', content: 'hello' })
    expect(rows[1].status).toBe('calling')
  })

  it('still maps ordinary results to completed and failed', () => {
    const deps = makeDeps()
    const handler = createWebSocketHandler(deps)

    handler({
      type: 'intermediate_update',
      update_type: 'tool_result',
      data: { tool_call_id: 'call-1', tool_name: 'calc_add', success: true, result: '3' },
    })
    expect(mapped(deps).status).toBe('completed')

    handler({
      type: 'intermediate_update',
      update_type: 'tool_result',
      data: { tool_call_id: 'call-1', tool_name: 'calc_add', success: false, error: 'boom' },
    })
    expect(mapped(deps).status).toBe('failed')
  })
})
