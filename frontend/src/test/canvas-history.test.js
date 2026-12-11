// Conversation-wide canvas history (issue #1297): the pure reducer.

import { describe, expect, it } from 'vitest'
import {
  EMPTY_CANVAS_HISTORY,
  MAX_CANVAS_ENTRIES,
  canvasDocumentEntries,
  canvasEntryLabel,
  canvasHistoryReducer as reduce,
  selectedCanvasIndex,
} from '../utils/canvasHistory'

const run = (actions, start = EMPTY_CANVAS_HISTORY) => actions.reduce(reduce, start)
const shown = (history) => history.entries[selectedCanvasIndex(history)]
const kinds = (history) => history.entries.map(e => e.kind)

const doc = (toolCallId, text, invocationId = null) => ({ type: 'document', toolCallId, invocationId, toolName: 'atlas_canvas', text })
const settle = (toolCallId, invocationId = null, failed = false) => ({ type: 'settleDocument', toolCallId, invocationId, failed })
const image = { filename: 'plot.png', type: 'image', s3_key: 'k/plot.png', download_url: '/d/plot.png' }
const pdf = { filename: 'report.pdf', type: 'pdf', s3_key: 'k/report.pdf', download_url: '/d/report.pdf' }

describe('canvas history: mixed content in chronological order', () => {
  it('appends every kind of output and shows the newest', () => {
    const h = run([
      { type: 'files', files: [image] },
      doc('c1', '# Analysis'),
      settle('c1'),
      { type: 'files', files: [pdf], origin: 'canvas_files' },
      { type: 'customUI', customUI: { type: 'html_injection', content: '<b>ui</b>', toolName: 'viz', toolCallId: 't9' } },
      { type: 'text', text: 'progress', id: 'p1' },
      doc('c2', '# Final report'),
    ])
    expect(kinds(h)).toEqual(['files', 'text', 'files', 'custom_ui', 'text', 'text'])
    expect(shown(h).text).toBe('# Final report')
    expect(h.selectedId).toBeNull()
  })

  it('labels entries for the selector', () => {
    const h = run([
      { type: 'files', files: [image, pdf] },
      doc('c1', '\n## Quarterly results\nbody'),
      { type: 'customUI', customUI: { type: 'html_injection', content: 'x', toolName: 'viz' } },
    ])
    expect(h.entries.map(canvasEntryLabel)).toEqual(['plot.png (+1 more)', 'Quarterly results', 'Custom UI: viz'])
  })
})

describe('canvas history: repeated direct writes', () => {
  it('keeps every atlas_canvas write as its own entry', () => {
    const h = run([doc('a', 'one'), settle('a'), doc('b', 'two'), settle('b'), doc('c', 'three')])
    expect(h.entries.map(e => e.text)).toEqual(['one', 'two', 'three'])
  })

  it('streaming updates to one write do not add entries', () => {
    const h = run([doc('a', 'Hel'), doc('a', 'Hello'), doc('a', 'Hello world')])
    expect(h.entries).toHaveLength(1)
    expect(h.entries[0].text).toBe('Hello world')
  })

  it('a provider reusing call_0 in a later turn makes a new entry once the first is settled', () => {
    const h = run([doc('call_0', 'first'), settle('call_0'), doc('call_0', 'second')])
    expect(h.entries.map(e => e.text)).toEqual(['first', 'second'])
    expect(new Set(h.entries.map(e => e.id)).size).toBe(2)
  })

  it('tracked writes match on invocation id, not the reused call id', () => {
    const h = run([
      doc('call_0', 'first', 'run:0:call_0'),
      doc('call_0', 'second', 'run:1:call_0'),
      doc('call_0', 'second, edited', 'run:1:call_0'),
    ])
    expect(h.entries.map(e => e.text)).toEqual(['first', 'second, edited'])
  })

  it('a failed write leaves no entry, a settled one stays', () => {
    const h = run([doc('a', 'kept'), settle('a'), doc('b', 'never shown'), settle('b', null, true), settle('a', null, true)])
    expect(h.entries.map(e => e.text)).toEqual(['kept'])
  })
})

