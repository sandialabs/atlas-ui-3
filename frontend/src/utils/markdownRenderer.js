// Markdown pipeline for assistant messages: hljs language registration,
// a custom `marked` renderer for code + links, and the DOMPurify config that
// permits KaTeX's HTML/MathML output.
//
// Extracted from Message.jsx. Behavior is unchanged from the inline version.
// Importing this module has the side-effect of configuring the shared `marked`
// singleton — import it once from the component that renders messages.

import { marked } from 'marked'
import DOMPurify from 'dompurify'
import hljs from 'highlight.js'
import 'highlight.js/styles/github-dark.css'

import javascript from 'highlight.js/lib/languages/javascript'
import typescript from 'highlight.js/lib/languages/typescript'
import python from 'highlight.js/lib/languages/python'
import rust from 'highlight.js/lib/languages/rust'
import go from 'highlight.js/lib/languages/go'
import java from 'highlight.js/lib/languages/java'
import cpp from 'highlight.js/lib/languages/cpp'
import css from 'highlight.js/lib/languages/css'
import html from 'highlight.js/lib/languages/xml'
import json from 'highlight.js/lib/languages/json'
import yaml from 'highlight.js/lib/languages/yaml'
import sql from 'highlight.js/lib/languages/sql'
import bash from 'highlight.js/lib/languages/bash'

hljs.registerLanguage('javascript', javascript)
hljs.registerLanguage('js', javascript)
hljs.registerLanguage('typescript', typescript)
hljs.registerLanguage('ts', typescript)
hljs.registerLanguage('python', python)
hljs.registerLanguage('py', python)
hljs.registerLanguage('rust', rust)
hljs.registerLanguage('rs', rust)
hljs.registerLanguage('go', go)
hljs.registerLanguage('golang', go)
hljs.registerLanguage('java', java)
hljs.registerLanguage('cpp', cpp)
hljs.registerLanguage('c++', cpp)
hljs.registerLanguage('css', css)
hljs.registerLanguage('html', html)
hljs.registerLanguage('xml', html)
hljs.registerLanguage('json', json)
hljs.registerLanguage('yaml', yaml)
hljs.registerLanguage('yml', yaml)
hljs.registerLanguage('sql', sql)
hljs.registerLanguage('bash', bash)
hljs.registerLanguage('shell', bash)
hljs.registerLanguage('sh', bash)

// DOMPurify configuration that permits KaTeX-generated HTML.
// KaTeX renders with `output: 'htmlAndMathml'`: visual <span>/<svg> markup
// (allowed by default) plus a MathML tree that screen readers announce and
// that copy-paste uses (#1300). The MathML tags and attributes KaTeX can emit
// are listed explicitly so the tree survives sanitization intact; DOMPurify
// drops `semantics`/`annotation` by default, and some layout attributes
// (`columnalign`, `columnspacing`, ...) are not in its default list.
// `target` is explicitly allowlisted because DOMPurify 3.x drops it by
// default, which would strip the target="_blank" the link renderer adds and
// cause chat-response links to navigate the tab away from ATLAS (#859). An
// `afterSanitizeAttributes` hook below constrains the widened allowlist to
// anchors-only and normalizes target to _blank + rel="noopener noreferrer".
export const KATEX_MATHML_TAGS = [
  'math', 'semantics', 'annotation', 'mrow', 'mi', 'mo', 'mn', 'ms', 'mtext',
  'mspace', 'msup', 'msub', 'msubsup', 'mfrac', 'msqrt', 'mroot', 'mover',
  'munder', 'munderover', 'mtable', 'mtr', 'mtd', 'mlabeledtr', 'mstyle',
  'mpadded', 'mphantom', 'menclose', 'merror', 'mglyph', 'mmultiscripts',
  'mprescripts', 'none',
]

