# Tools and Settings Panel (issue #836)

Last updated: 2026-12-15

The top bar used to carry three separate entry points -- a wrench for tools and
integrations, a gear for settings, and a sun/moon for the theme. They are now
one button, **Tools and Settings**, that opens a single tabbed panel. Its icon
is a gear with a small wrench badge: the gear says "settings", the badge says
tools live there too. A bare wrench is reserved for tools themselves -- the
tool picker under the message box, the Active Tools bar, and the model
picker's tool-support icon -- so the header button no longer reads as
"tools only".

![Header with the single Tools and Settings button](screenshots/836-01-header.png)

## Tabs

| Tab | What it holds | Shown when |
| --- | ------------- | ---------- |
| Tools & Integrations | The former tools panel: installed MCP servers, tool and prompt selection, marketplace link | `FEATURE_TOOLS_ENABLED` |
| Data Sources | Data sources available to search | `FEATURE_RAG_ENABLED` |
| Prompts | Your custom prompt library ([details](../custom-prompts/README.md)) | `FEATURE_CUSTOM_PROMPTS_ENABLED` |
| General | LLM temperature, agent iterations, tool approval, compact messages, debug, Globus, and the theme gallery | always |
| User Info | Reserved stub (issue #595) | always |
| Admin | The most-used admin controls, plus a link to the full dashboard | user is in an admin group |

The panel opens on **Tools & Integrations** when that feature is on, and
remembers the tab you were last on for the rest of the session.

![Tools and Integrations tab](screenshots/836-02-tools-tab.png)

Tool selections are still staged: change what is enabled, then **Save and Close**.
Switching tabs keeps pending selections, and closing the panel with unsaved
selections still raises the save/discard prompt.

## Saving and closing

Every tab ends the same way: one button at the bottom that takes you out of the
panel (issue #1309).

| Tab | Footer button | What it does |
| --- | ------------- | ------------ |
| Tools & Integrations | **Save and Close** (and **Discard Changes**) | Saves the staged selections and closes the panel |
| General | **Save and Close** (and **Cancel**, **Reset to Defaults**) | Saves the temperature, agent iterations, debug and helper-text settings and closes the panel. **Cancel** throws the unsaved General changes away and closes |
| Prompts | **Done**; the prompt editor has **Save** and **Save and Close** | **Save** stores the prompt and keeps you in the library, so you can write several in a row. **Save and Close** stores it and closes the panel |
| Data Sources | **Done** | Closes the panel. Source changes apply as you make them, so there is nothing to save |
| User Info | **Done** | Closes the panel |
| Admin | **Done** | Closes the panel. Admin configuration is saved inside each card's editor (**Save** keeps the editor open, **Done** saves and closes it) |

Switches that already apply immediately -- the theme, **Auto-Approve Tool
Calls**, **Compact Tool Messages**, **Reduce helper text**, debug mode, and the
audio buttons -- do not wait for **Save and Close**.

Unsaved work on *another* tab is never dropped silently. Save and Close, Done,
the X, Escape, and clicking outside the panel all check every tab first and
switch to the one that still has changes:

- an unfinished prompt in the editor asks whether to discard it;
- unsaved **General** settings ask whether to save or discard them;
- staged tool selections ask whether to save or discard them.

Choosing **Cancel** in any of these prompts keeps the panel open with your
changes intact. If a save fails -- for example, the server rejects a prompt or
an admin configuration -- the panel and the editor stay open and the error is
shown, so nothing you typed is lost.

## Light and dark mode

The theme toggle moved off the top bar into **General → Appearance**. The
choice is saved in this browser. When your administrator has turned on account
settings sync, the theme and its accent, density, message width and font are
also saved to your account once you choose them, and follow you to your other
browsers and devices; until then each browser keeps its own. The Light/Dark shortcut replaces a selected
retro preset with the opposite classic Light or Dark theme; it does not keep
the retro preset and only change its base mode.

![General tab with the Appearance toggle](screenshots/836-03-general-tab.png)

## Theme gallery

**General** shows a **Theme gallery** below Appearance. It is grouped into
sections (issue #1308):

- **Standard**: the classic Light and Dark.
- **Modern**: OLED Black (pure black for night and mobile use), Warm Paper (a
  low-glare sepia for long reading), Focus Minimal (slate and navy), and the
  developer palettes Nord, Catppuccin Mocha and Latte, Tokyo Night, Gruvbox
  Dark, Solarized Dark and Light, and Rose Pine.
- **Accessibility**: High Contrast Dark and Light (WCAG AAA 7:1 text, explicit
  borders, heavier focus rings, colorblind-safe status colors) and
  Colorblind-Safe Dark and Light (blue/orange status colors instead of
  red/green pairs).
- **Retro**: the 53 Retro Design System themes, shown only when your
  administrator has turned retro themes on.

Standard, Modern and Accessibility themes are always available. Picking a
theme applies it immediately and it is saved per browser.

### Personalize

Above the gallery, **Personalize** layers your own preferences over the theme.
Each is a fixed list of choices, saved per browser next to your theme:

- **Accent color**: Theme default, Blue, Emerald, Amber, Violet or Rose. Changes
  links, header accents, focus rings, the send button and your message
  bubbles. Each preset is tuned per theme so text stays readable. Retro themes
  keep their own accents, so the control is disabled while one is applied.
- **Density**: Comfortable or Compact (slightly smaller text and spacing
  everywhere).
- **Message width**: Full width, or a Narrow reading column for long answers.
- **Body font**: Theme default, System sans, Editorial serif, Monospace, or
  Readable (relaxed letter and line spacing, using a hyperlegible font if
  one is installed on your computer). Code blocks stay monospace.

Classification banners and security badges never change with any of these
options.

- **Find a theme** searches names, eras, and tags (for example `windows`,
  `terminal`, or `1995`). **Design category** narrows the list to one era.
- **Favorite current theme** stars the theme you are using; **Remove current
  from favorites** un-stars it. Favorites are saved per browser.
- **Favorites only (N)** limits the gallery to your starred themes.
- When a search, category, or the favorites filter hides the theme you are
  using, a **Show selected theme** button appears. It clears the filters and
  moves keyboard focus to that theme's radio button. **Clear theme filter**
  resets the search, category, and favorites filter without moving focus.
- **Showing X of Y themes** under the filters is announced to screen readers
  as the list changes.

Every theme keeps message, tool, approval, and log text at WCAG AA contrast
(4.5:1), and classification and security badges look the same in every theme.

### When the Retro section is missing

Retro themes are controlled by two administrator flags (see
[Configuration](../../admin/configuration.md#retro-themes)):

- `VITE_FEATURE_RETRO_THEMES` (build time, default on) decides whether the
  catalog is compiled into the app at all.
- `FEATURE_RETRO_THEMES_ENABLED` (run time, default off) decides whether it is
  offered.

When either is off, the gallery shows only its Standard, Modern and
Accessibility sections. If you had picked
a retro theme earlier, Atlas shows its base Light or Dark mode instead, from the
first paint, and keeps your choice: it comes back if the administrator turns
the themes on again.

## Agent mode

Agent mode lets the model chain tool calls on its own until it decides the
task is done. In plain terms, it can take multiple steps: call the tools you
have selected, inspect the results, and continue until it can answer. With no
tools selected it behaves like normal chat, and it always needs a model that
supports tool calling. It is **on by default** (issue #849): a browser that has
never made a choice starts with it enabled, an explicit "off" choice you made
earlier is kept, and the header toggle (or Ctrl+Alt+A) still switches it any
time.

The header toggle is icon-only. Next to it, a question-mark button opens a
short explanation of what Agent Mode does and offers a **Choose tools** action.
When Agent Mode is on with no tools selected, the composer shows a persistent
callout with the same explanation, the model requirement for your current
model, a **Choose tools** action, and a shortcut to turn Agent Mode back off.

While a run is active, a high-visibility status stays above the message box --
visible even if you have scrolled up to read earlier output -- with the current
step and a **Stop** action. It reads the same run state as the composer, so the
two can never disagree.

On a short window (about 950px tall or less -- a laptop, or a browser that is
not maximized), the transcript keeps about half the screen. The panels above
the message box scroll inside the composer instead of pushing the history
into a thin strip. Attached files collapse to a **files attached** button;
activate it to get the same file list and extraction controls back. When the
window is also wide, the agent status and the active-tools row share one
line. The longer status explanation is still there for a screen reader. The
workspace switcher stays in the header on these windows, so it is not repeated
under the message box. With a mouse or trackpad the feedback button sits in the composer
band, beside the controls, instead of over the transcript; on a touch screen
it floats above the composer instead (see below). Taller windows keep the
previous layout.

In the message box, **Enter** sends and **Shift+Enter** starts a new line. The
composer does not show a permanent reminder of this shortcut (issue #1270), so
the space goes to the conversation; screen readers still announce it when the
message box takes focus.

The composer is one box: the message box spans its full width, and every
control sits on a toolbar underneath -- attach on the left, then the model,
tools, prompt and context controls, and dictation, **Stop** and **Send** on the
right. Long model names shorten and many enabled tools show as a count, so
neither takes width from the message box. The message box grows as you type,
up to about 240px (less on a short screen or with the on-screen keyboard up),
and then scrolls inside. Assistant replies have their **Copy**, **Read aloud**
and **Correct** buttons in a row under the reply, always visible; code blocks
keep their own copy button in the block header.

On a narrow composer -- a phone, a narrow browser window, a split screen, or a
chat narrowed by the canvas or the sidebar -- the composer takes a compact
layout. It follows the width the composer actually has, not the size of the
screen. Empty and unfocused, the message box is one line; once you tap into it
or start a draft it opens to two lines so a longer prompt is comfortable to
write and review. Nothing under your finger moves: the box grows upward from
the toolbar, and it is the same text field throughout, so the keyboard,
the cursor and a dictation in progress are not interrupted. The toolbar
controls shrink to icons (the prompt and context controls name themselves in
their tooltip and to a screen reader), their panels open across the full
composer width, and the second workspace switcher is left out. On the narrowest phones, if the controls still do not fit, the
model, tools, prompt and context group scrolls sideways; attach, dictation,
Stop and Send always stay in place.

![Phone composer, empty: a one-line message box above the toolbar](screenshots/1268-01-phone-composer-empty.png)

![Phone composer while typing: the message box uses the full width above the toolbar](screenshots/1268-02-phone-composer-typing.png)

![A reply on a phone with Copy and Read aloud in the row under it](screenshots/1268-03-phone-response-actions.png)

On a phone (narrower than 640px) the short placeholder stays on one line.
During an agent run there is a single **Stop**, an outline button on the
composer toolbar that stays in view however far the panels above it scroll;
the run status above shrinks to one line, and its longer explanation is kept
for screen readers.
The Active Tools row, which holds the **Auto-approve** switch, stays above the
composer and shortens the switch to **Auto: On/Off**. The feedback button
floats above the composer instead of taking a column beside it, and hides
while you type; a phone or tablet held in landscape (a short touch screen)
places it the same way, so the message box keeps the full width there too. The
layout follows the on-screen keyboard. On narrow touch screens, the chat
also follows the visible viewport if the browser pans when the message box
takes focus. Floating notifications and dialogs follow the same visible area. The
panels above the composer remain scrollable, and the message
box leaves room for the transcript.

**General → Max Agent Iterations** bounds how many tool steps one agent turn
may take. The slider's upper end is the ceiling your ATLAS administrator
configured (`AGENT_MAX_STEPS`), and a saved value above that ceiling is
clamped to it.

### Reduce helper text

**General → Reduce helper text** hides optional onboarding copy, help buttons,
and hover hints, including the Agent Mode explanation and the long form of the
no-tools callout. Core labels, selected values, run status, warnings, and
actions stay visible. It is off by default, so first-time and occasional users
still get the explanations.

## Tool approval

**General → Auto-Approve Tool Calls** controls whether tool calls wait for your
confirmation before they run.

- **Off (the default):** a tool call stops at an **APPROVAL REQUIRED** row in
  the transcript and runs only after you click **Approve** (you can edit the
  arguments first, or **Reject** with an optional reason).
- **On:** tool calls run without asking -- including calls in conversations
  you are not currently viewing, and after you close the browser. The server
  applies the switch, so a run does not stop to wait for a page that is gone.
  Turning it off during a turn asks again before the next tool, including a
  turn that is not saved to the server. That change reaches the runs your
  open page is connected to. A run being handled by another server process
  keeps the choice it started with until your page connects to that process.
- **Auto-approve never answers admin-marked tools.** When an administrator
  marks a tool as requiring approval (per-tool `require_approval` or
  `FORCE_TOOL_APPROVAL_GLOBALLY`), auto-approve leaves its calls for you to
  approve.

Some calls never reach the switch at all, admin-marked ones included. A policy
hook can approve a call on its own, and approving an agent launch covers the
tool calls made inside that sub-conversation, so neither prompts. A hook that
*escalates* a call to "ask" wants a person to look at it, so auto-approve does
not answer it; neither does it answer a call inside a conversation an agent
launched that the launch approval did not cover. Those rows say auto-approve
is on but the call needs your answer.

The same switch sits on the **Active Tools** bar above the message box
(**Auto-approve: Off / On**) whenever tools are selected, and each approval
row says why it is asking: auto-approve is off, an administrator marked the
tool as requiring approval, or auto-approve is on but the server still asked
and the automatic answer could not be sent, so it waits for you.

### Always allow one tool

You can stop being asked about a single tool without turning auto-approve on
for everything (issue #1310). An **APPROVAL REQUIRED** row offers **Always
allow** next to **Approve**: it approves that call and remembers the tool, so
later calls of the same tool run without asking while every other tool still
asks. This suits a read-only tool such as a search or a lookup, while tools
that write, delete or send stay behind the prompt.

- The choice is saved to your account, not to the browser. It works on every
  device you sign in on, in conversations you are not viewing and after you
  close the browser. Someone else who signs in on the same browser does not get
  it.
- It covers the tool as it was when you allowed it. If the tool's description,
  its inputs or its server changes, the tool asks again and the row says why.
  Choose **Always allow** again if you still want it.
- If ATLAS cannot check the tool's current definition, for example because its
  server is down, it asks.
- It never answers a tool an administrator marked as requiring approval, a
  call a policy hook escalated to "ask", or a call inside a conversation an
  agent launched. **Always allow** is not offered on those rows.
- It matches the tool's exact name (`server_tool`). A tool with the same name
  on a different server is a different tool and still asks.
- **General > Auto-Approve Tool Calls** lists your always allowed tools once
  you have one. **Remove** stops allowing a tool and **Remove all** clears the
  list. **Reset to Defaults** in General clears it too. A removal applies to
  the next call, on every device and in conversations that are already running.
- Some deployments have nowhere to keep the choice, and there the button does
  not appear. On a server without a database, your choices last until it
  restarts.

## Model capability icons

Each row in the model picker shows two icons, each with a tooltip and a screen
reader name:

| Icon | Supported | Not supported |
| ---- | --------- | ------------- |
| Image | Green picture: "Accepts image input" | Grey picture with a slash: "No image input" |
| Wrench | Blue wrench: "Supports tool calling" | Grey wrench struck through: "No tool calling" |

Unsupported states differ in shape (the slash), not only in colour, and the
grey glyph keeps at least 3:1 contrast against the menu in both themes.

## Admin tab

Admins get the three most-used dashboard cards inline -- **MCP Configuration &
Controls**, **Banner Messages**, and **User Feedback** -- fully featured, not
read-only summaries. Everything else (logs, telemetry, config viewer, MCP
server manager, help content) stays on the full dashboard, one click away via
**Full Admin Page**.

![Admin quick controls tab](screenshots/836-04-admin-tab.png)

## Finding your custom prompts quickly

The prompt picker under the chat input now has a **New system prompt** button
and a pencil next to each of your saved prompts.

![Prompt picker with edit and create buttons](screenshots/836-05-prompt-selector.png)

Either one opens the Tools and Settings panel on the **Prompts** tab with the
editor already open on that prompt.

![Prompt editor opened from the picker](screenshots/836-06-prompt-editor.png)

## Chat-bar controls (UX review follow-up)

A UX review on PR #839 asked for the day-to-day controls to sit where the work
happens instead of in the top bar. The strip under the message box now carries
the model, the tools, and the prompts, in that order.

### Model

The model picker moved out of the top bar. It behaves exactly as it did there
-- vision/tools capability icons, the expandable model card, and the per-model
API key button -- but the menu opens upward. Hovering a capability icon names
it ("Accepts images", "No tool use"), and screen readers read the same names.
With compliance levels on, each model's row also shows the levels it is approved
for, in the model list and under a gateway's team alike.

### Tools

**Tools** opens a searchable menu of every available tool, grouped by server,
each row an icon, the tool name, a one-line description, and an on/off toggle.
Small changes never need a trip into the full panel; the footer link opens
Tools and Settings for everything else.

### Prompts

The picker's section heading used to read "Custom Prompts" in the same weight
as the selectable rows below it. It now reads **ADD CUSTOM PROMPTS** as a
muted, uppercase, non-interactive label.

### Enabled data sources

Enabled datasets show as pills above the message box. Each pill removes its
dataset; past three, the rest collapse into a `+N more` summary that expands in
place. The **Data Sources:** label opens the picker.

## Data sources live with the search tool

Data sources are only ever consumed by search, so the picker is the second tab,
**Data Sources**, in Tools and Settings rather than sharing the **Tools &
Integrations** tab.

The left-hand **Sources** drawer is unchanged and still available; both render
the same `DataSourcesSelector` component. It slides over the chat as an
overlay at every screen width -- opening it no longer pushes the chat to the
right, and it covers the banner strip while open, the same way it always has
at mobile widths. Clicking the shaded area outside it, the X in its header,
or Escape closes it; if you opened it from the keyboard, focus returns to the
**Sources** button when it closes (after a mouse open, click back into the
page as usual). Dataset
names wrap instead of being clipped, so a long name (or one with a suffix
appended) stays readable.

Data source changes apply as soon as you make them, unlike tool and prompt
checkboxes, which are staged until you press **Save and Close**.

### The search tool follows your data sources

Selecting data sources turns on the built-in `atlas_search` tool for you. You
do not have to tick it separately, and there is nothing to switch off: the
tool is on because of the sources you selected, and it goes back to being an
ordinary toggle once you deselect them all.

While the sources are selected, `atlas_search` is shown as enabled in both the
tools list and the chat-bar **Tools** menu, with the note *Automatically
enabled by selected data sources.* It cannot be switched off there -- that
would contradict the sources you just picked.

Being on is not the same as being called. The model decides whether a
question is worth a search, so it may answer without reading the sources. If
the search tool is turned off in your deployment, Atlas says so instead of
quietly leaving your sources unread.

## Launching subagents (sub-conversations)

When your administrator has enabled it, the built-in **Launch Subagent** tool
(`atlas_launch_subagent`) lets a conversation delegate pieces of a task to
subagents: independent conversations that each work on their own. The tools
that do this are listed together under **Subagents** in the built-in `atlas`
server. Tick **Launch Subagent** in the tools list, then ask for the work to be
split up. In the transcript, a delegated run shows up as a **Launch Subagent**
tool call, and reading its answer as **Get Subagent Result**.

These tools used to be called `atlas_launch`, `atlas_get_runs`, `atlas_result`,
`atlas_follow_up` and `atlas_discover_launch_options`. The old names still
work, so a saved prompt or workspace that mentions them does not need to be
changed, but new prompts should use the new names.

ATLAS discovers the current authorized workspaces and model names inside `atlas_launch_subagent`
when needed. You can separately select **Discover Subagent Options**
(`atlas_discover_subagent_options`) to inspect
those choices, but ticking **Launch Subagent** does not add that tool automatically. Launch is
blocked with an actionable error if discovery fails, returns no choices, or the
launch arguments are not in the discovered options.

Each sub-conversation is told which of **your saved workspaces** to run under,
and that workspace decides which tools and data sources it may use -- so save a
workspace for the kind of work you want to hand off before asking for one. The
sub-conversation runs on a model you name, appears in your history as its own
conversation, and starts immediately: the conversation you are in gets the new
conversation's id back rather than waiting for an answer, so open it from the
history list to follow along. Stopping the conversation that launched them stops
the sub-conversations too.

Approving the launch approves the sub-conversation's own tool calls, so it can
work without stopping to ask you again - except for tools your administrator has
made always-approve, which still prompt inside the sub-conversation and pause it
until you open that conversation and answer.

The conversation that launched a sub-conversation can also talk back to it. Tick
`atlas_follow_up_subagent` as well, and the model can send a finished sub-conversation its
next message -- a correction, a clarifying question, the next step -- instead of
starting a fresh one that has forgotten everything. The follow-up and its reply
appear in the sub-conversation's own transcript, and it carries on with the same
workspace and model it was launched with: if that workspace has since been
deleted or is no longer available to you, the follow-up is refused rather than
quietly moved to a different one. Approving the `atlas_follow_up_subagent` call
approves that turn's tool calls, the same way approving a launch does.

A sub-conversation can never use a tool, model or data source you could not use
yourself, and how deep they may nest and how many may run at once are limits
your administrator sets.

## Top bar sizing

The admin shield is gone -- admin controls are the Admin tab, and the full
dashboard is one click on from there -- and Help is an icon rather than
icon-plus-word.

The left-hand button labels are now driven by the header's own measured width
rather than a viewport media query. The header sits beside the sidebar and the
canvas panel, so a viewport query kept labels at widths where they no longer
fit and dropped them at widths where they did; "New Chat" was the worst case.

| Header width | Result |
| ------------ | ------ |
| >= 1080px | Full desktop button cluster |
| >= 760px | Buttons keep their text labels |
| < 760px | Icon-only buttons, cluster collapses into the menu |

## How it works

| Layer | Component | Responsibility |
| ----- | --------- | -------------- |
| Shell | `App.jsx` | Owns panel open state, the tab to open on, and the prompt intent |
| Panel | `SettingsPanel` | Tab chrome; hosts the tools, data sources, prompts, general, user-info, and admin tabs |
| Tools | `ToolsPanel` (`embedded` prop) | Same component as before; renders bodyless-of-chrome inside the panel and stays mounted across tab switches |
| Admin | `admin/AdminQuickPanel` + `useAdminConfigActions` | The three cards, sharing notification/modal plumbing with `AdminDashboard` |
| Prompts | `PromptSelector` -> `utils/settingsPanelEvents` -> `PromptManager` | The picker asks for a tab and an edit/create intent via an `atlas:open-settings` window event |
| Chat bar | `ModelSelector`, `ToolSelector`, `EnabledDataSourcesIndicator` | Model, tool toggles, and dataset pills under the message box, rendered by `ChatArea` |
| Data sources | `DataSourcesSelector` | One picker rendered by both `RagPanel` (drawer) and `ToolsPanel` (inline, `dense`) |