describe('canvas history: selection', () => {
  const three = run([doc('a', 'A'), settle('a'), doc('b', 'B'), settle('b'), doc('c', 'C'), settle('c')])

  it('steps back and forward and stops at the ends', () => {
    let h = run([{ type: 'step', delta: -1 }], three)
    expect(shown(h).text).toBe('B')
    h = run([{ type: 'step', delta: -5 }], h)
    expect(shown(h).text).toBe('A')
    h = run([{ type: 'step', delta: 1 }, { type: 'step', delta: 9 }], h)
    expect(shown(h).text).toBe('C')
    expect(h.selectedId).toBeNull()
  })

  it('new output auto-displays while following the newest entry', () => {
    const h = run([{ type: 'files', files: [image] }], three)
    expect(shown(h).kind).toBe('files')
  })

  it('new output does not move a user reading an older entry', () => {
    let h = run([{ type: 'select', id: three.entries[0].id }], three)
    h = run([{ type: 'files', files: [image] }, doc('d', 'D')], h)
    expect(shown(h).text).toBe('A')
    expect(selectedCanvasIndex(h)).toBe(0)
    expect(h.entries).toHaveLength(5)
    // Choosing the newest entry resumes following.
    h = run([{ type: 'select', id: h.entries[4].id }, doc('e', 'E')], h)
    expect(shown(h).text).toBe('E')
  })

  it('a streaming update to the pinned entry keeps it pinned', () => {
    let h = run([doc('a', 'A1'), doc('b', 'B')])
    h = run([{ type: 'select', id: h.entries[0].id }, doc('a', 'A2')], h)
    expect(shown(h).text).toBe('A2')
  })

  it('follow resets a pin', () => {
    let h = run([{ type: 'select', id: three.entries[0].id }, { type: 'follow' }], three)
    expect(shown(h).text).toBe('C')
  })

  it('moves within the files of the selected entry', () => {
    let h = run([{ type: 'files', files: [image, pdf] }, doc('a', 'A')])
    h = run([{ type: 'fileIndex', id: h.entries[0].id, fileIndex: 1 }], h)
    expect(h.entries[0].fileIndex).toBe(1)
    h = run([{ type: 'fileIndex', id: h.entries[0].id, fileIndex: 99 }], h)
    expect(h.entries[0].fileIndex).toBe(1)
  })
})

