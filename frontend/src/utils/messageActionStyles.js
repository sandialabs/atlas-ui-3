/**
 * Shared look of the message-level action buttons (Copy, Read aloud and its
 * playback controls, Correct, Edit) in the action row under a message
 * (issue #1268). One constant so the row reads as one set of controls.
 *
 * Ghost buttons: no resting background, so a row under every answer does not
 * compete with the answer itself. `hover:bg-gray-600` and `border` are the
 * neutral classes the copy flash swaps out (utils/clipboard.js), so a copy
 * outcome still shows in green or red. The 2rem minimum is a comfortable
 * touch target without making the row taller than a line of text.
 */
export const MESSAGE_ACTION_BUTTON =
  'message-action-button inline-flex items-center justify-center min-w-[2rem] min-h-[2rem] p-1.5 rounded-md border border-transparent text-gray-400 hover:text-gray-100 hover:bg-gray-600 text-xs transition-colors duration-150 cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-blue-500'

/**
 * User-message actions stay out of the way until the bubble is hovered or a
 * button is focused; touch screens, which cannot hover, always show them
 * (the `@media (hover: none)` rule in index.css). Assistant actions are always
 * visible.
 */
export const HOVER_REVEAL = 'opacity-0 group-hover:opacity-100 focus:opacity-100 focus-visible:opacity-100'
