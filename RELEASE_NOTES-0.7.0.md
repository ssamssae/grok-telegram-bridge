# 0.7.0 — Answer Grok's questions and tool permissions with Telegram buttons

**Security fix. Please update.** In 0.6.11 and older, a message you sent from
Telegram while Grok showed a question or a tool-permission card could answer or
cancel that card. The first choice, usually "allow", could be picked with nobody
pressing it. Restart the bridge after the update.

This is the last feature update for this bridge. New features go to
[Unified Bridge](https://github.com/ssamssae/unified-bridge). This bridge keeps
working as it is.

## What changed

When Grok shows a question card or a tool-permission card in the connected TUI
session, the bridge sends its text to Telegram with one button per choice. Press
a button, and the bridge types that one answer into the Grok terminal.

- A question with one answer gets a button for each choice.
- A tool permission gets two buttons: **Allow once** and **Deny**. There is no
  "always allow" button. The bridge never reads those lines of the card.
- Right before it types the key, the bridge reads the screen again. If the card
  on screen is not the card it sent — it was answered on the computer, or a new
  question replaced it — nothing is typed and you are told the question has
  already passed.
- The same question is sent once. Its buttons are removed when the card leaves
  the screen.
- If the terminal window is scrolled up (tmux copy mode), nothing is typed and
  the buttons stay. Scroll the window to the bottom, then press the button again.
- While a card is up, text you send from Telegram is not typed into the
  terminal. It waits, and goes in once after the card closes. This also holds for
  a turn started on the computer, and with the buttons turned off. You get one
  message per card asking you to answer the card first. If another card comes up
  while your text still waits, you get the message for that card too.
- The bridge presses Enter only after your text shows in Grok's input box, and
  presses it again only while no card is up and the text is still there. If the
  screen does not change at all for 3 seconds after the paste, it presses Enter
  once as before, as long as the input box is showing.
- Not covered: a card that appears in the instant between the last look at the
  screen and the key, and windows that are not question or permission cards, such
  as the model picker. The Space, Ctrl+C and pasted text still go to such a
  window. Enter does not, and you are told the text was not sent.
- Waiting text is kept in memory. Restarting the bridge or sending `/clear`
  drops it.
- If a card could not be sent, the bridge sends it again up to three times, at
  least 30 seconds apart. If a button is pressed and no key goes in while the
  same question is still up, a new card comes once.
- Only the configured chat can press the buttons.

## What you still answer on the computer

- Questions that take several answers, and answers you write yourself.
- A command too long for the card to show in full, a file edit (the card does
  not show what will change), and a request with hidden characters. Telegram
  shows these with **Deny** only.
- A question that talks about money: pricing, billing, upgrades, payments and the
  like. Grok's "You've hit your usage limit" card is one, and one of its choices
  is "Continue with API pricing". Telegram shows the text with no buttons. An
  ordinary question that uses such a word also comes without buttons.

A folded long command is shown the way the terminal draws it, including the `·`
mark Grok puts where a line was folded.

In a small window (80x24), the card for a long command can come up without its
title row. The bridge reads that card too, and sends the part it can see with
**Deny** only.

## Fixed for the new Grok (2.0)

On a fresh install with no Grok hooks, Grok 2.0 answered in its window and
nothing came back to Telegram. The bridge read answers from
`agent-transcripts/<session>.jsonl`, and Grok 2.0 writes that file only for
people who have hooks set.

- The bridge now reads the conversation from
  `~/.grok/agent-host/sessions/<session>/session.sqlite`. Grok writes this file
  with or without hooks. The bridge opens it read-only. If the file is locked or
  cannot be read, the bridge keeps what it read last and reads again on the next
  poll. No hook is installed, and you do not run setup again.
- When that file does not exist, the bridge reads what it read before:
  `agent-transcripts`, and `chat_history.jsonl` for older Grok. A session that
  has both files is read from one of them, so an answer is sent once.
- Grok 2.0 does not record where a turn ends. The bridge now tells from the
  screen whether a turn is running. A turn has ended when the resting screen is
  seen twice in a row and stays for 2 seconds (`GRB_TUI_SCREEN_SETTLE`); the
  bridge then waits `GRB_TUI_TURN_END_GRACE` (3 seconds) for the answer to be
  recorded.
  - After you deny a tool permission or cancel a turn, the next message goes in
    within about 5 seconds. It used to wait about 3 minutes 30 seconds. The
    progress card closes as stopped, with no failure message.
  - The Stop button shows on the progress card while the turn runs.
  - With `GRB_TUI_MIRROR_LOCAL=1`, the answer of a turn you started on the
    computer reaches your phone once. This also holds when a Telegram message
    was waiting for that turn to finish.
- A turn that was already running when your message went in is not tied to your
  message: it gets no Stop button from that message, and its end is found the
  old way.
- `/model` works with Grok 2.0 again, from the buttons and as `/model <name>`. It
  no longer stops with "Could not read the model settings catalog". Grok 2.0
  keeps its model list in
  `~/.grok/agent-host/models_cache.json`. The bridge reads that file or
  `~/.grok/models_cache.json`, whichever was written last. The context window and
  effort buttons come from that list. A model with one context window gets no
  window button.
  - Some models can run at **Standard** or **Fast** speed (for example `grok-4.7`,
    `grok-4.6` and `composer-2.5`). Fast uses more of your usage. The bridge always
    asks for Standard and says `Fast: off`. To use Fast, choose it on the computer.
  - After the change, the bridge reads the model, context window and effort that
    Grok wrote in the session folder and tells you what it read. If the model did
    not change, it says so and names the model in use. If it cannot read those
    files, it says the change is unconfirmed.
  - If Grok still asks for one more choice, the bridge does not choose for you. It
    clears the command from the input box and asks you to choose on the computer.
- Older Grok that writes `events.jsonl` works as before.

## Settings

The feature is on by default in TUI mode. Turn it off with:

```bash
GRB_QUESTION_BUTTONS=0
```

With it off, the bridge does not read the screen to make buttons. It still looks
for a card before it types your text. Existing buttons (Stop, send now, suggested
reply, model selection) are unchanged.

If a newer Grok draws its input box differently and every message comes back as
not sent, turn off the checks before the paste and before the first Enter:

```bash
GRB_SUBMIT_SCREEN_GUARD=0
```

## Upgrade

Restart only the bridge. Keep the native Grok session and existing state files.

Card layouts were checked against Grok 2.0.25 screens. If a newer Grok draws a
card the bridge does not recognize, it sends nothing and you answer on the
computer as before.