describe('canvas history: files and previews', () => {
  it('files_update then canvas_files for one output is one entry', () => {
    const h = run([
      { type: 'files', files: [image, pdf], origin: 'files_update' },
      { type: 'files', files: [pdf], origin: 'canvas_files' },
    ])
    expect(h.entries).toHaveLength(1)
    expect(h.entries[0].files).toEqual([pdf])
  })

  it('an inline preview followed by the stored copy of the same output is one entry', () => {
    const stored = { filename: 'mcp_image_0.png', type: 'image', s3_key: 'u/gen/1_mcp_image_0.png' }
    const h = run([
      doc('a', 'Earlier doc'),
      { type: 'files', files: [{ filename: 'mcp_image_0.png', type: 'image', isInline: true, content_base64: 'AAA' }], origin: 'progress_artifacts', producerId: 'call_1' },
      { type: 'files', files: [{ ...stored, source: 'tool' }], origin: 'files_update' },
      { type: 'files', files: [stored], origin: 'canvas_files' },
    ])
    expect(kinds(h)).toEqual(['text', 'files'])
    expect(h.entries[1].files).toEqual([stored])
    // A stored copy never folds back into an older, different preview.
    const h2 = run([{ type: 'files', files: [{ filename: 'other.png', isInline: true, content_base64: 'B' }], origin: 'progress_artifacts' }, { type: 'files', files: [stored], origin: 'canvas_files' }])
    expect(h2.entries).toHaveLength(2)
  })

  it('parallel calls previewing the same filename never overwrite each other', () => {
    const preview = (producerId, b64) => ({ type: 'files', files: [{ filename: 'mcp_image_0.png', type: 'image', isInline: true, content_base64: b64 }], origin: 'progress_artifacts', producerId })
    const storedA = { filename: 'mcp_image_0.png', type: 'image', s3_key: 'u/gen/A_mcp_image_0.png' }
    const storedB = { filename: 'mcp_image_0.png', type: 'image', s3_key: 'u/gen/B_mcp_image_0.png' }
    let h = run([preview('call_A', 'AAA'), preview('call_B', 'BBB'), doc('d', 'Doc')])
    const pinB = h.entries[1].id
    h = run([
      { type: 'select', id: pinB },
      { type: 'files', files: [storedA], origin: 'files_update' },
      { type: 'files', files: [storedA], origin: 'canvas_files' },
      { type: 'files', files: [storedB], origin: 'files_update' },
      { type: 'files', files: [storedB], origin: 'canvas_files' },
    ], h)
    // Both previews are intact; each stored copy is one entry of its own.
    expect(h.entries.map(e => e.text || e.files[0].content_base64 || e.files[0].s3_key))
      .toEqual(['AAA', 'BBB', 'Doc', storedA.s3_key, storedB.s3_key])
    expect(h.selectedId).toBe(pinB)
    expect(shown(h).files[0].content_base64).toBe('BBB')

    // The same race with nothing in between: A's stored copy arrives right
    // after B's preview and must not land on it.
    const direct = run([
      preview('call_A', 'AAA'), preview('call_B', 'BBB'),
      { type: 'files', files: [storedA], origin: 'files_update' },
      { type: 'files', files: [storedA], origin: 'canvas_files' },
      { type: 'files', files: [storedB], origin: 'files_update' },
      { type: 'files', files: [storedB], origin: 'canvas_files' },
    ])
    expect(direct.entries.map(e => e.files[0].content_base64 || e.files[0].s3_key))
      .toEqual(['AAA', 'BBB', storedA.s3_key, storedB.s3_key])
  })

  it('a stored copy folds into its preview even when other output came between', () => {
    const stored = { filename: 'chart.png', type: 'image', s3_key: 'u/gen/1_chart.png' }
    const h = run([
      { type: 'files', files: [{ filename: 'chart.png', isInline: true, content_base64: 'P' }], origin: 'progress_artifacts', producerId: 'c1' },
      doc('d1', 'A document written meanwhile'),
      { type: 'files', files: [stored], origin: 'files_update' },
      { type: 'files', files: [stored], origin: 'canvas_files' },
    ])
    expect(kinds(h)).toEqual(['files', 'text'])
    expect(h.entries[0].files).toEqual([stored])
  })

  it('the display hint picks the file inside the newest files entry', () => {
    const h = run([{ type: 'files', files: [image, pdf] }, { type: 'fileIndex', id: null, fileIndex: 1 }])
    expect(h.entries[0].fileIndex).toBe(1)
  })

  it('a progress preview refreshing the same files updates one entry', () => {
    const frame = b64 => ({ type: 'files', files: [{ filename: 'step.png', type: 'image', isInline: true, content_base64: b64 }], origin: 'progress_artifacts', producerId: 'call_p' })
    const h = run([frame('AAA'), frame('BBB')])
    expect(h.entries).toHaveLength(1)
    expect(h.entries[0].files[0].content_base64).toBe('BBB')
  })

  it('inline files of the same name from different calls stay separate entries', () => {
    const frame = (producerId, b64) => ({ type: 'files', files: [{ filename: 'mcp_image_0.png', type: 'image', isInline: true, content_base64: b64 }], origin: 'progress_artifacts', producerId })
    let h = run([frame('call_a', 'AAA'), frame('call_b', 'BBB')])
    expect(h.entries.map(e => e.files[0].content_base64)).toEqual(['AAA', 'BBB'])
    // A document between two previews: the next image is a new, shown entry,
    // never a rewrite of the older one.
    h = run([doc('d', 'Doc'), frame('call_a', 'CCC')], h)
    expect(kinds(h)).toEqual(['files', 'files', 'text', 'files'])
    expect(h.entries[0].files[0].content_base64).toBe('AAA')
    expect(shown(h).files[0].content_base64).toBe('CCC')
  })

  it('repeated progress text from one tool updates one entry', () => {
    const h = run([
      { type: 'text', text: '10%', id: 'tool-1' },
      { type: 'text', text: '50%', id: 'tool-1' },
      { type: 'text', text: 'anon 1' },
      { type: 'text', text: 'anon 2' },
    ])
    expect(h.entries.map(e => e.text)).toEqual(['50%', 'anon 2'])
  })

  it('custom UI from one call updates in place', () => {
    const ui = content => ({ type: 'customUI', customUI: { type: 'html_injection', content, toolCallId: 'u1' } })
    const h = run([ui('<p>1</p>'), ui('<p>2</p>')])
    expect(h.entries).toHaveLength(1)
    expect(h.entries[0].customUI.content).toBe('<p>2</p>')
  })

  it('never evicts a live canvas document, and a merge marks it as stored', () => {
    let h = run([doc('call_0', 'live write', 'run:0:call_0'), settle('call_0', 'run:0:call_0')])
    h = reduce(h, { type: 'mergeDocuments', docs: canvasDocumentEntries([{ type: 'canvas_artifact', artifact_id: 'run:0:call_0', invocation_id: 'run:0:call_0', canvas_content: 'older stored' }]) })
    expect(h.entries[0]).toMatchObject({ text: 'live write', restored: true })
    // A live write that no merge has seen yet is kept too.
    h = reduce(h, doc('call_1', 'second live write', 'run:1:call_1'))
    for (let i = 0; i < MAX_CANVAS_ENTRIES + 5; i += 1) {
      h = reduce(h, { type: 'text', text: `t${i}`, id: `p${i}` })
    }
    expect(h.entries).toHaveLength(MAX_CANVAS_ENTRIES + 2)
    expect(h.entries.slice(0, 2).map(e => e.text)).toEqual(['live write', 'second live write'])
  })

  it('documents beyond the cap never push out new file output', () => {
    let h = EMPTY_CANVAS_HISTORY
    for (let i = 0; i < MAX_CANVAS_ENTRIES + 3; i += 1) {
      h = reduce(h, doc(`c${i}`, `doc ${i}`, `run:${i}:c`))
    }
    h = reduce(h, { type: 'files', files: [image] })
    expect(h.entries).toHaveLength(MAX_CANVAS_ENTRIES + 4)
    expect(shown(h).kind).toBe('files')
  })

  it('drops the oldest live-only entries past the cap, never stored documents', () => {
    let h = run([{ type: 'mergeDocuments', docs: canvasDocumentEntries([{ type: 'canvas_artifact', artifact_id: 's1', canvas_content: 'stored' }]) }])
    for (let i = 0; i < MAX_CANVAS_ENTRIES + 5; i += 1) {
      h = reduce(h, { type: 'text', text: `t${i}`, id: `p${i}` })
    }
    expect(h.entries).toHaveLength(MAX_CANVAS_ENTRIES + 1)
    expect(h.entries[0].text).toBe('stored')
    expect(h.entries[1].text).toBe('t5')
  })
})

