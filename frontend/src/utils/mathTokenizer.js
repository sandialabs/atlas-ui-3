// Math delimiter scanning for the markdown pipeline (issue #1300).
//
// Math is recognized *inside* marked's lexer, as block and inline extensions,
// instead of by regex passes over the raw text. marked already understands
// CommonMark code (fenced with ``` or ~~~, indented, and code spans of any
// backtick length), so math inside code is never touched, and no string
// placeholders exist that prose could collide with.
//
// Delimiters: $$...$$ and \[...\] (display), $...$ and \(...\) (inline).
// Scanning rules, modeled on Pandoc's tex_math_dollars:
//   - A backslash always pairs with the next character, so `\\[2pt]` (a row
//     break with spacing), `\\(` and `\$` are never delimiters.
//   - Math never spans a blank line, so a stray `$` or `$$` cannot pair with a
//     delimiter in a later paragraph.
//   - Inline `$` opens only when followed by a non-space, non-`$` character
//     and not preceded by `$`. The first unescaped `$` after it must be a valid
//     closer (preceded by a non-space, not followed by a digit), otherwise
//     there is no math at all. This keeps "costs $5 and $10", "$PATH and
//     $USER" and "$5, while $x^2$" as prose while `$x^2$` still renders.

import { Tokenizer } from 'marked'

const BLANK_LINE = /\n[ \t]*\n/
const BLANK_LINE_AT = /\n[ \t]*\n/y

// True when a blank line (a markdown block boundary) starts at src[i].
function blankLineAt(src, i) {
  BLANK_LINE_AT.lastIndex = i
  return BLANK_LINE_AT.test(src)
}

function isWhitespace(ch) {
  return ch === ' ' || ch === '\t' || ch === '\n' || ch === '\r'
}

function isDigit(ch) {
  return ch >= '0' && ch <= '9'
}

// Find the index of `closer` in `src` starting at `from`, treating every
// backslash as the start of a two-character escape pair. A closer that itself
// begins with a backslash (`\)` / `\]`) is matched as such a pair. Returns -1
// when no closer exists before a blank line or the end of input.
function findCloser(src, from, closer) {
  const closerIsEscape = closer[0] === '\\'
  let i = from
  while (i < src.length) {
    const ch = src[i]
    if (ch === '\n' && blankLineAt(src, i)) return -1
    if (ch === '\\') {
      if (closerIsEscape && src.startsWith(closer, i)) return i
      i += 2
      continue
    }
    if (!closerIsEscape && src.startsWith(closer, i)) return i
    i += 1
  }
  return -1
}

// Single-dollar inline math. `prevChar` is the character before src[0].
function scanSingleDollar(src, prevChar) {
  if (prevChar === '$') return null
  const next = src[1]
  if (next === undefined || next === '$' || isWhitespace(next)) return null
  let i = 1
  while (i < src.length) {
    const ch = src[i]
    if (ch === '\\') {
      i += 2
      continue
    }
    if (ch === '\n' && blankLineAt(src, i)) return null
    if (ch === '$') {
      // First unescaped `$` decides: valid closer or no math at all.
      if (isWhitespace(src[i - 1]) || isDigit(src[i + 1] ?? '')) return null
      const tex = src.slice(1, i)
      return { raw: src.slice(0, i + 1), tex, display: false }
    }
    i += 1
  }
  return null
}

function scanDelimited(src, open, close, display) {
  if (!src.startsWith(open)) return null
  const end = findCloser(src, open.length, close)
  if (end < 0) return null
  const tex = src.slice(open.length, end)
  if (!tex.trim()) return null
  return { raw: src.slice(0, end + close.length), tex, display }
}

// Try to read one inline math span at the start of `src`.
export function scanInlineMath(src, prevChar = '') {
  if (prevChar === '\\') return null
  if (src.startsWith('$$')) {
    // A `$$` with no closer is literal text; never fall back to single `$`.
    if (prevChar === '$') return null
    const hit = scanDelimited(src, '$$', '$$', true)
    // A "closer" glued to a following word ("... is $$x = 1$$") is really the
    // next opener, so the text before it was prose that mentioned `$$`.
    if (hit && /[A-Za-z0-9]/.test(src[hit.raw.length] ?? '')) return null
    return hit
  }
  if (src[0] === '$') return scanSingleDollar(src, prevChar)
  if (src.startsWith('\\(')) return scanDelimited(src, '\\(', '\\)', false)
  if (src.startsWith('\\[')) return scanDelimited(src, '\\[', '\\]', true)
  return null
}

