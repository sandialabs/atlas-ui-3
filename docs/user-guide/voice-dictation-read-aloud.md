# Dictation and Read-Aloud

Last updated: 2026-12-05

If your administrator has turned them on, Atlas can type what you say and
read replies to you. The two features are separate; you may have one, both
or neither.

## Dictating a prompt

1. Click the **microphone** button on the toolbar under the message box,
   next to **Send**. The first time, your browser asks for permission to use
   the microphone.
2. Speak. The button turns into a red **stop** button with a timer, and a
   **cancel** (X) button appears beside it.
3. Click **stop** to finish. Atlas transcribes the recording and puts the
   text into the message box at the cursor.
   ![The composer while recording: a red stop button with a timer and a cancel button beside Send](voice-dictation-recording.png)

   ![The transcript placed in the message box, ready to edit](voice-dictation-transcript.png)

4. Read it over, fix anything that was misheard, add to it, and press
   **Send** when you are ready. Unless you turn on automatic submission
   (below), dictation never sends a message for you.

### Sending dictated prompts automatically

To skip step 4, open **Settings**, go to **General**, find **Voice**, and turn
on **Automatically submit voice queries** (shown while the microphone button
is). It is off until you turn it on, and
your choice is saved in this browser. With it on, the message is sent as soon
as the transcription finishes, including anything you had already typed in the
message box. It works the same on desktop and on a phone.

Nothing is sent if you cancel the recording, if transcription fails, or if no
speech was detected. The send follows the same rules as pressing **Send**: if a
reply is still being written, or Atlas is not connected or you need to sign in
again, the text stays in the message box for you to send later. Tools that need
your approval still ask for it.

Click **cancel** instead of stop to throw the recording away: nothing is
transcribed or inserted. Recording stops by itself at the length limit your
administrator set and transcribes what was recorded up to then. Starting a new
chat or opening another conversation while you are recording, or while a
recording is being transcribed, cancels it, so what you said is not put into a
different conversation's message box.

### Dictating on a phone

While the microphone is recording, Atlas asks the browser to keep the screen
on, so a long recording is not cut off when the screen would normally dim and
turn off. The screen goes back to its normal timeout as soon as recording
stops. This only prevents the automatic timeout: pressing the power button or
switching to another app can still stop the recording, and some browsers or
battery-saving modes do not allow it, in which case recording works as before.

If the browser or your device stops a recording part-way (for example the
screen turned off or another app took the microphone), Atlas tells you so and
transcribes what it captured up to that point. Check the text, which may stop
mid-sentence: it is put in the message box but is never sent automatically,
even with automatic submission on. If nothing had been captured yet, Atlas
asks you to try again.

If the microphone button says access is blocked, allow the microphone for
the site in your browser's site settings (usually the icon at the left of
the address bar) and try again.

## Having a reply read aloud

1. Under a finished assistant reply, click the **speaker** button in the row
   of actions beneath it, next to **Copy**.
2. After a moment the audio starts, and the button becomes **pause**,
   **stop** and a **speed** menu (0.75x to 2x). The speed you pick is
   remembered.
3. Starting another reply stops the one that is playing.

![An assistant reply being read aloud, with pause, stop and speed controls in the action row under it](voice-read-aloud-playing.png)

The action row is always shown under a finished reply, on a phone and with a
mouse, so you never have to scroll back to the top of a long answer or hover
to find it.

Code blocks are skipped rather than read character by character. A very long
reply is read up to the limit your administrator set, and Atlas tells you
when it has shortened one.

## Showing or hiding the buttons

Open **Settings**, go to **General**, and find **Voice**. There is one
switch for the microphone button and one for the read-aloud button (plus the
**Automatically submit voice queries** switch described above). Until
you change a switch it follows your administrator's default. Your choice is
saved in this browser.

![The Voice section of Settings, with a switch for each button](voice-settings.png)

A switch only appears for a feature your administrator has made available to
you. If neither is available, the Voice section is not shown.

Administrators: see [Dictation and Read-Aloud](../admin/audio-stt-tts.md).