describe('canvas history: rehydration and reconnect', () => {
  // Server rows carry the identity in metadata; local rows at the top level.
  const serverRows = [
    { role: 'user', content: 'go' },
    { role: 'system', content: 'Canvas artifact', message_type: 'canvas_artifact', metadata: { message_type: 'canvas_artifact', artifact_id: 'run:0:call_0', invocation_id: 'run:0:call_0', tool_call_id: 'call_0', canvas_content: 'first doc', status: 'completed' } },
    { role: 'system', content: 'Canvas artifact', message_type: 'canvas_artifact', metadata: { message_type: 'canvas_artifact', artifact_id: 'run:1:call_0', invocation_id: 'run:1:call_0', tool_call_id: 'call_0', canvas_content: 'second doc', status: 'completed' } },
    { role: 'system', content: 'Canvas artifact', message_type: 'canvas_artifact', metadata: { message_type: 'canvas_artifact', artifact_id: 'x', canvas_content: 'failed', status: 'failed' } },
    { role: 'assistant', content: 'done' },
  ]

  it('restores every stored document, not only the newest', () => {
    const docs = canvasDocumentEntries(serverRows)
    expect(docs.map(d => d.text)).toEqual(['first doc', 'second doc'])
    const h = run([{ type: 'switch', fromId: null, toId: 'conv', docs, cache: new Map() }])
    expect(h.entries).toHaveLength(2)
    expect(shown(h).text).toBe('second doc')
  })

  it('reloading the same stored documents does not duplicate them', () => {
    const docs = canvasDocumentEntries(serverRows)
    const h = run([
      { type: 'mergeDocuments', docs },
      { type: 'mergeDocuments', docs },
      // A restore path re-showing the newest document as panel text.
      { type: 'text', text: 'second doc' },
    ])
    expect(h.entries.map(e => e.text)).toEqual(['first doc', 'second doc'])
  })

  it('a reconnect does not duplicate documents the live stream already delivered', () => {
    let h = run([
      doc('call_0', 'first doc', 'run:0:call_0'), settle('call_0', 'run:0:call_0'),
      { type: 'files', files: [image] },
      doc('call_0', 'second doc', 'run:1:call_0'), settle('call_0', 'run:1:call_0'),
    ])
    h = reduce(h, { type: 'mergeDocuments', docs: canvasDocumentEntries(serverRows) })
    expect(kinds(h)).toEqual(['text', 'files', 'text'])
  })

  it('an in-flight snapshot older than the streamed text does not overwrite it', () => {
    let h = run([doc('call_0', 'newer streamed text', 'run:0:call_0')])
    h = reduce(h, { type: 'mergeDocuments', docs: canvasDocumentEntries(serverRows.slice(0, 2)) })
    expect(h.entries.map(e => e.text)).toEqual(['newer streamed text'])
  })

  it('an in-flight snapshot files missed documents before newer live output', () => {
    let h = run([doc('b', 'live B', 'run:1:b')])
    const stored = canvasDocumentEntries([{ type: 'canvas_artifact', artifact_id: 'run:0:a', invocation_id: 'run:0:a', canvas_content: 'missed A' }])
    h = reduce(h, { type: 'mergeDocuments', docs: stored, older: true })
    expect(h.entries.map(e => e.text)).toEqual(['missed A', 'live B'])
    expect(shown(h).text).toBe('live B')
    // Following still works: the next live write shows.
    h = reduce(h, doc('c', 'live C', 'run:1:c'))
    expect(shown(h).text).toBe('live C')
  })

  it('a document saved while disconnected is appended and shown', () => {
    let h = run([doc('call_0', 'first doc', 'run:0:call_0'), settle('call_0', 'run:0:call_0')])
    h = reduce(h, { type: 'mergeDocuments', docs: canvasDocumentEntries(serverRows) })
    expect(h.entries.map(e => e.text)).toEqual(['first doc', 'second doc'])
    expect(shown(h).text).toBe('second doc')
  })

  it('distinct stored documents with identical text are all kept, newest shown', () => {
    const rows = ['A', 'B', 'A'].map((text, i) => ({ type: 'canvas_artifact', artifact_id: `run:${i}:c`, canvas_content: text }))
    const h = run([
      { type: 'switch', fromId: null, toId: 'conv', docs: canvasDocumentEntries(rows), cache: new Map() },
      // The #1157 restore path re-shows the newest text.
      { type: 'text', text: 'A' },
    ])
    expect(h.entries.map(e => e.text)).toEqual(['A', 'B', 'A'])
    expect(selectedCanvasIndex(h)).toBe(2)
  })

  it('panel text shown before the documents merge takes the stored identity', () => {
    const h = run([
      { type: 'text', text: 'Stored doc' },
      { type: 'mergeDocuments', docs: canvasDocumentEntries([{ type: 'canvas_artifact', artifact_id: 'r:0:c', canvas_content: 'Stored doc' }]) },
      { type: 'mergeDocuments', docs: canvasDocumentEntries([{ type: 'canvas_artifact', artifact_id: 'r:0:c', canvas_content: 'Stored doc' }]) },
    ])
    expect(h.entries).toHaveLength(1)
    expect(h.entries[0].invocationId).toBe(null)
    expect(h.entries[0].restored).toBe(true)
  })

  it('stored rows with a reused bare id stay separate entries', () => {
    const rows = [
      { type: 'canvas_artifact', tool_call_id: 'call_0', canvas_content: 'turn 1' },
      { type: 'canvas_artifact', tool_call_id: 'call_0', canvas_content: 'turn 2' },
    ]
    const docs = canvasDocumentEntries(rows)
    expect(docs.map(d => d.id)).toEqual(['doc:call_0', 'doc:call_0#2'])
  })
})

