/**
 * LaTeX/KaTeX rendering in the shared markdown + math pipeline (issue #1300).
 *
 * Covers the defects found in the audit: D1 `\\[2pt]` row spacing, D3
 * currency and shell variables, D4 escaped dollars, D5 stray `$`/`$$`
 * cascades, D6 code blocks/spans and placeholder collisions, D7 mhchem, D8
 * MathML output surviving DOMPurify, and D9 render memoization / streaming.
 */
import { describe, it, expect, beforeEach } from 'vitest'
import {
  renderMarkdownWithMath,
  renderSanitizedMarkdownWithMath,
  renderKatex,
  clearKatexCache,
  katexCacheSize,
  buildMathSanitizeConfig,
  sanitizeMathHtml,
  normalizeKatexMathml,
} from '../utils/mathMarkdownRenderer'
import { DOMPURIFY_CONFIG } from '../utils/markdownRenderer'
import { processCitationBadges } from '../utils/ragCitations'
import {
  scanInlineMath,
  scanBlockMath,
  maskInlineMath,
  trimUnterminatedDisplayMath,
} from '../utils/mathTokenizer'

const render = (md, opts) => {
  const host = document.createElement('div')
  host.innerHTML = renderSanitizedMarkdownWithMath(md, opts)
  return host
}

// The TeX source of every rendered expression, read from the MathML
// <annotation>, in document order.
const texOf = (host) =>
  [...host.querySelectorAll('annotation[encoding="application/x-tex"]')].map(a => a.textContent)

const visibleText = (host) => {
  const clone = host.cloneNode(true)
  clone.querySelectorAll('.katex').forEach(k => k.remove())
  return clone.textContent
}

describe('delimiters', () => {
  it.each([
    ['$x^2$', 'x^2', false],
    ['\\(x^2\\)', 'x^2', false],
    ['$$x^2$$', 'x^2', true],
    ['\\[x^2\\]', 'x^2', true],
  ])('renders %s', (md, tex, display) => {
    const host = render(`before ${md} after`)
    expect(texOf(host)).toEqual([tex])
    expect(Boolean(host.querySelector('.katex-display'))).toBe(display)
    expect(visibleText(host)).toContain('before')
    expect(visibleText(host)).toContain('after')
  })

  it('renders multi-line display blocks as a block, not a paragraph', () => {
    const host = render('Intro:\n\n$$\n\\begin{aligned}\na &= b \\\\\n- c &= d\n\\end{aligned}\n$$\n\nOutro')
    expect(host.querySelectorAll('.katex-display')).toHaveLength(1)
    // The "- c" line must not become a markdown list item.
    expect(host.querySelector('li')).toBeNull()
    expect(texOf(host)[0]).toContain('- c &= d')
  })

  it('renders display math indented inside list items', () => {
    const md = '1. **Divide by \\(a\\)**\n\n   \\[\n   x^{2}+\\frac{b}{a}x=0 .\n   \\]\n\n2. Next step'
    const host = render(md)
    expect(host.querySelectorAll('li')).toHaveLength(2)
    expect(host.querySelector('li .katex-display')).not.toBeNull()
    expect(texOf(host)).toHaveLength(2)
  })

  it('renders ```latex / ```tex / ```math fences as display math', () => {
    for (const lang of ['latex', 'tex', 'math']) {
      const host = render(`\`\`\`${lang}\nax^{2}+bx+c=0\n\`\`\``)
      expect(host.querySelector('.katex-display')).not.toBeNull()
      expect(host.querySelector('pre')).toBeNull()
    }
  })

  it('keeps | inside math from splitting table cells', () => {
    const md = '| Name | Formula |\n|---|---|\n| Abs | $|x| \\le 1$ |\n| Set | $\\{x \\mid x>0\\}$ |\n| Ket | \\(\\langle \\psi | \\phi \\rangle\\) |\n| Code | `a|b` and $5 | $10 |'
    const host = render(md)
    const rows = [...host.querySelectorAll('tbody tr')]
    expect(rows.map(r => r.children.length)).toEqual([2, 2, 2, 2])
    expect(texOf(host)).toEqual(['|x| \\le 1', '\\{x \\mid x>0\\}', '\\langle \\psi | \\phi \\rangle'])
    expect(host.textContent).not.toContain('\uE000')
  })

  it('renders math inside table cells, headings and emphasis', () => {
    const md = '# Title $E$\n\n| a | b |\n|---|---|\n| $x_1$ | **\\(y\\)** |'
    const host = render(md)
    expect(texOf(host)).toEqual(['E', 'x_1', 'y'])
    expect(host.querySelector('h1 .katex')).not.toBeNull()
    expect(host.querySelector('td strong .katex')).not.toBeNull()
  })
})

