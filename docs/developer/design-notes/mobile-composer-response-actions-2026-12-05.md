# Responsive Composer and Response Actions Below the Message

Date: 2026-12-05

Issue #1268. Two changes to make chat comfortable on phones and in narrow
windows: the composer puts the message box full width above one compact
toolbar, and assistant response actions move from the message header to a
row under the reply.

## 1. Composer

### Before

The message box shared a row with the attach, dictation, stop and send
buttons; the model, tools, prompt and context controls were a second row
beneath. On a 375px phone the buttons took about 40% of the row's width.

### After

`ChatArea` renders one bordered box (`.composer-shell`, `data-testid=
"composer-shell"`):

```
+---------------------------------------------------+
| textarea (full width, auto-grows)                 |
| [attach] [model][tools][prompt][ctx]  [mic][stop][send] |
+---------------------------------------------------+
```

- **One textarea, never moved.** The compact and expanded looks differ only in
  CSS, so the element keeps focus, the caret, the on-screen keyboard and a
  dictation in progress. The Playwright check tags the element before
  focusing and confirms the same node is still focused after typing at every
  width.
- **Container queries, not the viewport.** `.composer-pinned` is a named
  container (`container-name: composer`). Rules in `index.css` key on its
  width, so an open canvas, the sidebar on a tablet, or a split-screen window
  get the narrow layout too. The selectors already had phone styling behind
  Tailwind `sm:` (viewport) utilities; marker classes
  (`composer-narrow-sr`, `composer-narrow-show`, `composer-narrow-hide`,
  `composer-xnarrow-hide`, `composer-model-anchor`) apply the same look from
  the container query. Tailwind 3 has no container variants without a plugin,
  so these live as plain CSS.
  - `max-width: 40rem`: two-line minimum once focused or with a draft
    (`:focus-within` / `data-has-text`), icon-only prompt control, short
    context estimate, tool count without the word, no second workspace
    switcher, panels anchored to the toolbar row at full width, and the
    settings group scrolls sideways rather than overlapping the action
    buttons if it still does not fit.
  - `max-width: 26rem`: gauge-only context meter, no chevrons, tighter gaps.
  - Wider than 40rem, the settings group wraps onto a second line instead
    (long model or prompt names), with attach, dictation, Stop and Send kept
    on the bottom line (`align-items: flex-end`). Desktop popovers keep
    opening from their own trigger.
- **Forms.** The `<form>` wraps only the message box. The toolbar is outside
  it and Send submits through its `form` attribute, so the selectors' own
  buttons (several have no `type="button"`) and the context meter's
  compaction form can never submit the chat draft (review on #1273).
- **Growth is upward.** The footer is bottom-anchored, so the toolbar stays
  put when the box grows; a tap never lands on a control that moved.
- **Height.** `COMPOSER_MAX_HEIGHT` is 240px (was 128px). The inline
  `max-height` is `COMPOSER_MAX_HEIGHT_CSS`, the smaller of that and 40% of
  `--app-viewport-height`, so the keyboard-up phone keeps room for the
  transcript.
- **16px text** in the box keeps iOS from zooming the page on focus.
- **Auto-approve** stays where #762 put it, on the Active Tools strip above the
  composer, unchanged.
- The phone panel cap in `index.css` subtracts 4rem (was 3.5rem) for the
  taller toolbar band under the panels.

Measured with Playwright (Chrome, phone widths with touch emulation), all
states (empty, focused, typing three lines, after a reply, recording):

| Width | Message box / composer width | Page overflow | Controls covered |
|------:|-----------------------------|---------------|------------------|
| 320   | 302 / 304px | 0 | context meter scrolls into view after the first reply; prompt too while recording |
| 375   | 357 / 359px | 0 | none |
| 390   | 372 / 374px | 0 | none |
| 768 (sidebar open, 428px composer) | 426 / 428px | 0 | none |
| 900   | 558 / 560px | 0 | none |
| 1280  | 842 / 844px | 0 | none |

At 320px with dictation, Stop and the context meter all on, the settings group
needs about 30px more than it has; it scrolls sideways (attach, dictation, Stop
and Send are outside the scroller and never move).

## 2. Response actions

`Message` now renders assistant actions -- Copy, Read aloud (and its pause,
stop and speed controls while playing), Correct -- in a `role="group"` row
labelled "Response actions" under the content. They are always visible: no
hover is needed, so they work on touch screens, and a reader who finishes a
long answer does not scroll back to the top. The row is omitted while a reply
streams. User-message actions (Edit, Copy) stay in the bubble header,
revealed on hover or focus as before: an action row under every user bubble
added a line of empty height for buttons that are rarely used.

The buttons share `MESSAGE_ACTION_BUTTON` (`utils/messageActionStyles.js`):
ghost buttons with 2rem targets. `hover:bg-gray-600` and the border are the
classes the copy flash swaps (`utils/clipboard.js`), so the green / red copy
result still shows. Code-block copy buttons are unchanged.

## Tests

- `test/mobile-composer-layout.test.jsx`: textarea before the toolbar row,
  controls in the row, no wrap, same element across focus / typing / blur,
  container-query rules present, 16px text.
- `test/message-response-actions.test.jsx`: actions follow the reply, are
  never hover-only on assistant replies, absent while streaming; user actions
  stay in the header.
- `test_e2e/tests/mobile-toolbar-panel.spec.js` (local only) still opens the
  first panel through the "Chat controls" group.

## Screenshots

Taken with Playwright against a built bundle (mock LLM and mock audio
service).

| | |
|---|---|
| ![375px, empty composer](images/1268/phone-375-empty.png) | ![375px, typing a three-line prompt](images/1268/phone-375-typing.png) |
| ![375px, Copy and Read aloud under the reply](images/1268/phone-375-response-actions.png) | ![375px, Read aloud playing: pause, stop, speed](images/1268/phone-375-read-aloud.png) |
| ![375px, dictation recording](images/1268/phone-375-dictation.png) | ![320px, typing](images/1268/phone-320-typing.png) |
| ![375px, light theme](images/1268/phone-375-light.png) | ![768px with the sidebar open: narrow composer on a wide screen](images/1268/tablet-768-sidebar-typing.png) |

![1000px with a long model name: the settings wrap above the action buttons](images/1268/desktop-1000-long-model.png)

![1280px: response actions under the reply, composer toolbar](images/1268/desktop-1280-response-actions.png)
