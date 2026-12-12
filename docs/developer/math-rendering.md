# Math (LaTeX/KaTeX) Rendering

Last updated: 2026-12-11

Assistant messages and the Canvas panel render LaTeX math with KaTeX through
one shared pipeline (issue #1300). This page describes how delimiters are
recognized, how the output is sanitized, and what to keep in mind when
changing it.

## Where it lives

| File | Role |
|------|------|
| `frontend/src/utils/mathTokenizer.js` | Delimiter scanning; `marked` block/inline extensions; streaming trim |
| `frontend/src/utils/mathMarkdownRenderer.js` | The math-aware `Marked` instance, KaTeX options + LRU cache, `renderMarkdownWithMath()` / `renderSanitizedMarkdownWithMath()` |
| `frontend/src/utils/markdownRenderer.js` | Shared link/code renderer overrides and `DOMPURIFY_CONFIG` (MathML allowlist) |
| `frontend/src/components/Message.jsx` | Chat replies: renders, adds citation badges, then sanitizes |
| `frontend/src/components/CanvasPanel.jsx` | Canvas markdown (legacy canvas text and markdown/text files) |

## Delimiters

| Syntax | Mode |
|--------|------|
| `$...$`, `\(...\)` | inline |
| `$$...$$`, `\[...\]` | display (a block when it starts a line and nothing follows the closer on its line) |
| ```` ```latex ````, ```` ```tex ````, ```` ```math ```` fences | display |
| `\ce{...}` (mhchem) | inside any of the above |

Math is tokenized *inside* `marked`'s lexer, not by regex passes over the raw
text, so CommonMark code (backtick and `~~~` fences, 4-space indented code,
code spans of any backtick length) is never scanned for math, and there are no
string placeholders for prose to collide with.

Scanning rules (modeled on Pandoc's `tex_math_dollars`):

- A backslash always pairs with the next character. `\\[2pt]` (a matrix row
  break with spacing), `\\(` and `\$` are never delimiters.
- Math never spans a blank line, so a stray `$` or `$$` cannot pair with a
  delimiter in a later paragraph.
- An inline `$` opens only when followed by a non-space character. The first
  unescaped `$` after it must be a valid closer (preceded by a non-space, not
  followed by a digit); otherwise there is no math. "costs $5 and $10",
  "$PATH and $USER" and "$5, while $x^2$" stay prose; `$x^2$` and `$2^n$` render.
- `\$` in prose renders as a literal `$`.
- `*` and `_` inside math (any delimiter) do not pair with emphasis outside it,
  `|` inside math does not split GFM table cells, and math renders inside link labels.
- RAG citation badges (`[1]`) are never inserted inside `<math>`, so TeX
  annotations such as `\sqrt[3]{x}` stay intact.

## Output and sanitization

KaTeX renders with `output: 'htmlAndMathml'`, `trust: false` (so `\href`,
`\url`, `\includegraphics` and `\htmlClass` stay inert) and `maxSize: 50`. The
visual HTML is `aria-hidden`; the MathML tree with its TeX `<annotation>` is
what screen readers announce and what copy-paste uses.

`DOMPURIFY_CONFIG` lists every MathML tag and attribute KaTeX emits
(`KATEX_MATHML_TAGS` / `KATEX_MATHML_ATTRS`); the Canvas merges it with its
iframe allowances through `buildMathSanitizeConfig()`. The tests compare the
MathML tree before and after sanitization for a corpus of expressions, so a
missing entry fails CI. KaTeX nests elements inside MathML token elements for a
few constructs (`\overset`, `\underset`), which HTML parsing would move out of
the MathML namespace; `normalizeKatexMathml()` re-wraps those tokens as
`<mrow>` so the tree survives.

## Streaming and performance

- Each expression is rendered once and cached (LRU, 500 entries), so the 30 ms
  token flushes of a streaming reply do not re-typeset finished equations.
- While a reply streams, a trailing display block whose closing delimiter has
  not arrived is held back (`trimUnterminatedDisplayMath`) instead of flashing
  raw TeX. Prose, inline `$`, and anything inside an open code fence are never
  hidden.

## Air-gap

KaTeX, its fonts (imported through `katex/dist/katex.min.css`, emitted into
`dist/assets/`) and the mhchem extension are bundled. Never load KaTeX CSS,
fonts or extensions from a CDN.

## Tests

- `frontend/src/test/latex-rendering.test.js` - delimiters and every defect class from #1300
- `frontend/src/test/canvas-latex-rendering.test.jsx` - Canvas rendering and sanitization
- `frontend/src/test/message-latex-rendering.test.jsx` - chat message rendering and streaming

## Screenshots

Chat message streamed from a fixture model (display blocks, matrices,
`aligned`, tables with `|` inside math, mhchem, code left raw):

![Math in a chat message](images/math-rendering-chat.png)

Edge cases: currency and shell variables stay text, `\$` is a literal dollar,
invalid TeX is shown as an inline KaTeX error rather than breaking the message:

![Math edge cases](images/math-rendering-edge-cases.png)

The Canvas panel uses the same renderer:

![Math in the Canvas panel](images/math-rendering-canvas.png)