describe('D1: \\\\[2pt] row spacing is not a display-math opener', () => {
  it('keeps a bmatrix with \\\\[2pt] inside inline math (gpt-oss reproduction)', () => {
    const md = '**4. Eigenvalue decomposition of \\(\\displaystyle A=\\begin{bmatrix}2&1\\\\[2pt]1&2\\end{bmatrix}\\)**\n\n' +
      'Because \\(A\\) is real symmetric, \\(A = PDP^{\\!T}\\).\n\n\\[\nD = \\operatorname{diag}(1,3)\n\\]'
    const host = render(md)
    expect(texOf(host)).toEqual([
      '\\displaystyle A=\\begin{bmatrix}2&1\\\\[2pt]1&2\\end{bmatrix}',
      'A',
      'A = PDP^{\\!T}',
      'D = \\operatorname{diag}(1,3)',
    ])
    expect(host.querySelector('.katex-error')).toBeNull()
    expect(host.textContent).not.toMatch(/LATEX_|INLINECODE_|CODEBLOCK_/)
  })

  it('keeps \\\\[2pt] inside $$ display math', () => {
    const host = render('$$\n\\begin{pmatrix}1\\\\[2pt]2\\end{pmatrix}\n$$\n\nthen \\[y\\]')
    expect(texOf(host)).toEqual(['\\begin{pmatrix}1\\\\[2pt]2\\end{pmatrix}', 'y'])
    expect(host.querySelector('.katex-error')).toBeNull()
  })

  it('does not treat \\\\( or \\\\[ in prose as delimiters', () => {
    const host = render('A line break \\\\[2pt] and \\\\(not math) here.')
    expect(texOf(host)).toEqual([])
    expect(host.textContent).toContain('[2pt]')
  })

  it('scanner pairs backslashes so \\\\[ never opens and \\] closes correctly', () => {
    expect(scanInlineMath('\\\\[2pt]')).toBeNull()
    expect(scanInlineMath('\\[a\\\\[2pt]b\\]').tex).toBe('a\\\\[2pt]b')
    expect(scanInlineMath('\\(a \\\\\\)').tex).toBe('a \\\\')
  })
})

describe('D3: currency and shell variables stay prose', () => {
  it.each([
    'The coffee costs $5 and the cake costs $10 today.',
    'Between $1 and $2 million.',
    'Run echo $PATH and $USER in prose.',
    'It is $5-$10 per seat.',
    'A textbook costs $45 and a calculator $15.',
  ])('%s', (md) => {
    const host = render(md)
    expect(texOf(host)).toEqual([])
    expect(host.textContent.trim()).toBe(md)
  })

  it('keeps a price inside link text and still renders real math after it', () => {
    const host = render('[price $5](https://example.com) and $y$ cost $3')
    expect(texOf(host)).toEqual(['y'])
    expect(host.querySelector('a').textContent).toBe('price $5')
    expect(visibleText(host)).toContain('cost $3')
  })

  it('renders math inside link labels', () => {
    const host = render('[Evaluate $x^2$ and **this**](https://example.com/a?b=1&c=2) then <https://example.com>')
    const links = host.querySelectorAll('a')
    expect(links).toHaveLength(2)
    expect(texOf(links[0])).toEqual(['x^2'])
    expect(links[0].querySelector('strong').textContent).toBe('this')
    expect(links[0].getAttribute('target')).toBe('_blank')
    expect(links[1].textContent).toBe('https://example.com')
  })

  it('renders math next to currency without swallowing the price', () => {
    const host = render('It costs $5, while $x^2$ is math.')
    expect(texOf(host)).toEqual(['x^2'])
    expect(visibleText(host)).toContain('It costs $5, while')
  })

  it('does not pair a price with a later inline-math closer', () => {
    const host = render('It costs $5 and $y$ is a variable.')
    expect(texOf(host)).toEqual(['y'])
  })

  it('keeps dollar amounts in a list as text', () => {
    const host = render('- Lunch: $12.50\n- Dinner: $30.00\n\nAfter: $s^2$')
    expect(texOf(host)).toEqual(['s^2'])
    expect(host.querySelectorAll('li')[0].textContent).toBe('Lunch: $12.50')
  })

  it('still renders math that starts with a digit or is followed by punctuation', () => {
    const host = render('Use $2^n$, the $n$-th term, and $x$.')
    expect(texOf(host)).toEqual(['2^n', 'n', 'x'])
  })
})

