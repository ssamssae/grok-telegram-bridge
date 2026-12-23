# Grok Telegram Bridge

[English](README.md) · [한국어](README.ko.md) · [Web guide · 웹 설명서](https://product.kangdaejong.com/grok-telegram-bridge/) · [Web verification](docs/feature-map.md)

> **New: a unified edition.** [Unified Bridge](https://github.com/ssamssae/unified-bridge) connects Telegram, Slack and Discord to several AI tools in one program. This bridge keeps working as it is.

Text your own private Telegram bot, and the message runs as a Grok turn on your
computer. Grok's finished answer comes back to your phone.

This bridge is Grok-specific. It is a sibling of the Claude Telegram Bridge and
the Codex Telegram Bridge, but it keeps its own sessions and credentials.

## New in 0.6.11

Link previews are now off in every message the bridge sends. Telegram no longer
opens a link in an answer on its own. Links still work.
[Release notes](RELEASE_NOTES-0.6.11.md).

## New in 0.6.10

The bridge now long-polls Telegram: `getUpdates` asks Telegram to hold the
request for up to 30 seconds, so an idle bridge polls about every 30 seconds
instead of every few seconds, and a new message still arrives right away. The
health file also records the last successful poll (`last_poll_ok_at`) and the
failed polls in a row (`poll_fail_streak`).
[Release notes](RELEASE_NOTES-0.6.10.md).

## New in 0.6.9

`python3 bridge_setup.py doctor` checks an install at any time and changes
nothing: `bridge.env` and the token file, the token with Telegram (`--offline`
skips that call), the `grok` CLI, the tmux session and the Grok in its pane, the
background service, linger on Linux, and any Grok running on another terminal.
Each line reads `[ok]`, `[warn]`, or `[fail]`, and any `[fail]` makes it exit
with 1. Setup now ends by pointing at it. Setup also keeps a copy of a service
file that it did not write before it replaces that file: the copy goes next to
`bridge.env`, and an interactive setup asks first. `--dry-run` lists the files
already there that setup would write over. See
[When It Does Not Work](#when-it-does-not-work) and the
[release notes](RELEASE_NOTES-0.6.9.md).

## New in 0.6.8

`python3 bridge_setup.py setup` sets the bridge up with one command, the way
the author runs it: the TUI lane with terminal turns mirrored to your phone, a
background service, the `grok-tg` attach command, and a self-check of both
directions. See [Like the author](#like-the-author-one-command). A turn that you
start in the terminal now gets the Stop button on its phone progress card too.
Text typed into the bridge's own local input reaches Grok again instead of
stopping with an error, and a restarted tmux session resumes the saved Grok
conversation again. [Release notes](RELEASE_NOTES-0.6.8.md).

## New in 0.6.7

Open `/model` cards stay pinned in your private chat until you choose, they
expire, or the bridge restarts (`GRB_QUESTION_PIN=0` turns this off). The
progress card has a Stop button (`GRB_STOP_BUTTON=0` hides it), a turn you
cancel closes as interrupted, and the progress card and final answer reply to
your message. [Release notes](RELEASE_NOTES-0.6.7.md).

## New in 0.6.5

`/model` now guides you through model, context window, and reasoning effort.
Choices come from your CLI catalog. The bridge applies all settings once after
the final choice and checks all three values. [Release notes](RELEASE_NOTES-0.6.5.md).


## New in 0.6.3

Late background results are labeled separately. They no longer replay an
unrelated question or finish that question's reply wait. See the
[0.6.3 release notes](RELEASE_NOTES-0.6.3.md).

## Input now

If you send a message while Grok is still writing, the bridge queues it and
shows an **Input now** button. Press the button to send the queued message into
the current turn. The button sends Enter only when the input box is empty and
a queue hint is on screen. It does not send Ctrl+C or Escape. Set
`GRB_SEND_NOW_BUTTON=0` to keep the sentence and hide the button. The check
path is in [Web verification](docs/feature-map.md).

## New in 0.6.2

When several Grok sessions share a working directory, Telegram replies now stay
with the session connected to the bridge. Another session's answer no longer
finishes your request or stops its typing indicator. Reply recovery also checks
the whole question before returning an answer.

See the [0.6.2 release notes](RELEASE_NOTES-0.6.2.md) for upgrade details.

## New in 0.6.0

Send `/model` for model-selection buttons, or `/model <model-id>` to switch the
connected Grok TUI session. The CLI supplies the available models. Changing a
model also changes the CLI default. The bridge protects active work and drafts,
and confirms a switch from session metadata. Headless switching is unsupported.

Normal Telegram inputs receive no suggested-reply generation instructions or
reply-style reminders. Existing terminal output and direct terminal input are unaffected.
See [release notes](RELEASE_NOTES-0.6.0.md) for upgrade details.

## Read This First

**This bridge gives a chat app the ability to run commands on your computer.**

That sentence is the whole security model, so please read it slowly. When you
send a message to your bot, the bridge hands that message to Grok, and Grok is
allowed to use its real tools: run shell commands, read files, edit files, run
`git`. It is not a chatbot that only talks back. A line you type on a bus can
delete a file at home.

The only thing standing between the internet and your machine is **one check**:
the bridge compares the Telegram chat id of every incoming message against the
single chat id you configured, and throws away everything that does not match.
That is one line of code, and it is the entire defense. There is no allowlist of
permitted commands, no approval prompt, no sandbox, and no second factor.

So, before you install:

- **Never share your bot's token.** Anyone holding the token can read your bot's
  messages and, if they also learn your chat id, reach your computer.
- **Never add the bot to a group** and never hand it to a friend "to try". It is
  built for exactly one chat: yours.
- **Do not run it on a machine you cannot afford to have damaged.** A first-time
  setup on a spare laptop is a much better idea than your work machine.
- **Assume every message is a command.** "What's in my documents folder?" will
  make Grok actually go and look.

If that trade is not one you want, stop here. This tool is convenient precisely
because it is unguarded, and pretending otherwise would be dishonest.

## What You Can Do With It

Once it is running, you text your bot from anywhere and Grok does real work on
the machine at home:

| You send | What happens |
| --- | --- |
| `what changed in my project today?` | Grok runs `git log` on your machine and summarizes it |
| `fix the typo in README.md line 4` | Grok edits the actual file |
| `is the server still up?` | Grok runs the check and reports back |
| a photo, voice note, video, or file | the bridge saves it locally and hands Grok the path |
| a plain question | Grok just answers, no tools involved |

The conversation keeps its thread. The bridge remembers which Grok session
belongs to your chat, so a follow-up like "now do the same for the other file"
still makes sense.

## What Comes Back To Your Phone

You do not get a wall of tool output. What you do get:

- **The finished answer**, as one or more Telegram messages.
- **Copy-paste command bubbles.** If the answer includes a command you are
  meant to run yourself, that command is sent as its own message with Telegram's
  copy button, not buried in the prose.
- **Suggested-reply bubbles are off by default.** If you opt in with
  `GRB_SUGGESTED_REPLY_SPLIT=1`, a trailing suggestion marker becomes a second
  message. `GRB_SUGGESTED_CONFIRM=1` adds a button that submits that text back
  into the same Grok session. When the split is off, the marker is stripped
  and not shown.
- **One progress line, edited in place** (TUI lane). While a long turn is still
  running, the phone shows a single status message that gets rewritten, instead
  of a new bubble every minute.

If a turn overruns the wait, or the bridge restarts while Grok is still
writing, a late answer is recovered instead of being thrown away. A photo that
was sitting on the clipboard is no longer pasted into Grok just because you
sent a text message.

## What You Need

Billing classification for Grok CLI use is unverified. This bridge does not
guarantee that CLI usage is covered by a subscription. Check your account's terms.

- A computer where the `grok` CLI is installed and logged in. Linux, macOS, or
  WSL on Windows.
- Python 3.
- `tmux`, if you want the TUI lane (explained below). The headless lane does not
  need it.
- The Telegram app on your phone.

## Quick Start

Five steps. Nothing here assumes you have made a bot before.

### Like the author: one command

Create your bot (Step 1) and clone the repository (Step 3). Then run one command
in the cloned folder instead of Steps 2, 4, 5 and 6:

```bash
python3 bridge_setup.py setup
```

Its first question is `Use the author's setup (recommended)? [Y/n]`. Press
Enter for yes. Only two things still need you: paste the bot token at the
hidden prompt, and send `/start` to your bot when setup asks. Setup does the
rest:

- It writes `~/.config/grok-telegram-bridge/token.json`, readable only by your
  user, and `~/.config/grok-telegram-bridge/bridge.env`. It backs up an
  existing `bridge.env` first and keeps its other settings.
- It turns on the switches in the table below.
- It starts Grok in the tmux session `grok` on the socket `grok`.
- It installs a background service (launchd on macOS, `systemd --user` on
  Linux), so the bridge starts again when you log in.
- It adds the `grok-tg` command.
- It sends a test message and checks each direction once: a message from your
  phone reaches Grok in the terminal and the answer comes back (60 seconds),
  and a short probe typed into the Grok session reaches your phone (90
  seconds). The results go to the terminal and to your chat. Each check is one
  short Grok turn.

| Switch | What it turns on |
| --- | --- |
| `GRB_CHAT_LANE=tui` | Grok runs in a visible tmux session instead of one hidden `grok -p` run per message |
| `GRB_TUI_MIRROR_LOCAL=1` | Prompts you type in that session reach your phone too, with the progress card, its Stop button, and the answer |
| `GRB_TUI_FALLBACK_HEADLESS=0` | When the session is gone, the bridge reports it instead of answering from a hidden process |
| `GRB_STOP_BUTTON=1`, `GRB_SEND_NOW_BUTTON=1`, `GRB_QUESTION_PIN=1` | The Stop and Input now buttons and the pinned `/model` cards stay on |

From then on, type `grok-tg` in any terminal to join the Grok session that your
phone uses. If the session is missing, `grok-tg` starts it first. Press
`Ctrl+B`, then `D`, to detach; Grok keeps running. A Grok that you start in
another terminal is not connected to your phone, and setup warns when it sees
one. Answer `n` to keep the public defaults described below (headless lane,
nothing mirrored). `--like-author` skips the question. `--dry-run` prints the
plan, with the files already there that setup would write over, and does not
write, start, or send anything. Setup keeps a copy of a service file that it
did not write before it replaces that file: the copy goes next to `bridge.env`,
and an interactive setup asks first. Run `python3 bridge_setup.py doctor` any
time to check the install again.

### Step 1 — Create your own bot

Open Telegram and start a chat with [`@BotFather`](https://t.me/BotFather) — it
is Telegram's official bot for making bots.

Send it `/newbot`. It asks for a display name (anything, e.g. "My Grok"), then a
username that must end in `bot` (e.g. `my_grok_1234_bot`). When you are done it
replies with your token. It is one long line: a number, a colon, then a
mixed-case string of letters, digits, hyphens and underscores.

Copy it. **That token is a password.** Do not paste it into a chat, a
screenshot, a public repository, or an issue report.

### Step 2 — Find your chat id

Your chat id is the number that tells the bridge "this chat is mine, ignore
everyone else".

Send any message to your new bot (just say `hi`). Then run this on your
computer, pasting your token in place of `<YOUR_TOKEN>`:

```bash
curl -s "https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates"
```

That command asks Telegram for the messages your bot has received. In the JSON
that comes back, find `"chat":{"id":123456789`. That number is your chat id.

If the reply looks empty (`"result":[]`), send your bot another message and run
the command again.

### Step 3 — Install

```bash
git clone https://github.com/ssamssae/grok-telegram-bridge.git
cd grok-telegram-bridge
```

That downloads the bridge into a folder and moves you into it. There is nothing
to compile.

### Step 4 — Save the token

The bridge reads the token from a small JSON file rather than from the command
line. Paste it at the hidden prompt below rather than typing it into a command,
so it never shows up in your shell history:

```bash
mkdir -p ~/.config/grok-telegram-bridge
read -r -s -p "Paste your bot token, then press Enter: " GRB_BOT_TOKEN; echo
GRB_BOT_TOKEN="$GRB_BOT_TOKEN" python3 - <<'EOF'
import json, os, pathlib
path = pathlib.Path.home() / ".config" / "grok-telegram-bridge" / "token.json"
path.write_text(json.dumps({"api_key": os.environ["GRB_BOT_TOKEN"].strip()}))
path.chmod(0o600)
print(f"wrote {path}")
EOF
unset GRB_BOT_TOKEN
```

Line by line: make the folder, read the token without echoing it to the screen,
write it into the file, `chmod 600` so only your user account can read it, then
drop it from the shell environment.

### Step 5 — Start it

```bash
export GRB_TOKEN_FILE=~/.config/grok-telegram-bridge/token.json
export GRB_CHAT_ID=123456789          # the number you found in Step 2
python3 grok_telegram_bridge.py
```

The first two lines tell the bridge where the token is and which chat is yours.
The third starts it. Leave the terminal window open — closing it stops the
bridge.

### Step 6 — Say hello

Text your bot: `hello, what machine are you on?`

You should get an answer back within a few seconds. If you do, you are done.

## Two Lanes: Headless And TUI

The bridge can drive Grok in two ways. The difference matters mostly when
something goes wrong.

**Headless (default).** Each message you send runs one `grok -p "<your message>"`
process, which exits once it has answered. Simple, and nothing is left running
between messages.

**TUI.** A single Grok terminal session stays open inside `tmux`, and your
messages are typed into it. You can attach to that session on the machine
(`tmux attach`) and watch what is happening in real time, which is the reason to
prefer it — a headless run is invisible while it works.

In the TUI lane, send `/clear` or `/new` to start a fresh session. The bridge
rebuilds the tmux pane; it does not paste those words into Grok. If you also
type into that tmux session on the machine and want those turns on your phone,
set `GRB_TUI_MIRROR_LOCAL=1`.

Tool access is identical in both lanes. Neither one restricts what Grok may do.

## Settings

Every setting is an environment variable. Only the first two are required.

| Variable | Default | What it does |
| --- | --- | --- |
| `GRB_TOKEN_FILE` | — | Path to the JSON file holding your bot token. Required. |
| `GRB_CHAT_ID` | — | The one Telegram chat id allowed to reach this machine. Required. |
| `GRB_CHAT_LANE` | `headless` | `headless` or `tui`. See "Two Lanes" above. |
| `GRB_GROK_BIN` | `grok` | Path to the `grok` binary, if it is not on your `PATH`. |
| `GRB_GROK_TIMEOUT` | `180` | Headless lane: seconds to wait for one turn before giving up. |
| `GRB_TUI_ANSWER_TIMEOUT` | `180` (example env) | TUI lane: seconds to wait for one turn. Raise this for long jobs. |
| `GRB_TUI_MIRROR_LOCAL` | `0` | TUI lane: set `1` to also send turns typed in the tmux session to Telegram. |
| `GRB_STATE_DIR` | `~/.grok-telegram-bridge/state` | Where the chat-to-session mapping is kept. |
| `GRB_GROK_DISALLOWED_TOOLS` | empty | Comma-separated tool ids to take away from Grok. Empty means **no restriction**. See below. |
| `GRB_GROK_CHAT_RULES` | a work-lane rule | Extra instructions prepended to every turn. |
| `GRB_DRY_RUN` | `0` | Set `1` to run without calling Grok at all — useful for checking your setup. |

### Putting the guard rails back

`GRB_GROK_DISALLOWED_TOOLS` is how you re-restrict the bridge without editing
code. Give it a comma-separated list of tool ids and Grok never sees those tools
at all — they are removed from its schema, so it cannot call them even if it
wants to.

A conservative list that turns the bridge back into a chat-only assistant:

```bash
export GRB_GROK_DISALLOWED_TOOLS="run_terminal_cmd,run_terminal_command,grep,read_file,search_replace,list_dir,web_search,web_fetch,todo_write,task,search_tool,get_command_or_subagent_output,Agent"
```

The list looks redundant on purpose. Some tools are documented under one id but
show up in session logs under another (`run_terminal_cmd` versus
`run_terminal_command`), and a few that run are not in the documentation at all.
Listing both spellings costs nothing; missing one costs everything.

**In the TUI lane this variable does not work.** Grok accepts
`--disallowed-tools` there but only prints a warning and ignores it, which is
worse than no protection because it looks like it worked. Use permission rules
(`--deny`) for the TUI lane instead.

## When It Does Not Work

**Start with the doctor.** In the cloned folder, run:

```bash
python3 bridge_setup.py doctor
```

It prints one line per check, marked `[ok]`, `[warn]`, or `[fail]` with a
short reason, and it exits with 1 when any check fails. It changes nothing.

- `bridge.env` and the token file exist, only your user can read them, and the
  chat id is set. The token itself is never printed.
- Telegram accepts the token: one `getMe` call. `--offline` skips it.
- The `grok` CLI is found.
- In the TUI lane: tmux is installed, the bridge's tmux session is running, and
  Grok runs in its pane.
- The background service is loaded (launchd) or active (`systemd --user`). On
  Linux the doctor also checks linger. Without linger, the service stops when
  you log out. The doctor prints the command that turns it on
  (`sudo loginctl enable-linger $USER`); it does not run it.
- A Grok that runs on another terminal is not connected to your phone. The
  doctor warns about it; use `grok-tg` instead.

**Nothing comes back at all.**
Check the terminal where you started the bridge. If it says the token file is
missing, the path in `GRB_TOKEN_FILE` is wrong. If it says the api key is empty,
the JSON file is malformed — it must be exactly `{"api_key": "..."}`.

**The bridge is running but ignores you.**
Almost always the chat id. Redo Step 2 and compare the number with what you set
in `GRB_CHAT_ID`. A message from any other chat is silently discarded by design,
so there is no error to see.

**It answers, but very slowly, or times out at 180 seconds.**
Grok is probably investigating with tools rather than just answering. Either
raise `GRB_GROK_TIMEOUT` (headless) or `GRB_TUI_ANSWER_TIMEOUT` (TUI), or
narrow the job — "read file X and tell me Y" is faster than "figure out what
is wrong". If the answer lands after the wait, the bridge still tries to send
it rather than dropping it.

**A text message pulled in a photo you did not send.**
That was a real bug: leftover clipboard media could ride along with a text
paste. Current builds strip that. Restart the bridge if an older process is
still running.

**`grok: command not found`.**
The bridge could not find the CLI. Point `GRB_GROK_BIN` at the full path, e.g.
`export GRB_GROK_BIN=$HOME/.local/bin/grok`.

**A stale session sticks around after you change settings.**
The TUI lane keeps a long-lived Grok process, and it keeps the flags it was
started with. Restarting the bridge does not restart that session. Kill the tmux
session and let it be recreated.

## What This Is Not

- It is not multi-user. One chat id, one machine.
- It is not a sandbox. Grok runs with your user account's full permissions.
- It does not ask before acting. There is no approval prompt.
- It does not share code with the Claude or Codex bridges, so their settings,
  slash commands, and safety behaviors do not carry over.

## License

MIT, matching the sibling bridges.

## Interface language

Use `/language en` or `/language ko` in your configured Telegram chat; `/language`
shows the current setting. The selection persists after restart. Public installs
default to English. Bridge instructions, notices and controls are localized;
your prompts, AI answers, option text and model identifiers remain unchanged.

For the initial setting, use `GRB_LANGUAGE=en` or `GRB_LANGUAGE=ko`.
See [language settings and verification](docs/i18n.md) for precedence and coverage.