export const KATEX_MATHML_ATTRS = [
  'encoding', 'mathvariant', 'mathcolor', 'mathbackground', 'mathsize',
  'stretchy', 'fence', 'separator', 'lspace', 'rspace', 'minsize', 'maxsize',
  'symmetric', 'largeop', 'movablelimits', 'accent', 'accentunder',
  'displaystyle', 'scriptlevel', 'linethickness', 'columnalign',
  'columnspacing', 'columnlines', 'rowalign', 'rowspacing', 'rowlines',
  'frame', 'framespacing', 'equalrows', 'equalcolumns', 'side', 'notation',
  'width', 'height', 'depth', 'voffset', 'display', 'xmlns',
]

export const DOMPURIFY_CONFIG = {
  ADD_TAGS: [...KATEX_MATHML_TAGS, 'details', 'summary'],
  ADD_ATTR: ['target', ...KATEX_MATHML_ATTRS, 'data-ref', 'data-citation-target', 'data-section-ref', 'role', 'tabindex', 'aria-label'],
}

const renderer = new marked.Renderer()

// Origin of the running app, used to recognize same-origin URLs the model may
// emit as fully-qualified links (e.g. http://host:port/settings). Read lazily
// inside isExternalHref so tests/jsdom and SSR without a window degrade
// gracefully (treated as no known origin -> relative-path rules still apply).
function appOrigin() {
  if (typeof window !== 'undefined' && window.location && window.location.origin) {
    return window.location.origin
  }
  return null
}

// Decide whether a link should open in a new tab. In-app navigation -- fragments,
// server-relative and relative paths, query strings, and absolute URLs that
// resolve to the app's own origin -- stays in the current tab so the user is
// not bounced into a second copy of ATLAS. Protocol-relative (`//host`) and
// any other cross-origin URL open new.
function isExternalHref(href) {
  if (!href || typeof href !== 'string') return false
  if (href === '' || href.startsWith('#') || href.startsWith('?')) return false
  if (href.startsWith('//')) return true
  if (href.startsWith('/') || href.startsWith('./') || href.startsWith('../')) return false
  const origin = appOrigin()
  if (origin) {
    try {
      if (new URL(href, origin).origin === origin) return false
    } catch {
      return false
    }
  }
  return true
}

