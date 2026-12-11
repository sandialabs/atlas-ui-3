/**
 * Canvas renders LaTeX through the same markdown + math pipeline as chat
 * messages (issue #1300, D2): legacy canvas text and markdown canvas files
 * both get KaTeX output, MathML survives sanitization, the iframe allowances
 * of the canvas sanitizer still apply, and code stays code.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, waitFor } from '@testing-library/react'
import CanvasPanel from '../components/CanvasPanel'

const chatState = vi.hoisted(() => ({ current: {} }))

vi.mock('../contexts/ChatContext', () => ({
  useChat: () => chatState.current,
}))

const baseChat = {
  canvasContent: '',
  customUIContent: null,
  canvasFiles: [],
  currentCanvasFileIndex: 0,
  setCurrentCanvasFileIndex: vi.fn(),
  downloadFile: vi.fn(),
}

const CHEAT_SHEET = [
  '# Math cheat sheet',
  '',
  'Quadratic formula:',
  '',
  '$$',
  'x = \\frac{-b \\pm \\sqrt{b^2-4ac}}{2a}',
  '$$',
  '',
  "Euler's identity inline: $e^{i\\pi} + 1 = 0$.",
  '',
  '\\[',
  '\\begin{pmatrix}a & b\\\\[2pt] c & d\\end{pmatrix}',
  '\\]',
  '',
  'Water: \\(\\ce{2H2 + O2 -> 2H2O}\\). A coffee costs $5 and a cake $10.',
  '',
  '```python',
  'price = "$x$"',
  '```',
].join('\n')

const texOf = (root) =>
  [...root.querySelectorAll('annotation[encoding="application/x-tex"]')].map(a => a.textContent)

const toBase64 = (text) => btoa(unescape(encodeURIComponent(text)))

describe('CanvasPanel LaTeX rendering', () => {
  beforeEach(() => {
    chatState.current = { ...baseChat }
  })

  it('renders KaTeX in legacy canvas markdown content', () => {
    chatState.current = { ...baseChat, canvasContent: CHEAT_SHEET }
    const { container } = render(<CanvasPanel isOpen={true} onClose={vi.fn()} />)
    const md = container.querySelector('.canvas-markdown')
    expect(md).not.toBeNull()
    expect(texOf(md)).toEqual([
      'x = \\frac{-b \\pm \\sqrt{b^2-4ac}}{2a}',
      'e^{i\\pi} + 1 = 0',
      '\\begin{pmatrix}a & b\\\\[2pt] c & d\\end{pmatrix}',
      '\\ce{2H2 + O2 -> 2H2O}',
    ])
    expect(md.querySelectorAll('.katex-display')).toHaveLength(2)
    expect(md.querySelector('.katex-error')).toBeNull()
    // No raw delimiters survive, currency and code stay literal.
    const prose = md.cloneNode(true)
    prose.querySelectorAll('.katex, pre').forEach(el => el.remove())
    expect(prose.textContent).not.toContain('$$')
    expect(prose.textContent).toContain('A coffee costs $5 and a cake $10.')
    expect(md.querySelector('pre').textContent).toContain('price = "$x$"')
  })

  it('renders KaTeX in an inline markdown canvas file', async () => {
    chatState.current = {
      ...baseChat,
      canvasFiles: [{
        filename: 'cheatsheet.md',
        type: 'text',
        isInline: true,
        content_base64: toBase64('Inline $a^2+b^2=c^2$ and\n\n$$\n\\int_0^1 x\\,dx\n$$'),
      }],
    }
    const { container } = render(<CanvasPanel isOpen={true} onClose={vi.fn()} />)
    await waitFor(() => expect(container.querySelector('.canvas-markdown .katex')).not.toBeNull())
    const md = container.querySelector('.canvas-markdown')
    expect(texOf(md)).toEqual(['a^2+b^2=c^2', '\\int_0^1 x\\,dx'])
    expect(md.querySelector('.katex-display')).not.toBeNull()
  })

  it('keeps the MathML tree and the canvas iframe allowance after sanitization', () => {
    chatState.current = {
      ...baseChat,
      canvasContent: '$\\begin{pmatrix}1&2\\\\3&4\\end{pmatrix}$\n\n<iframe src="https://example.com/embed" sandbox="allow-scripts"></iframe>',
    }
    const { container } = render(<CanvasPanel isOpen={true} onClose={vi.fn()} />)
    const md = container.querySelector('.canvas-markdown')
    expect(md.querySelector('math mtable mtr mtd')).not.toBeNull()
    expect(md.querySelector('iframe')?.getAttribute('sandbox')).toBe('allow-scripts')
  })

  it('still strips script and event-handler injection from canvas markdown', () => {
    chatState.current = {
      ...baseChat,
      canvasContent: '$x$ <img src=x onerror="alert(1)"><script>alert(2)</script>',
    }
    const { container } = render(<CanvasPanel isOpen={true} onClose={vi.fn()} />)
    const md = container.querySelector('.canvas-markdown')
    expect(md.querySelector('script')).toBeNull()
    expect(md.querySelector('[onerror]')).toBeNull()
    expect(md.querySelector('.katex')).not.toBeNull()
  })
})