describe('D4: escaped dollars', () => {
  it('unescapes \\$ in prose without creating math', () => {
    const host = render('Price is \\$20 and \\$30.')
    expect(texOf(host)).toEqual([])
    expect(host.textContent.trim()).toBe('Price is $20 and $30.')
  })

  it('keeps \\$ inside math as a literal dollar', () => {
    const host = render('Total: $\\text{cost \\$5}$ today')
    expect(texOf(host)).toEqual(['\\text{cost \\$5}'])
    expect(host.querySelector('.katex-error')).toBeNull()
  })
})

describe('D5: stray delimiters do not cascade', () => {
  it('leaves a stray $$ in prose literal and renders the later block', () => {
    const md = 'Use the $$ delimiter for display math, like this:\n\n$$\nE = mc^2\n$$\n\nAnd inline $a+b$ works.'
    const host = render(md)
    expect(texOf(host)).toEqual(['E = mc^2', 'a+b'])
    expect(host.querySelector('p').textContent).toBe('Use the $$ delimiter for display math, like this:')
  })

  it('does not pair a stray $ with math in a later paragraph', () => {
    const host = render('A lone $ sign here.\n\nThen $x$ and $y$.')
    expect(texOf(host)).toEqual(['x', 'y'])
  })

  it('does not let an unclosed $$ block swallow later paragraphs', () => {
    const host = render('$$\nx = 1\n\nNext paragraph with $y$.')
    expect(texOf(host)).toEqual(['y'])
    expect(host.textContent).toContain('x = 1')
  })

  it('renders inline $$...$$ inside a sentence', () => {
    const host = render('The answer is $$x = 1$$ inside text.')
    expect(texOf(host)).toEqual(['x = 1'])
    expect(host.textContent).not.toContain('$$')
  })

  it('does not pair a $$ mentioned in prose with the next inline $$ opener', () => {
    const host = render('**19. Inline $$ in sentence:** The answer is $$x = 1$$ inside text.')
    expect(texOf(host)).toEqual(['x = 1'])
    expect(host.querySelector('strong').textContent).toBe('19. Inline $$ in sentence:')
  })

  it('allows inline math across a single line break', () => {
    const host = render('$a +\nb$\n\nAfter: $s^2$')
    expect(texOf(host)).toEqual(['a +\nb', 's^2'])
  })

  it('never leaks placeholder tokens', () => {
    const md = '$$ stray\n\n`code $x$` and $$y$$ and \\(z\\) and $ lone'
    const host = render(md)
    expect(host.textContent).not.toMatch(/LATEX_\d|INLINECODE_\d|CODEBLOCK_\d/)
  })
})