renderer.link = function(href, title, text) {
  if (typeof href === 'object' && href !== null) {
    title = href.title
    text = href.text || href.tokens?.map(t => t.raw).join('') || ''
    href = href.href
  }
  const escTitle = title ? title.replace(/&/g, '&amp;').replace(/"/g, '&quot;') : ''
  const titleAttr = escTitle ? ` title="${escTitle}"` : ''
  if (!isExternalHref(href)) {
    return `<a href="${href}"${titleAttr}>${text}</a>`
  }
  return `<a href="${href}" target="_blank" rel="noopener noreferrer"${titleAttr}>${text}</a>`
}

// Restrict language identifiers to a safe charset before interpolating into
// HTML. The output is later sanitized by DOMPurify, but keeping the markup
// well-formed avoids surprises and defends the class-attribute / label spot
// where a fence info string like ``` lang"></span><... could otherwise land.
const sanitizeLanguageTag = (lang) => {
  if (!lang || typeof lang !== 'string') return ''
  return lang.toLowerCase().replace(/[^a-z0-9_+#-]/g, '').slice(0, 32)
}

renderer.code = function(code, language) {
  let codeString = ''
  let actualLanguage = language

  if (typeof code === 'string') {
    codeString = code
  } else if (code && typeof code === 'object') {
    if (code.text && typeof code.text === 'string') {
      codeString = code.text
      if (code.lang && !actualLanguage) {
        actualLanguage = code.lang
      }
    } else if (code.raw && typeof code.raw === 'string') {
      const rawMatch = code.raw.match(/```(\w*)\n([\s\S]*?)\n```/)
      if (rawMatch) {
        codeString = rawMatch[2] || ''
        if (rawMatch[1] && !actualLanguage) {
          actualLanguage = rawMatch[1]
        }
      } else {
        codeString = code.raw
      }
    } else {
      try {
        codeString = JSON.stringify(code, null, 2)
        actualLanguage = 'json'
      } catch {
        codeString = String(code)
      }
    }
  } else {
    codeString = String(code || '')
  }

  let highlightedCode = ''
  if (actualLanguage && hljs.getLanguage(actualLanguage)) {
    try {
      const result = hljs.highlight(codeString, { language: actualLanguage })
      highlightedCode = result.value
    } catch (e) {
      console.warn('Highlight.js error for language', actualLanguage, e)
      highlightedCode = codeString.replace(/&/g, '&amp;')
                          .replace(/</g, '&lt;')
                          .replace(/>/g, '&gt;')
                          .replace(/"/g, '&quot;')
                          .replace(/'/g, '&#39;')
    }
  } else {
    try {
      const result = hljs.highlightAuto(codeString)
      highlightedCode = result.value
      if (result.language && !actualLanguage) {
        actualLanguage = result.language
      }
    } catch (e) {
      console.warn('Highlight.js auto-detection error', e)
      highlightedCode = codeString.replace(/&/g, '&amp;')
                          .replace(/</g, '&lt;')
                          .replace(/>/g, '&gt;')
                          .replace(/"/g, '&quot;')
                          .replace(/'/g, '&#39;')
    }
  }

  const safeLang = sanitizeLanguageTag(actualLanguage) || 'text'

  return `<div class="code-block-container relative bg-gray-900 rounded-lg my-4 border border-gray-700">
    <div class="code-block-header sticky top-0 z-10 rounded-t-lg flex items-center justify-between px-4 py-2 bg-gray-800 border-b border-gray-700">
      <span class="text-xs text-gray-400 font-medium uppercase tracking-wider">${safeLang}</span>
      <button
        class="copy-button bg-gray-700 hover:bg-gray-600 border border-gray-600 text-gray-200 px-3 py-1 rounded text-xs transition-all duration-200 cursor-pointer focus:outline-none focus:ring-2 focus:ring-blue-500"
        data-action="copy-code"
        title="Copy code to clipboard"
        type="button"
      >Copy</button>
    </div>
    <pre class="p-4 overflow-x-auto bg-gray-900 m-0 rounded-b-lg"><code class="hljs language-${safeLang} text-sm leading-relaxed">${highlightedCode}</code></pre>
  </div>`
}

// Renderer overrides shared with the math-aware Marked instance
// (mathMarkdownRenderer.js), so chat, Canvas and every other markdown surface
// render links and code identically.
export const MARKDOWN_RENDERER_OVERRIDES = { link: renderer.link, code: renderer.code }
export const MARKDOWN_BASE_OPTIONS = { breaks: true, gfm: true }

marked.setOptions({
  renderer: renderer,
  highlight: function(code, lang) {
    if (lang && hljs.getLanguage(lang)) {
      try {
        return hljs.highlight(code, { language: lang }).value
      } catch (err) {
        console.warn('Highlight.js error:', err)
      }
    }
    try {
      return hljs.highlightAuto(code).value
    } catch (err) {
      console.warn('Highlight.js auto-detection error:', err)
      return code
    }
  },
  breaks: true,
  gfm: true
})

// Enforce the link-target policy on every anchor that survives sanitization,
// whether it came from the renderer (markdown) or from raw HTML the model
// emitted directly. ADD_ATTR is element-agnostic, so without this hook a
// `target` could survive on a non-anchor element, or on an anchor with a value
// other than _blank (e.g. _top/_parent, which a frame or clickjacking context
// could exploit), or on a raw `<a target="_blank">` missing a `rel` (a
// tabnabbing vector). Registered once at module load; applies to every
// DOMPurify.sanitize in the app. External anchors get target=_blank +
// rel="noopener noreferrer" (even when the model omitted target, so raw-HTML
// external links cannot bypass the new-tab behavior); in-app anchors and any
// non-anchor element lose target entirely.
DOMPurify.addHook('afterSanitizeAttributes', (node) => {
  if (!node || node.nodeType !== 1) return
  if (node.tagName === 'A') {
    const href = node.getAttribute('href') || ''
    if (isExternalHref(href)) {
      node.setAttribute('target', '_blank')
      node.setAttribute('rel', 'noopener noreferrer')
    } else {
      node.removeAttribute('target')
    }
  } else if (node.hasAttribute('target')) {
    node.removeAttribute('target')
  }
})

export { marked }
