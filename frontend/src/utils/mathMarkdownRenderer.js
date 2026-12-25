// Shared markdown + math rendering for chat messages and the Canvas panel
// (issue #1300). One Marked instance carries the app's link/code renderer and
// the math tokenizer extension from mathTokenizer.js; KaTeX renders each
// expression once and the result is cached, so a streaming reply that is
// re-parsed every token flush does not re-typeset equations it already drew.
//
// Everything is bundled: KaTeX, its fonts (via katex.min.css) and the mhchem
// extension ship with the app, so no request leaves ATLAS (air-gap safe).

import { Marked } from 'marked'
import DOMPurify from 'dompurify'
import katex from 'katex'
import 'katex/contrib/mhchem'
import 'katex/dist/katex.min.css'
import {
  DOMPURIFY_CONFIG,
  MARKDOWN_BASE_OPTIONS,
  MARKDOWN_RENDERER_OVERRIDES,
} from './markdownRenderer'
import { createMathExtension, trimUnterminatedDisplayMath } from './mathTokenizer'

// `trust: false` keeps \href, \url, \includegraphics and \htmlClass inert;
// `maxSize` caps user-specified dimensions so a \rule cannot blow up layout.
const KATEX_OPTIONS = {
  throwOnError: false,
  output: 'htmlAndMathml',
  strict: 'ignore',
  trust: false,
  maxSize: 50,
  maxExpand: 1000,
}

const KATEX_CACHE_LIMIT = 500
const katexCache = new Map()

function escapeHtml(text) {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

// MathML token elements (mi, mo, mn, ms, mtext) are HTML "text integration
// points": when the markup is parsed as HTML, an element nested inside one is
// created in the HTML namespace, not MathML. KaTeX nests elements this way for
// a few constructs (`\overset{!}{=}` emits <mo><mover>...</mover></mo>), and
// DOMPurify then rightly drops the misplaced subtree, leaving screen readers a
// hole. Re-wrap such tokens as <mrow>, which renders identically.
const MATHML_TOKEN_TAGS = new Set(['mi', 'mo', 'mn', 'ms', 'mtext'])
const MATHML_SEGMENT = /<math[\s\S]*?<\/math>/

export function normalizeKatexMathml(html) {
  if (typeof DOMParser === 'undefined' || typeof XMLSerializer === 'undefined') return html
  const match = MATHML_SEGMENT.exec(html)
  if (!match || !/<m(?:i|o|n|s|text)>\s*<m/.test(match[0])) return html
  try {
    const doc = new DOMParser().parseFromString(match[0], 'application/xml')
    if (doc.getElementsByTagName('parsererror').length) return html
    let changed = false
    for (const el of [...doc.getElementsByTagName('*')].reverse()) {
      if (!MATHML_TOKEN_TAGS.has(el.localName) || !el.firstElementChild) continue
      const row = doc.createElementNS(el.namespaceURI, 'mrow')
      while (el.firstChild) row.appendChild(el.firstChild)
      el.replaceWith(row)
      changed = true
    }
    if (!changed) return html
    const xml = new XMLSerializer().serializeToString(doc.documentElement)
    return html.slice(0, match.index) + xml + html.slice(match.index + match[0].length)
  } catch {
    return html
  }
}

// Render one expression, memoized in a small LRU keyed by mode + source.
export function renderKatex(tex, displayMode) {
  const source = String(tex).trim()
  const key = `${displayMode ? 'D' : 'I'}:${source}`
  const cached = katexCache.get(key)
  if (cached !== undefined) {
    // Refresh recency: Map iteration order is insertion order.
    katexCache.delete(key)
    katexCache.set(key, cached)
    return cached
  }
  let html
  try {
    html = normalizeKatexMathml(katex.renderToString(source, { ...KATEX_OPTIONS, displayMode }))
  } catch {
    // throwOnError:false already turns parse errors into .katex-error spans;
    // anything else falls back to the escaped source.
    html = `<span class="katex-error">${escapeHtml(source)}</span>`
  }
  katexCache.set(key, html)
  if (katexCache.size > KATEX_CACHE_LIMIT) {
    katexCache.delete(katexCache.keys().next().value)
  }
  return html
}

export function clearKatexCache() {
  katexCache.clear()
}

export function katexCacheSize() {
  return katexCache.size
}

const LATEX_FENCE_LANGS = new Set(['latex', 'tex', 'math', 'katex'])

const mathMarked = new Marked(MARKDOWN_BASE_OPTIONS)
mathMarked.use({ renderer: MARKDOWN_RENDERER_OVERRIDES })
mathMarked.use({
  renderer: {
    // The shared link renderer inserts the label's raw text; render the
    // label's inline tokens instead so math (and emphasis) in link text works.
    link(token) {
      if (!token || typeof token !== 'object' || !Array.isArray(token.tokens)) return false
      return MARKDOWN_RENDERER_OVERRIDES.link.call(this, { ...token, text: this.parser.parseInline(token.tokens) })
    },
    // ```latex / ```tex / ```math fences render as display math; any other
    // fence falls through to the shared code-block renderer.
    code(token) {
      const lang = (token?.lang || '').trim().split(/\s+/)[0].toLowerCase()
      if (!LATEX_FENCE_LANGS.has(lang)) return false
      return `${renderKatex(token.text || '', true)}\n`
    },
  },
})
mathMarked.use(createMathExtension(renderKatex))

// Markdown with math to HTML. The result is NOT sanitized: callers that post-
// process the HTML (chat citations) sanitize afterwards with
// sanitizeMathHtml; everyone else can use renderSanitizedMarkdownWithMath.
// `streaming: true` holds back a trailing display block until it is closed.
export function renderMarkdownWithMath(content, { streaming = false } = {}) {
  const text = typeof content === 'string' ? content : String(content ?? '')
  const source = streaming ? trimUnterminatedDisplayMath(text) : text
  return mathMarked.parse(source)
}

// Merge extra DOMPurify allowances (e.g. Canvas iframes) into the KaTeX-aware
// base config without dropping any MathML tag or attribute.
export function buildMathSanitizeConfig(extra = {}) {
  return {
    ...DOMPURIFY_CONFIG,
    ...extra,
    ADD_TAGS: [...new Set([...(DOMPURIFY_CONFIG.ADD_TAGS || []), ...(extra.ADD_TAGS || [])])],
    ADD_ATTR: [...new Set([...(DOMPURIFY_CONFIG.ADD_ATTR || []), ...(extra.ADD_ATTR || [])])],
  }
}

export function sanitizeMathHtml(html, config = DOMPURIFY_CONFIG) {
  return DOMPurify.sanitize(html, config)
}

export function renderSanitizedMarkdownWithMath(content, { streaming = false, sanitizeConfig = DOMPURIFY_CONFIG } = {}) {
  return sanitizeMathHtml(renderMarkdownWithMath(content, { streaming }), sanitizeConfig)
}