describe('D6: code blocks, code spans and placeholder-like text', () => {
  it('does not render math inside backtick fences', () => {
    const host = render('```python\nprice = "$x$"\n```')
    expect(texOf(host)).toEqual([])
    expect(host.querySelector('pre').textContent).toContain('"$x$"')
  })

  it('does not render math inside ~~~ fences', () => {
    const host = render('~~~\n$x$ and \\(y\\)\n~~~\n\nAfter $s$')
    expect(texOf(host)).toEqual(['s'])
    expect(host.querySelector('pre').textContent).toContain('$x$ and \\(y\\)')
  })

  it('does not render math inside 4-space indented code', () => {
    const host = render('**Code:**\n\n    x = "$a$"\n    $$b$$\n\nAfter: $s^2$')
    expect(texOf(host)).toEqual(['s^2'])
    expect(host.querySelector('pre').textContent).toContain('x = "$a$"')
  })

  it('does not render math inside single or double-backtick code spans', () => {
    const host = render('use `$x$` and ``a `$y$` b`` then $z$')
    expect(texOf(host)).toEqual(['z'])
    const codes = [...host.querySelectorAll('code')].map(c => c.textContent)
    expect(codes).toEqual(['$x$', 'a `$y$` b'])
  })

  it('leaves literal placeholder-like strings untouched', () => {
    const md = 'literal LATEX_0_LATEXEND and CODEBLOCK_0_CODEEND and INLINECODE_0_INLINECODEEND then $x$'
    const host = render(md)
    expect(visibleText(host)).toContain('LATEX_0_LATEXEND and CODEBLOCK_0_CODEEND and INLINECODE_0_INLINECODEEND')
    expect(texOf(host)).toEqual(['x'])
  })

  it('keeps * and _ inside math from pairing with emphasis outside it', () => {
    const host = render('*note $a*b$ here*')
    expect(texOf(host)).toEqual(['a*b'])
    expect(host.querySelector('em').textContent).toContain('here')
  })

  it('keeps * and _ inside \\(...\\) and \\[...\\] from pairing with emphasis', () => {
    const host = render('*note \\(a*b\\) here* and _x \\[c_d\\] y_')
    expect(texOf(host)).toEqual(['a*b', 'c_d'])
    const ems = host.querySelectorAll('em')
    expect(ems).toHaveLength(2)
    expect(ems[0].textContent).toContain('here')
    expect(ems[1].textContent).toContain('y')
  })

  it('masks math interiors for the emphasis tokenizer without changing length', () => {
    const src = '*x $a*b$ y* $5 and $10'
    const masked = maskInlineMath(src)
    expect(masked).toHaveLength(src.length)
    expect(masked).toBe('*x $aaa$ y* $5 and $10')
  })
})

describe('D7: mhchem', () => {
  it('renders \\ce{} chemical equations without errors', () => {
    const host = render('Water: $\\ce{2H2 + O2 -> 2H2O}$')
    expect(host.querySelector('.katex')).not.toBeNull()
    expect(host.querySelector('.katex-error')).toBeNull()
    expect(host.querySelector('.katex-html').textContent).not.toContain('\\ce')
  })
})