describe('canvas history: undo restore', () => {
  it('restores a saved history exactly and ignores a missing one', () => {
    const saved = run([{ type: 'files', files: [image] }, doc('a', 'A'), settle('a'), doc('b', 'B')])
    const pinned = reduce(saved, { type: 'select', id: saved.entries[1].id })
    let h = run([{ type: 'switch', fromId: null, toId: null, docs: [], cache: new Map() }], pinned)
    expect(h.entries).toEqual([])
    h = reduce(h, { type: 'restore', history: pinned })
    expect(kinds(h)).toEqual(['files', 'text', 'text'])
    expect(shown(h).text).toBe('A')
    expect(reduce(h, { type: 'restore', history: null })).toBe(h)
  })
})

describe('canvas history: conversation switching', () => {
  it('keeps histories apart and brings a conversation\'s own entries back', () => {
    const cache = new Map()
    let h = run([
      { type: 'switch', fromId: null, toId: 'A', docs: [], cache },
      { type: 'files', files: [image] },
      doc('a1', 'A doc', 'A:0:a1'), settle('a1', 'A:0:a1'),
    ])
    h = reduce(h, { type: 'select', id: h.entries[0].id })
    // Leave A for B: nothing of A is visible in B.
    h = reduce(h, { type: 'switch', fromId: 'A', toId: 'B', docs: canvasDocumentEntries([{ type: 'canvas_artifact', artifact_id: 'B:0:b1', canvas_content: 'B doc' }]), cache })
    expect(h.entries.map(e => e.text)).toEqual(['B doc'])
    // Back to A: the live-only file entry returns, the stored doc is not
    // duplicated, and the view shows the newest entry again.
    const aDocs = canvasDocumentEntries([{ type: 'canvas_artifact', artifact_id: 'A:0:a1', canvas_content: 'A doc' }])
    h = reduce(h, { type: 'switch', fromId: 'B', toId: 'A', docs: aDocs, cache })
    expect(kinds(h)).toEqual(['files', 'text'])
    expect(shown(h).text).toBe('A doc')
    // New chat: empty.
    h = reduce(h, { type: 'switch', fromId: 'A', toId: null, docs: [], cache })
    expect(h.entries).toEqual([])
  })

  it('a conversation opened for the first time in this tab has only its stored documents', () => {
    const h = run([
      { type: 'files', files: [image] },
      { type: 'switch', fromId: null, toId: 'C', docs: [], cache: new Map() },
    ])
    expect(h.entries).toEqual([])
  })

  it('reloading the conversation already on screen keeps its live entries', () => {
    const h = run([
      { type: 'files', files: [image] },
      { type: 'switch', fromId: 'A', toId: 'A', docs: [], cache: new Map() },
    ])
    expect(kinds(h)).toEqual(['files'])
  })
})
