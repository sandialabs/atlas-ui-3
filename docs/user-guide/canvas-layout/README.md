# Canvas Layout Controls

Last updated: 2026-12-11

The canvas is the panel that shows tool output -- documents, images, charts,
rendered HTML. By default it opens beside the chat and takes about half the
window. On a narrow window, and especially on a phone, a side-by-side split
leaves both the chat and the document too narrow to read. The canvas header
carries two controls for reshaping that split, plus the existing close button.

## The controls

All three live in the top-right corner of the canvas header.

| Control | What it does |
| --- | --- |
| Expand / Shrink (`Maximize` / `Minimize` icon) | Toggles between **half** (the canvas shares the window with the chat) and **full** (the canvas takes the whole content area and the chat is hidden). |
| Move (`PanelTop` / `PanelRight` icon) | Toggles between **beside the chat** (canvas on the right) and **above the chat** (canvas stacked on top, chat below). |
| Close (`X`) | Hides the canvas entirely. |

Hiding the canvas is not permanent: reopen it from the canvas button in the app
header, and new canvas content arriving from a tool reopens it automatically.

## Browsing earlier canvas output

Every output the canvas shows in a conversation -- documents the assistant
writes with the canvas tool, images, PDFs, HTML pages, plots, and custom tool
views -- is kept in order. When there is more than one, the canvas header shows
a `< 3 / 7 >` control next to the "Canvas" title:

- The arrows step to the previous or next item.
- Clicking the counter opens a list of every item, so you can jump straight to
  one.
- New output is shown as it arrives while you are on the newest item. If you
  have paged back to an older item, it stays on screen and only the total in
  the counter goes up; step forward to the last item (or hide and reopen the
  canvas) to follow new output again.
- Copy and Download act on the item currently shown.

Browsing is display only: it does not send anything to the assistant, change
what it sees, or rerun a tool. Each conversation has its own list. Canvas
documents are saved with the conversation, so they all come back after a
reload; files and custom tool views come back when you switch between
conversations in the same tab, and remain in the file library after a reload.

Paging back to a tool's image (item 2 of 4):

![Canvas header showing 2 / 4 with a generated image](images/canvas-history-image.png)

Reading an older item while the assistant writes a new one: the view stays on
item 1 and the total grows to 5:

![Canvas header showing 1 / 5 while a newer document arrived](images/canvas-history-pinned.png)

After a page reload, every canvas document of the conversation is back (the
image from the earlier view is in the file library):

![Canvas header showing 4 / 4 after reopening the conversation](images/canvas-history-after-reload.png)

On a phone the same control sits in the canvas header:

![Canvas history control at phone width](images/canvas-history-phone.png)

## Narrow windows and phones

Below 768px wide the layout is always stacked -- canvas above, chat below --
because a horizontal split at that width is unusable. The Move control is
hidden while that applies, since there is nothing to choose. Your stored
"beside the chat" preference is not overwritten: widen the window (or rotate a
tablet back to landscape) and the side-by-side layout returns.

The Expand control still works on a narrow window, and is the fastest way to
read a document on a phone: expand to full, read, then shrink back to get the
chat input in view again.

## Persistence

Both choices are remembered in the browser's local storage
(`chatui-canvas-size` and `chatui-canvas-orientation`), so the same device keeps
your layout across sessions. The setting is per-browser, not per-account -- your
phone and your desktop each keep their own preference.