describe('D8: MathML output survives sanitization', () => {
  const corpus = [
    '\\begin{pmatrix}a&b\\\\c&d\\end{pmatrix}',
    '\\sum_{i=1}^{n} i^2 = \\frac{n(n+1)(2n+1)}{6}',
    '\\int_0^\\infty e^{-x^2}\\,dx = \\frac{\\sqrt{\\pi}}{2}',
    '\\sqrt[3]{x} + \\overbrace{a+b}^{k} + \\underline{y} + \\hat{x} + \\vec{v}',
    '\\boxed{x=1} \\cancel{y} \\phantom{z} \\color{red}{w} \\mathbb{R}',
    'f(x)=\\begin{cases}1 & x>0\\\\0 & \\text{otherwise}\\end{cases}',
    '\\begin{aligned}a&=b\\\\&=c\\end{aligned} \\quad \\lim_{x\\to 0} \\overset{!}{=} \\underset{k}{\\max}',
    '\\ce{H2O ->[\\Delta] H2 + 1/2O2}',
    '{}_{a}^{b}X \\xrightarrow{abc} \\left(\\frac{a}{b}\\right) \\mathrm{d}x',
  ]

  const mathSignature = (html) => {
    const host = document.createElement('div')
    host.innerHTML = html
    return [...host.querySelectorAll('math, math *')].map(el =>
      `${el.tagName.toLowerCase()}[${[...el.attributes].map(a => `${a.name}=${a.value}`).sort().join(',')}]`
    )
  }

  it.each(corpus)('keeps every MathML element and attribute for %s', (tex) => {
    const raw = renderKatex(tex, true)
    const sanitized = sanitizeMathHtml(raw)
    const before = mathSignature(raw)
    expect(before.length).toBeGreaterThan(3)
    expect(mathSignature(sanitized)).toEqual(before)
  })

  it('re-wraps MathML tokens that KaTeX nests elements inside', () => {
    const sanitized = sanitizeMathHtml(renderKatex('\\overset{!}{=} \\underset{k}{\\max}', false))
    const host = document.createElement('div')
    host.innerHTML = sanitized
    expect(host.querySelector('math mover')).not.toBeNull()
    expect(host.querySelector('math munder')).not.toBeNull()
    expect(normalizeKatexMathml('<span>no math</span>')).toBe('<span>no math</span>')
  })

  it('does not turn brackets in math into citation badges', () => {
    const html = processCitationBadges(renderMarkdownWithMath('Root $\\sqrt[3]{x}$ and $x_{[1]}$ per source [2].'))
    const host = document.createElement('div')
    host.innerHTML = sanitizeMathHtml(html)
    expect(texOf(host)).toEqual(['\\sqrt[3]{x}', 'x_{[1]}'])
    const chips = [...host.querySelectorAll('[data-citation-target]')].map(b => b.textContent)
    expect(chips).toEqual(['2'])
  })

  it('emits MathML with the TeX annotation for copy-paste and screen readers', () => {
    const host = render('$x^2$')
    expect(host.querySelector('.katex-mathml math')).not.toBeNull()
    expect(host.querySelector('.katex-html').getAttribute('aria-hidden')).toBe('true')
    expect(texOf(host)).toEqual(['x^2'])
  })

  it('lists the MathML tags and attributes KaTeX emits', () => {
    for (const tag of ['mtable', 'mtr', 'mtd', 'mover', 'munder', 'munderover', 'msubsup', 'mstyle', 'mpadded', 'menclose', 'mphantom', 'mroot', 'semantics', 'annotation']) {
      expect(DOMPURIFY_CONFIG.ADD_TAGS).toContain(tag)
    }
    for (const attr of ['displaystyle', 'scriptlevel', 'columnalign', 'rowspacing', 'columnspacing', 'notation', 'accent', 'width', 'height', 'depth', 'voffset']) {
      expect(DOMPURIFY_CONFIG.ADD_ATTR).toContain(attr)
    }
  })

  it('still strips scripts and event handlers from math-bearing content', () => {
    const host = render('$x$ <img src=x onerror="alert(1)"> <script>alert(2)</script> <math><mi onclick="alert(3)">y</mi></math>')
    expect(host.querySelector('script')).toBeNull()
    expect(host.querySelector('[onerror]')).toBeNull()
    expect(host.querySelector('[onclick]')).toBeNull()
  })

  it('keeps KaTeX trust off so \\href cannot inject links', () => {
    const host = render('$\\href{javascript:alert(1)}{click}$')
    expect(host.querySelector('a')).toBeNull()
  })

  it('merges extra sanitize allowances without dropping MathML ones', () => {
    const config = buildMathSanitizeConfig({ ADD_TAGS: ['iframe'], ADD_ATTR: ['sandbox'] })
    expect(config.ADD_TAGS).toEqual(expect.arrayContaining(['iframe', 'mtable', 'annotation']))
    expect(config.ADD_ATTR).toEqual(expect.arrayContaining(['sandbox', 'columnalign', 'target']))
  })
})