// Display math that starts a block: `$$` or `\[` at the beginning of a line
// (up to three spaces of indent, so four-space indented code stays code), with
// only whitespace after the closing delimiter on its line.
const BLOCK_OPEN = /^ {0,3}(\$\$|\\\[)/

export function scanBlockMath(src) {
  const open = BLOCK_OPEN.exec(src)
  if (!open) return null
  const indent = open[0].length - open[1].length
  const opener = open[1]
  const closer = opener === '$$' ? '$$' : '\\]'
  const body = src.slice(indent)
  const end = findCloser(body, opener.length, closer)
  if (end < 0) return null
  const afterClose = indent + end + closer.length
  const lineRest = /^[ \t]*(?:\n+|$)/.exec(src.slice(afterClose))
  if (!lineRest) return null
  const tex = body.slice(opener.length, end)
  if (!tex.trim()) return null
  return { raw: src.slice(0, afterClose + lineRest[0].length), tex }
}

// Previous character for an inline tokenizer call, taken from the last token
// marked has already produced in this inline run.
function previousChar(tokens) {
  const last = tokens && tokens.length ? tokens[tokens.length - 1] : null
  return last && typeof last.raw === 'string' ? last.raw.slice(-1) : ''
}

// Replace the interior of each `$...$` / `$$...$$` span with filler so the
// emphasis tokenizer does not pair `*` or `_` inside math with ones outside.
// marked has already masked code spans and backslash escapes in this string.
export function maskInlineMath(src) {
  let out = ''
  let i = 0
  while (i < src.length) {
    if (src[i] === '$') {
      const hit = scanInlineMath(src.slice(i), i > 0 ? src[i - 1] : '')
      if (hit) {
        out += '$' + 'a'.repeat(hit.raw.length - 2) + '$'
        i += hit.raw.length
        continue
      }
    }
    out += src[i]
    i += 1
  }
  return out
}

// GFM splits table rows on `|` before inline parsing, so `$|x| \le 1$` in a
// cell would be cut apart. Inside math spans on table lines, `|` is swapped
// for a private-use character of the same length (raw lengths must not
// change); the renderer turns it back into `|`.
export const MATH_PIPE_PLACEHOLDER = '\uE000'

function unmaskPipes(text) {
  return text.split(MATH_PIPE_PLACEHOLDER).join('|')
}

export function maskTablePipesInMath(block) {
  return block.split('\n').map((line) => {
    if (!line.includes('|') || !/[$\\]/.test(line)) return line
    let out = ''
    let i = 0
    while (i < line.length) {
      const ch = line[i]
      if (ch === '`') {
        // Leave code spans alone (GFM wants `\|` there anyway).
        const run = /^`+/.exec(line.slice(i))[0]
        const close = line.indexOf(run, i + run.length)
        const end = close < 0 ? i + run.length : close + run.length
        out += line.slice(i, end)
        i = end
        continue
      }
      if (ch === '$' || (ch === '\\' && (line[i + 1] === '(' || line[i + 1] === '['))) {
        const hit = scanInlineMath(line.slice(i), i > 0 ? line[i - 1] : '')
        if (hit) {
          out += hit.raw.replace(/\|/g, MATH_PIPE_PLACEHOLDER)
          i += hit.raw.length
          continue
        }
      }
      if (ch === '\\') {
        out += line.slice(i, i + 2)
        i += 2
        continue
      }
      out += ch
      i += 1
    }
    return out
  }).join('\n')
}

// Backslash-delimited math cannot be found in marked's masked string: its
// escape masking has already turned `\(` into `++`. So mask those spans from
// the original text, which is offset-aligned with the masked copy. `src` is
// the remaining inline text and `masked` the masked copy of the whole run.
export function maskBackslashMath(src, masked) {
  const offset = masked.length - src.length
  if (offset < 0 || !/\\[([]/.test(src)) return masked
  const out = masked.split('')
  let i = 0
  while (i < src.length) {
    const ch = src[i]
    if (ch === '`') {
      const run = /^`+/.exec(src.slice(i))[0]
      const close = src.indexOf(run, i + run.length)
      i = close < 0 ? i + run.length : close + run.length
      continue
    }
    if (ch === '\\') {
      if (src[i + 1] === '(' || src[i + 1] === '[') {
        const hit = scanInlineMath(src.slice(i), i > 0 ? src[i - 1] : '')
        if (hit) {
          for (let k = i + 2; k < i + hit.raw.length - 2; k++) out[offset + k] = 'a'
          i += hit.raw.length
          continue
        }
      }
      i += 2
      continue
    }
    i += 1
  }
  return out.join('')
}

// marked extension factory. `renderMath(tex, displayMode)` returns HTML.
export function createMathExtension(renderMath) {
  return {
    extensions: [
      {
        name: 'blockMath',
        level: 'block',
        start(src) {
          const m = /(^|\n) {0,3}(?:\$\$|\\\[)/.exec(src)
          if (!m) return undefined
          return m.index + m[1].length
        },
        tokenizer(src) {
          const hit = scanBlockMath(src)
          if (!hit) return undefined
          return { type: 'blockMath', raw: hit.raw, text: hit.tex }
        },
        renderer(token) {
          return `${renderMath(unmaskPipes(token.text), true)}\n`
        },
      },
      {
        name: 'inlineMath',
        level: 'inline',
        start(src) {
          const m = /[$\\]/.exec(src)
          return m ? m.index : undefined
        },
        tokenizer(src, tokens) {
          const hit = scanInlineMath(src, previousChar(tokens))
          if (!hit) return undefined
          return { type: 'inlineMath', raw: hit.raw, text: hit.tex, displayMode: hit.display }
        },
        renderer(token) {
          return renderMath(unmaskPipes(token.text), token.displayMode)
        },
      },
    ],
    tokenizer: {
      emStrong(src, maskedSrc, prevChar) {
        const masked = maskBackslashMath(src, maskedSrc || '')
        if (masked === maskedSrc) return false
        return Tokenizer.prototype.emStrong.call(this, src, masked, prevChar)
      },
      table(src) {
        // Only the block up to the next blank line can belong to a table.
        const blank = BLANK_LINE.exec(src)
        const head = blank ? src.slice(0, blank.index) : src
        const masked = maskTablePipesInMath(head)
        if (masked === head) return false
        return Tokenizer.prototype.table.call(this, masked + src.slice(head.length))
      },
    },
    hooks: {
      emStrongMask(src) {
        return maskInlineMath(src)
      },
      // A masked pipe that did not end up inside math is shown as `|`.
      postprocess(html) {
        return html.includes(MATH_PIPE_PLACEHOLDER) ? unmaskPipes(html) : html
      },
    },
  }
}

// While a reply streams, a display block whose closing delimiter has not
// arrived yet would flash as raw TeX. Cut the text at the last such opener
// (outside code fences) so it appears once complete. Prose is never hidden:
// only a trailing, unterminated display-math block is held back.
export function trimUnterminatedDisplayMath(content) {
  if (typeof content !== 'string' || !content) return content
  // marked normalizes line endings before lexing; do the same so a CRLF
  // closer line is recognized here too.
  content = content.replace(/\r\n?/g, '\n')
  let inFence = null
  let offset = 0
  // Walk line by line so a complete block is skipped as a whole: its closing
  // `$$` line also matches BLOCK_OPEN and must not be mistaken for an opener.
  while (offset < content.length) {
    const nl = content.indexOf('\n', offset)
    const next = nl < 0 ? content.length : nl + 1
    const line = content.slice(offset, nl < 0 ? content.length : nl)
    const fence = /^ {0,3}(`{3,}|~{3,})/.exec(line)
    if (fence) {
      const marker = fence[1]
      if (!inFence) inFence = marker
      else if (marker[0] === inFence[0] && marker.length >= inFence.length) inFence = null
    } else if (!inFence && BLOCK_OPEN.test(line)) {
      const rest = content.slice(offset)
      const block = scanBlockMath(rest)
      if (block) {
        offset += block.raw.length
        continue
      }
      const closed = displayCloserEnd(rest, line)
      if (closed >= 0) {
        // The closer is followed by prose, which the inline rule renders.
        // Resume after the closer's line so it is not read as a new opener.
        const nlAfter = content.indexOf('\n', offset + closed)
        offset = nlAfter < 0 ? content.length : nlAfter + 1
        continue
      }
      // No closer yet: hold the block back unless a blank line follows the
      // opener (a stray delimiter, shown as the literal text it will stay).
      if (!BLANK_LINE.test(rest)) return content.slice(0, offset)
    }
    offset = next
  }
  return content
}

// Offset in `rest` just past the closer of the display opener on its first
// line, or -1 while the closer has not arrived.
function displayCloserEnd(rest, firstLine) {
  const opener = BLOCK_OPEN.exec(firstLine)[1]
  const closer = opener === '$$' ? '$$' : '\\]'
  const end = findCloser(rest, rest.indexOf(opener) + opener.length, closer)
  return end < 0 ? -1 : end + closer.length
}
