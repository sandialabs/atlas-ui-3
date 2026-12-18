/**
 * Chat messages render math through the shared markdown + math pipeline
 * (issue #1300): the gpt-oss `\\[2pt]` reproduction renders cleanly, currency
 * stays prose, and a display block still streaming is held back instead of
 * flashing raw TeX.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, cleanup } from '@testing-library/react'
import Message from '../components/Message'
import { useChat } from '../contexts/ChatContext'

vi.mock('../contexts/ChatContext')

const texOf = (root) =>
  [...root.querySelectorAll('annotation[encoding="application/x-tex"]')].map(a => a.textContent)

describe('assistant message LaTeX rendering (#1300)', () => {
  beforeEach(() => {
    useChat.mockReturnValue({ appName: 'Atlas', downloadFile: vi.fn(), settings: {}, audio: {} })
  })

  afterEach(cleanup)

  it('renders the gpt-oss bmatrix reply without errors or leaked tokens', () => {
    const content = '**Eigenvalue decomposition of \\(\\displaystyle A=\\begin{bmatrix}2&1\\\\[2pt]1&2\\end{bmatrix}\\)**\n\n' +
      'Because \\(A\\) is real symmetric:\n\n\\[\nA = PDP^{T}\n\\]\n\nA textbook costs $45 and a calculator $15.'
    const { container } = render(<Message message={{ role: 'assistant', content }} />)
    const md = container.querySelector('.selectable-markdown')
    expect(texOf(md)).toHaveLength(3)
    expect(md.querySelector('.katex-error')).toBeNull()
    expect(md.querySelector('.katex-mathml math')).not.toBeNull()
    expect(md.textContent).not.toMatch(/LATEX_\d|INLINECODE_\d|CODEBLOCK_\d/)
    expect(md.textContent).toContain('A textbook costs $45 and a calculator $15.')
  })

  it('holds back an unterminated display block while streaming, then renders it', () => {
    const partial = 'Working:\n\n$$\n\\frac{a}{'
    const { container, rerender } = render(
      <Message message={{ role: 'assistant', content: partial, _streaming: true }} />
    )
    let md = container.querySelector('.selectable-markdown')
    expect(md.textContent).toContain('Working:')
    expect(md.textContent).not.toContain('\\frac')

    rerender(<Message message={{ role: 'assistant', content: `${partial}b}\n$$`, _streaming: false }} />)
    md = container.querySelector('.selectable-markdown')
    expect(texOf(md)).toEqual(['\\frac{a}{b}'])
  })
})