describe('D9: memoization and streaming', () => {
  beforeEach(() => clearKatexCache())

  it('renders each distinct expression once and reuses the cached HTML', () => {
    const first = renderKatex('\\frac{a}{b}', false)
    const size = katexCacheSize()
    const second = renderKatex('\\frac{a}{b}', false)
    expect(second).toBe(first)
    expect(katexCacheSize()).toBe(size)
    renderKatex('\\frac{a}{b}', true)
    expect(katexCacheSize()).toBe(size + 1)
  })

  it('bounds the cache', () => {
    for (let i = 0; i < 700; i++) renderKatex(`x_{${i}}`, false)
    expect(katexCacheSize()).toBeLessThanOrEqual(500)
  })

  it('re-rendering a growing message does not re-typeset finished equations', () => {
    const base = 'Start $a^2$ and $$b^2$$\n\n'
    renderMarkdownWithMath(base)
    const size = katexCacheSize()
    renderMarkdownWithMath(base + 'more words')
    renderMarkdownWithMath(base + 'more words and more')
    expect(katexCacheSize()).toBe(size)
  })

  it('holds back an unterminated trailing display block while streaming', () => {
    const partial = 'Here is the result:\n\n$$\n\\frac{a}{'
    const host = render(partial, { streaming: true })
    expect(host.textContent).toContain('Here is the result:')
    expect(host.textContent).not.toContain('\\frac')
    expect(host.textContent).not.toContain('$$')
  })

  it('shows the block once its closing delimiter arrives', () => {
    const host = render('Here:\n\n\\[\nx=1\n\\]', { streaming: true })
    expect(texOf(host)).toEqual(['x=1'])
  })

  it('does not hide prose, code fences, or inline $$ while streaming', () => {
    expect(trimUnterminatedDisplayMath('Price $5 so far')).toBe('Price $5 so far')
    expect(trimUnterminatedDisplayMath('```\n$$\ncode')).toBe('```\n$$\ncode')
    expect(trimUnterminatedDisplayMath('$$x$$ is the answer')).toBe('$$x$$ is the answer')
    expect(trimUnterminatedDisplayMath('$$\nstray\n\nNext paragraph')).toBe('$$\nstray\n\nNext paragraph')
    expect(trimUnterminatedDisplayMath('A\n\n$$\nx')).toBe('A\n\n')
  })

  it('does not mistake the closing $$ of a finished block for a pending opener', () => {
    const done = 'Here:\n\n$$\nx=1\n$$\nWe can conclude'
    expect(trimUnterminatedDisplayMath(done)).toBe(done)
    const host = render(done, { streaming: true })
    expect(texOf(host)).toEqual(['x=1'])
    expect(host.textContent).toContain('We can conclude')
    // A finished block followed by a new pending one trims only the new one.
    expect(trimUnterminatedDisplayMath('$$\na\n$$\n\nText\n\n\\[\nb')).toBe('$$\na\n$$\n\nText\n\n')
  })

  it('treats a CRLF closer line as finished', () => {
    const crlf = 'Intro\r\n\r\n$$\r\nx=1\r\n$$\r\nMore text follows'
    expect(trimUnterminatedDisplayMath(crlf)).toContain('More text follows')
    const host = render(crlf, { streaming: true })
    expect(texOf(host)).toEqual(['x=1'])
    expect(host.textContent).toContain('More text follows')
    // A CRLF opener with no closer yet is still held back.
    expect(trimUnterminatedDisplayMath('A\r\n\r\n$$\r\nx')).toBe('A\n\n')
  })

  it('does not hold back a block whose closer is followed by prose', () => {
    // Mid-stream: no blank line has arrived after the closer yet.
    const src = 'Intro\n\n$$\nx=1\n$$ and the rest of a long reply'
    expect(trimUnterminatedDisplayMath(src)).toBe(src)
    const bracket = 'Intro\n\n\\[\ny=2\n\\] then prose'
    expect(trimUnterminatedDisplayMath(bracket)).toBe(bracket)
    const host = render(src, { streaming: true })
    expect(host.textContent).toContain('the rest of a long reply')
  })

  it('does not trim when the message is complete', () => {
    const host = render('Here:\n\n$$\n\\frac{a}{', { streaming: false })
    expect(host.textContent).toContain('$$')
  })
})

describe('block scanner', () => {
  it('requires the block to end its line after the closer', () => {
    expect(scanBlockMath('$$x$$\nrest').tex).toBe('x')
    expect(scanBlockMath('$$x$$ inside text')).toBeNull()
  })

  it('does not treat four-space indented delimiters as blocks', () => {
    expect(scanBlockMath('    $$x$$')).toBeNull()
    expect(scanBlockMath('   $$x$$').tex).toBe('x')
  })

  it('rejects empty math', () => {
    expect(scanBlockMath('$$\n$$')).toBeNull()
    expect(scanInlineMath('$$ $$')).toBeNull()
  })
})

describe('invalid LaTeX', () => {
  it('renders a KaTeX error span and keeps later math working', () => {
    const host = render('Bad: $\\frac{1}{$ and $\\notacommand{x}$.\n\nAfter: $s^2$ renders.')
    expect(host.querySelectorAll('.katex-error').length).toBeGreaterThan(0)
    expect(texOf(host)).toContain('s^2')
  })
})
