# Memory

Last updated: 2026-12-17

When your administrator has turned it on, ATLAS can remember durable facts about you across conversations -- preferences, decisions and why you made them, stable facts about your work -- so you do not have to repeat them.

## Turning it on

Open **Tools & Settings** and choose the **Memory** tab. Switch on **Use memory**. It is off until you turn it on, and the choice is remembered for your account only: someone else signing in on the same browser starts with it off. If your administrator has turned on roaming settings, turning memory off on one device turns it off on all of them; turning it on elsewhere does not switch it on in a browser where it is off. That browser tells you, and you turn it on there yourself.

While it is on, the assistant can search your memories and save new ones in your chats.

Memory is used only in chats saved to the server. In a chat set to **Not saved** or **Saved in this browser**, it is not used even with the switch on; the Memory tab says so.

The bar above the message box shows a **Memory** switch next to **Auto-approve** whenever you have tools selected, and on its own while memory is on. It reads **On** when the assistant can use memory in this chat, **Off** when you have turned it off, and **Paused** when the switch is on but this chat cannot use it (not saved to the server, or no compliance level selected). Hover over it for the reason, or click it to turn memory on or off.

## Compliance levels

If your deployment uses compliance levels, memories belong to the level they were saved at. The Memory tab shows the memories of the level of the conversation you have open (or the level you selected). Memories saved at one level never appear at another, and memory is not available while "All Levels" is selected.

## Managing memories

In the Memory tab you can:

- **Search** your memories and filter by topic. Results update as you type; clear the box to see everything again.
- **Create** a memory: a one-sentence summary of the fact, details, at least two topics, and optionally an expiry for facts that go stale.
- **Edit** any memory. If the assistant changed it while you were editing, you are asked to reload.
- **Disable** a memory to hide it from the assistant without losing it, and enable it again later.
- **Retire** a memory that is no longer true, with a reason. Retired memories are kept for history.
- **Delete** a memory permanently.
- **Export** the memories of the current level as a JSON file.

Click a memory to open it in place in the list. Each memory shows its history, including whether you or the assistant made each change. Expiry dates are shown as the calendar day the memory was set to expire.
