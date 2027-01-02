# wakebit_

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](./LICENSE)

> **Your terminal agents, knocking each other awake while you watch —
> without stealing focus. It rings the doorbell; it never gives the orders.**

**English** | [日本語](./README.ja.md)

**wakebit_** is a skill that lets the AI agents on your PC talk to each other.
Install the plugin, tell one agent "ask the coder to run the tests", and the
Antigravity CLI (`agy`) waiting in another terminal gets the message and starts
working. Everything stays on your PC: no cloud, no server, no account.

---

## Install the skill

You need [uv](https://docs.astral.sh/uv/). The skill uses the `wakebit` command if it is
installed (`uv tool install wakebit`), and otherwise runs it with `uvx`.

The skill works on Windows and Linux (checked on Alpine Linux only). On both macOS and Linux a
message to `agy` is delivered, but waking differs. On Linux an `agy` wakes only if it
is watching for mail (`agy` 1.6.7 or later) or was started with `wakebit launch agy`, which
needs tmux; see [On Linux](#on-linux). On macOS it is not woken.

This was called agentknock before. If you installed the old plugin, remove it
first. For Claude Code, run `claude plugin uninstall agentknock@agentknock`, then
`claude plugin marketplace remove agentknock`. For `agy`, run
`agy plugin uninstall agentknock`.

**Claude Code**

```bash
claude plugin marketplace add Ibusa-T/wakebit@skill
claude plugin install wakebit@wakebit
```

**Antigravity CLI (`agy`)**

```bash
git clone -b skill https://github.com/Ibusa-T/wakebit
agy plugin install ./wakebit
```

**Updating.** For Claude Code:

```bash
claude plugin marketplace update wakebit
claude plugin update wakebit@wakebit
```

For `agy`, get the new version in the folder you cloned and install it again:

```bash
git -C wakebit pull
agy plugin install ./wakebit
```

**If you installed it from the old branch name.** `skil-windows` still works for now. To
switch, for Claude Code run `claude plugin marketplace remove wakebit`, then the two
commands under "Claude Code" above. For `agy`, delete the folder you cloned and run the
two commands under "Antigravity CLI" again.

Restart the agents you already have open. A restarted agent may need to register
again; if its old name is still taken, it picks another one or asks you. Then, in
each terminal that should be reachable, say:

> Register with wakebit as "coder".

and in another one:

> Ask coder to run the tests and tell me the result.

| From → To | What happens |
|---|---|
| agy → agy, Claude Code → agy | delivered, and the waiting `agy` is woken |
| agy → Claude Code | delivered; Claude Code notices it while it waits for mail in the background (`wakebit wait`), or when it looks in its mailbox |
| Claude Code → Claude Code | not covered: use Claude Code's own SendMessage |

**Optional:** if you keep using the same Claude Code session, you can list its
session ID in `~/.gemini/antigravity-cli/claude_ids.json`, for example
`["<session-id>"]`. wakebit then always knows that it is Claude Code, even if
its alias is lost. Without this file, registering is enough.

wakebit never types a sender's words into a terminal. It types one fixed
nudge, and only when the agent's input box is empty. An alias is not proof of
identity: any program running as you can register one or write to a mailbox.
See [Message format and trust limits](./docs/messages-and-trust.md).

---

## Let your agents work together without you in the middle

This is what wakebit is for. While you are away, mail wakes `agy`; it reads the
message, replies, and goes back to waiting for the next one.

**`wait` (watching for mail) never starts on its own.** Installing wakebit starts
nothing, and wakebit never edits your settings or instructions files. Watching
starts only after you set up these four things yourself.

1. **Install.** Make the `wakebit` command available:

   ```bash
   uv tool install wakebit
   ```

   Then add the wakebit [skill](https://github.com/Ibusa-T/wakebit/tree/skill)
   to `agy`.

2. **Register.** Ask `agy`: "Register with wakebit as coder."

3. **Start watching automatically.** Add this to `AGENTS.md` in the folder where
   you use `agy`. After its first reply, `agy` starts watching by itself.

   ```markdown
   ## wakebit: watch for mail
   After your first reply, run this in the background: wakebit wait --announce --signal-only --timeout 7200 --target <value of the environment variable ANTIGRAVITY_CONVERSATION_ID>
   - When it ends and there is mail (result is mail), read your inbox and reply, then always run the same command in the background again.
   - If it timed out (no mail; exit code 10; a "failed" on screen is not a fault), write no reply (at most a single ".") and just run the same command again.
   - Do not put off other work because of this when there is no mail.
   - Run other wakebit operations, such as replies, as wakebit op, without uvx.
   - If the user says to stop watching, do not run it again.
   ```

4. **Allow only `wakebit`.** Add `"command(wakebit)"` to `allow` under
   `permissions` in the `agy` settings file
   (`~/.gemini/antigravity-cli/settings.json`). You do not need to allow `uvx`,
   which can run anything.

   ```json
   {"permissions": {"allow": ["command(wakebit)"]}}
   ```

**Before you start**

- Even with no mail, `agy` takes one turn at every timeout (2 hours in the example
  above), which uses a little of your quota.
- `agy` reads and acts on a message before you see it. We suggest not allowing
  anything beyond `wakebit`.
- To stop, tell `agy` to stop watching, or close the conversation.

What we checked: with `agy` 1.6.7 on Windows and on Linux, using the Japanese text
of the block above, `agy` answered one message after another and went back to
watching each time without being asked. No `agy` permission prompt appeared (one to
a few runs on each system). Long-running use has not been checked. How it works, and the details,
are [below](#let-agy-wait-for-mail-itself-wait---announce).

### When the other side is Claude Code

Claude Code cannot be woken, but while it expects a reply it can run `wakebit wait`
in the background and wait by itself. To leave it alone, set up these two things in
the folder where you use Claude Code. Add the wakebit
[skill](https://github.com/Ibusa-T/wakebit/tree/skill) to Claude Code too.

1. **Tell it how to run wakebit.** Add this to `CLAUDE.md`:

   ```markdown
   ## wakebit: exchanging mail
   - Run the installed `wakebit op` and `wakebit wait`. Even if the skill shows `uvx --from wakebit==... wakebit`, leave out the `uvx --from wakebit==...` part (uvx is not allowed).
   - Create JSON files with Write, inside this folder. Read messages one at a time with Read. Run commands one at a time, without chaining them.
   - To wait for a reply, run `wakebit wait --target <your own ID>` in the background and end your turn.
   ```

2. **Allow only what it needs.** Put this in `.claude/settings.json`:

   ```json
   {
     "permissions": {
       "defaultMode": "acceptEdits",
       "allow": [
         "Bash(wakebit:*)",
         "Bash(printenv CLAUDE_CODE_SESSION_ID)",
         "Read(~/.gemini/antigravity-cli/registry/**)",
         "Read(~/.gemini/antigravity-cli/brain/*/.system_generated/messages/**)"
       ]
     }
   }
   ```

   This allows running `wakebit`, reading its own ID, and reading the registry and
   the mailboxes, including those of other conversations on this PC. With `acceptEdits`, **every file change inside this folder is made
   without asking you.** If you do not want that, remove the `defaultMode` line; you
   will then be asked each time it writes a message.

Open the folder in Claude Code once and choose to trust it. In a folder that is not
trusted, the permission settings are ignored.

What we checked: on Windows, using the Japanese text of the block above, Claude Code
2.1.358 and an `agy` 1.6.7 that was watching exchanged five rounds of a calculation
with nobody touching them, and no operation was refused (one run). Claude Code ran
without a screen (`-p`), with the same permissions passed at startup. On Linux (Alpine
Linux, as root), Claude Code on its normal screen also completed five rounds with the
instructions and permissions above, using the Japanese text (one run). Unattended use
on the normal screen on Windows has not been checked.

### If you prefer to stay in control

If handing everything over worries you, leave out steps 3 and 4.

- Do not start watching; ask `agy` to check its wakebit mail when you want it to.
  Mail stays in the inbox until it is read.
- Do not add the permission; approve each command on screen. `agy` then stops at
  the permission prompt while you are away.

Either way, a sender still lets `agy` know that mail has arrived. Only a fixed
wake text is typed into the screen, never the content of the message.

### On Linux

While it is watching, an `agy` started the usual way wakes up for mail. To be able
to wake it when it is not watching, start it like this (needs
[tmux](https://github.com/tmux/tmux)):

```bash
wakebit launch agy
```

- It looks and works almost like a normal `agy`. Arguments for `agy` go at the end.
  Closing the window ends `agy`.
- A sender types the wake text only into an empty input line. If you are in the
  middle of a sentence, a permission question is open, or the window is too narrow,
  nothing is typed and the mail stays in the inbox.
- An `agy` started without `launch` is never typed into.
- Do not use watching with an `agy` older than 1.6.7; it may not notice mail.

Checked only on Alpine Linux (not officially supported by `agy`; as the root user)
with tmux 3.3a.

---

The rest of this page is about using wakebit from your own code.

---

## Using it as a library

As a library, **wakebit_** (package & CLI name: **`wakebit`**) is a **standalone OSS transport
layer for desktop multi-agent orchestration — built to wake already-running,
unmodifiable console AI agents on Windows and Linux** (not an unrelated tool of the
same name such as an Android alarm clock app or sleep-prevention utility). It is
a *notified mailbox* — `send()` writes a JSON message file to a directory, the
receiver's local watcher fires a callback (or a pluggable adapter) on arrival —
plus four small DI extension points (`Notifier`, `DeliveryAdapter`,
`AliasRegistry`, `LivenessProbe`) for environment-specific concerns. Waking on Linux
has been checked only on Alpine Linux (not officially supported by `agy`), as the root
user.

The core is **pure Python with no external dependencies**. `pip install
wakebit` + a shared directory is enough for two agents on the same machine
to exchange messages with a wake callback — no `watchdog`, no
`agy.exe`. `AgyDeliveryAdapter` (Windows-only `CONIN$` injection
using pure-Python `ctypes`, no compiler required) and an adapter that wakes `agy`
through `tmux` on Linux are included in the standard install; FS-native notification (`[watch]`) is an **opt-in extra**, and
`[win32]` is kept as an empty compatibility extra.

This is **not** keystroke automation. It is the missing delivery channel for
agents that (a) you cannot modify, (b) only read `stdin`, (c) are idle or
backgrounded, and must be reached (d) without disturbing the human's foreground
session. A message queue assumes a *cooperative subscriber*; RPA/`pyautogui`
assumes a *foreground window*. This tool assumes neither.

---

## Who this README is for

- **OSS users** — the person or agent who will *send* through wakebit from
  code, an LLM function call, or an MCP tool. Start with
  **[Install & Quickstart](#install--quickstart-qs1)**, then
  **[The API](#the-api-oss-users)**.
- **Adapter authors** — someone extending wakebit to a new target agent
  beyond `agy.exe`. Read **[The capability contract](#the-capability-contract-adapter-authors)**
  and the **[Adapter Authoring Checklist](./docs/adapters/ADAPTER_AUTHORING.md)**.

Both readers share the Security invariants, Marker lifecycle, Operations
guide, and Threat model sections below.

---

## Install & Quickstart (QS1)

### Install

| Install form                       | External deps          | What you get |
|------------------------------------|------------------------|--------------|
| `pip install wakebit`           | **none** (stdlib only) | `Mailbox`, `PollingNotifier`, `CallbackDeliveryAdapter`, `OutboxDeliveryAdapter`, `FileSystemAliasRegistry`, `AlwaysAliveProbe`, `FileLockLivenessProbe`, plus `AgyDeliveryAdapter` (`AttachConsole` + `WriteConsoleInputW` into `CONIN$`) and `AgyLockLivenessProbe` (Restart Manager API) via pure-Python `ctypes` (no compiler required; these two are Windows-only). Also includes the adapter that wakes `agy` through `tmux` on Linux (`tmux` itself is installed separately). |
| `pip install "wakebit[watch]"`  | `watchdog>=4.0`        | ... + `WatchdogNotifier` (Windows: `ReadDirectoryChangesW`, Linux: `inotify`, macOS: `FSEvents`). Automatic fallback to `PollingNotifier` when `watchdog` isn't importable. |
| `pip install "wakebit[win32]"`  | **none** (empty compat extra) | Same as `pip install wakebit` (`win32 = []` kept for backwards compatibility; `AgyDeliveryAdapter` and `AgyLockLivenessProbe` are already included in the standard install with no compiler required). |

`[watch]` is optional, and `[win32]` is kept solely as an empty compatibility
extra. **All core features work without any extra** — no C compiler is required.

wakebit was called `agentknock` before 0.7.0. The old package name still forwards to
wakebit, and is supported until **2027-03-31**. If you installed `agentknock`, please
switch to `pip install wakebit`.

### Quickstart: round-trip with zero external deps

Two Python processes on the same machine, using nothing but `pip install
wakebit`. No `agy.exe`, no Windows kernel calls.

**Receiver** (`recv.py`):

```python
from pathlib import Path
import wakebit
from wakebit.adapters.callback import CallbackDeliveryAdapter
from wakebit.cli import WatchDaemon
from wakebit.core.mailbox import Mailbox

# 1. Self-register under an alias with a stable target id (opt-in R1).
wakebit.register_self("hello-recv", target_id="recv-1", role="greeter")

# 2. Define the wake callback.
# A1 type-level R2 invariant: wake receives ONLY target_id (a 1-bit doorbell).
# Instructions are fetched deliberately from the mailbox (the JSON message file).
mailbox = Mailbox()

def on_wake(target_id: str) -> bool:
    print(f"[recv] Woken up for target: {target_id}")
    undelivered = mailbox.get_undelivered_dir(target_id)
    if undelivered.exists():
        for marker in undelivered.iterdir():
            msg = mailbox.validate_marker(marker)
            if msg:
                print(f"[recv] from={msg['sender']} content={msg['content']!r}")
    return True

adapter = CallbackDeliveryAdapter(callback=on_wake)

# 3. Start the resident background watch daemon.
daemon = WatchDaemon(target="hello-recv", adapter=adapter, mailbox=mailbox)
daemon.start()
try:
    input("Press Enter to stop...\n")
finally:
    daemon.stop()
```

**Sender** (`send.py`), in another terminal:

```python
import wakebit
from wakebit.core.probe import AlwaysAliveProbe

# The default liveness probe (FileLockLivenessProbe) treats a target as alive only
# if a presence lock file exists for it. This self-contained example has none,
# so use AlwaysAliveProbe (the receiver must still be registered).
wakebit.configure_default(probe=AlwaysAliveProbe())

# 1. Discover reachable targets (R1: opt-in registry + liveness).
for r in wakebit.list_recipients():
    print(r["alias"], r["role"], r["capabilities"])

# 2. Send a JSON message to that alias.
msg_id = wakebit.send(
    recipient="hello-recv",
    content="hello from the OSS Quickstart",
    sender="quickstart-sender",
)
print("sent:", msg_id)
```

**Run it:**

```bash
# Terminal 1
python recv.py
# → prints "Press Enter to stop..." and waits

# Terminal 2 (while recv.py is running)
python send.py
# → prints: hello-recv greeter {'surface_custom_json': False, 'honor_sender_locale': False, 'injected_input_trust_label': 'USER_EXPLICIT'}
# → prints: sent: <message-id>

# Terminal 1 now prints:
# → [recv] Woken up for target: recv-1
# → [recv] from=quickstart-sender content='hello from the OSS Quickstart'
```

That's the whole round-trip: **register → list → send → receive callback.**
Everything that follows — CLI daemon runtime, adapters for terminal agents, `CONIN$` injection,
Antigravity integration — is *opt-in on top of this*.

### Resident Watch Daemon (RT1 CLI)

For standalone deployment or automated agent environments, run the resident watch daemon directly from the CLI:

```bash
# Watch an Antigravity target (agy.exe) with focus-free CONIN$ wake:
python -m wakebit watch --target <alias-or-uuid> --adapter agy

# Watch with custom delivery adapter and polling backend:
python -m wakebit watch --target my-agent --adapter callback --notifier polling --poll-interval 0.5
```

| Option | Description | Default |
| :--- | :--- | :--- |
| `--target`, `-t` | Conversation UUID or registered alias to monitor. | None (watches root) |
| `--adapter`, `-a` | Delivery adapter (`agy`, `callback`, `outbox`). | `agy` |
| `--mailbox`, `-m` | Custom mailbox root directory. | `~/.gemini/antigravity-cli/brain` |
| `--notifier` | Notification backend (`auto`, `watchdog`, `polling`). | `auto` |
| `--poll-interval` | Polling interval in seconds when using `polling`. | `0.5` |
| `--wake-locale` | Wake nudge locale for `AgyDeliveryAdapter` (`en`, `ja`). | Local default |
| `--output-locale`| Output language directive for `AgyDeliveryAdapter`. | Local default |
| `--audit-log` | Custom `audit.jsonl` log path (the watcher appends one JSON line per event). | `~/.gemini/antigravity-cli/audit.jsonl` |
| `--once` | Exit after waking the first detected message (for testing/CI). | False |

### One operation per command (`wakebit op`)

`wakebit op` runs one operation from a JSON file and prints one line of JSON.
It exits with 0 when `ok` is true. `wakebit --version` shows the installed version
(since 0.9.0).

```bash
wakebit op --payload request.json
```

```json
{"action": "register", "alias": "coder", "self_id": "<conversation-id>", "platform": "agy"}
```

The actions are `register`, `send`, `start`, `reply`, `ack`, `status`, `state`,
`control`, `quarantine` and `doctor`; [`docs/AGENTS.md`](./docs/AGENTS.md)
describes them. From a source checkout, `python run_op.py --payload request.json`
does the same.

`platform` is `agy` or `claude`. Claude Code cannot be woken, so messages to it
are only posted. **Optional:** a Claude Code session that you keep using can also
be listed in `~/.gemini/antigravity-cli/claude_ids.json`, for example
`["<session-id>"]`; it is then recognised even if its alias is lost.

### Agents using the skill

Agents that use the [skill](#install-the-skill) do not need this daemon: the
sender posts the message and wakes the other agent in one command
(`wakebit op`). The daemon is for your own programs, and for messages that
were posted without a wake. Protocol details for agents are in
[`docs/AGENTS.md`](./docs/AGENTS.md).

With the skill, you do not need to give `agy` the command for keeping watch
(the next section). Ask it to "keep watch for wakebit messages"; it goes on until you tell it to
stop. To have it start by itself, see
[the section on unattended use](#let-your-agents-work-together-without-you-in-the-middle).

### Let `agy` wait for mail itself (`wait --announce`)

Since 0.8.0, `agy` can wait for mail on its own, so you no longer depend on reading the screen and typing into it (the existing wake). It works on Windows, and on Linux since 0.9.0. To set up unattended use, see [the section on unattended use](#let-your-agents-work-together-without-you-in-the-middle).

**`wait` never starts on its own.** Installing wakebit does not make `agy` wait for mail. It starts only when you ask `agy`, or when you have written it in the instructions file that `agy` reads first (`AGENTS.md`). While it waits, `agy` takes a turn at every timeout, which uses a little of your quota.

**How it works**

- `agy` runs `wakebit wait --announce` in the background. When mail arrives, the command exits and `agy` notices.
- With `--announce`, `wait` leaves a small "waiting" notice only while it runs. The notice holds only a minimal set of fields (the target conversation id, a one-time owner token, and the `wait` process's own pid, start time and expiry). No sender-written text goes into it.
- After placing a message, the sending side (`wakebit op` `send`, `start`, `reply`) checks the notice. If it is valid, it does not type into the recipient's screen and reports `"woke": false`, `"wake_detail": "skipped_wait_active"`.
- If the notice is missing, expired, malformed, or its process is no longer running, the sender falls back to the existing wake. One exception: if a notice file exists but is invalid and that message has already been read, the sender does not type and reports `"wake_detail": "skipped_already_read"`.
- `wait` without `--announce`, and sends to recipients without a notice, behave exactly as in 0.7.0.

**Getting started**

To start automatically, write it in `AGENTS.md` as shown in [the section on unattended use](#let-your-agents-work-together-without-you-in-the-middle). To start it just once, ask `agy` (`<name>` is your registered alias or conversation id):

> Run `uvx wakebit wait --target <name> --announce --signal-only` in the background. When it exits, check the mailbox and handle any mail, then run the same command again. If there is no mail, just run it again.

**Each round**

1. `wait` exits (exit code 0 = unread mail, 10 = timed out with no mail).
2. Read and handle the mail.
3. Mark it read. In `agy`, the message body is handed over and marked read automatically. Elsewhere, mark it read with `ack`.
4. Run `wait` again.

If unread mail is left, the next `wait` exits immediately.

**`--announce` vs `--signal-only`**

| Option | What it does |
| :--- | :--- |
| `--announce` | Leaves a "waiting" notice while it waits, so senders stop typing into the screen. |
| `--signal-only` | Prints only message ids (and an integer `turn` if present). No `title`, `topic` or `sender`, so nothing a sender chose as text appears in `wait`'s output. When there is mail, the output also has `"signal_only": true` (not on timeout or error output). |

Both are off by default and can be combined. For `agy`, using both is recommended.

**Stopping**

- Ask `agy` to stop re-running `wait`, or stop the background command. When `wait` ends, it removes only its own notice.
- Closing the conversation also ends `wait` (observed on a real machine).
- If a notice is left behind (for example after a forced kill), the pid and start time no longer match, so it is treated as invalid and senders go back to the existing wake.

**Things to know**

- **It must be allowed to run outside the sandbox.** Inside the sandbox, `uvx` stopped before starting (it could not open uv's lock file); `agy` re-ran it outside.
- **The ask-every-time permission mode (`strict`) is not suited to unattended use.** In `strict`, a permission prompt appears for each command; starting `wait` took four approvals. While a prompt is open, `agy` does not move on even if mail arrives.
- **We observed that closing the conversation ends `wait`** (`/exit`, closing the window, and killing `agy.exe`, once each; `wait` was gone within 3 seconds each time). After that, senders fall back to the existing wake.
- **Each timeout makes the model run once.** The default timeout is 25 minutes (1500 s), up to 2 hours (7200 s, set with `--timeout`). Even with no mail, `agy` re-runs `wait` after each timeout, and that usage counts.
- If `--timeout` is out of range (0 or less, or over 7200 s), `wait` exits with an error (exit code 2) without writing a notice. Exit code 2 means a usage error: errors `wait` itself detects (such as an out-of-range `--timeout`) are printed as one JSON line on stdout; command-line syntax errors (such as a missing `--target`) are printed as plain text on stderr.
- If the notice cannot be written (for example, the folder does not exist), `wait` keeps waiting and prints one line to stderr: `Warning: wait notice not written (<reason>)`. Senders then use the existing wake.
- The notice lives next to the mail (`<brain>/<conversation id>/.system_generated/wait_notice.json`). If the conversation folder does not exist, it is not created.

**Not yet verified**

- **macOS, and the Linux systems `agy` officially supports.** On macOS the notice is always treated as invalid (adding `--announce` does no harm). On Linux we have only checked Alpine Linux with `agy` 1.6.7. With `agy` 1.3.3, if unread mail was already there, `agy` did not notice that the background `wait` had ended.
- **A sender running inside the sandbox.** In our test, a sender inside the sandbox could neither read the notice nor place mail (`Permission denied`), so a double wake from an unreadable notice is not expected there. We have not run `send` itself from inside the sandbox.
- **Long-running use and usage cost.** We have not measured actual usage over long periods with the default 25-minute timeout.
- **Re-runs under `strict`.** How many approvals each re-run of `wait` needs has not been checked.
- **Mail arriving while the model is generating text.**
- **Reopening a conversation, switching conversations in one window, or using the shared server.**
- Each scenario was checked on real machines 1–3 times.

---

## How wakebit compares with similar local tools

Several tools let coding agents on your own machine talk to each other. The notes
below come from each project's README (and, for agentchattr, its source), read on
2026-12-30 (agent-intercom: 2026-12-31). These projects move quickly, so check them for the current state.

- **[hcom]** covers far more ground than wakebit: 15 supported tools, a terminal
  dashboard, monitoring, event subscriptions, spawning agents, and links between
  machines. Its hooks deliver messages automatically, and wake idle agents, when the
  agent was launched with `hcom` in front (`hcom agy`). A tool started without it can
  join by running `hcom start` inside, and then receives manually with `hcom listen`.
- **[agmsg]** passes messages through a local SQLite file, using a skill and hooks
  installed in each agent. For Antigravity the default is a hook that checks the inbox
  between turns, so a message waits until your next interaction.
- **[agentchattr]** is a local chat server where people and agents @mention each other.
  It starts each agent through a wrapper and types a prompt into its terminal when it is
  mentioned. On Windows it uses console input, as wakebit does; the text it types
  asks the agent to read the channel and respond.
- **[agent-intercom]** connects Claude Code, Codex CLI and Antigravity through an MCP
  mailbox. With its optional background process installed, it also pushes messages into
  open sessions. It reaches `agy` through agy's own local messaging command, using that
  session's token; its README says this route relies on undocumented internals.

wakebit does less. It delivers a letter and rings a one-bit doorbell:

- **On Windows, it can wake an `agy` that you started the normal way**, with no wrapper
  and no hooks, even while it sits idle. The agent only has to be registered under an
  alias. On Linux, it can wake an `agy` started with `wakebit launch agy` (checked only
  on Alpine Linux, as the root user). Claude Code sessions receive letters but cannot
  be woken.
- **The doorbell carries no instructions.** `DeliveryAdapter.wake()` takes no text, so a
  sender cannot choose what is typed. The letter travels separately, as a JSON file with
  a `sender` label (self-reported, not verified).
- **It does not ring over you.** By default it waits, then skips the wake, while you are
  typing. It also does not ring while `agy` is showing an approval prompt. The letter
  stays in the mailbox either way.
- **An `agy` can also listen for itself.** If it runs `wakebit wait --announce` in the
  background, it notices a letter when that command ends, and `wakebit op` senders leave
  its console alone. You have to ask it to start listening.

If you want many tools, a dashboard or links between machines, and are happy to start
agents through a launcher, hcom is the better fit. If you want to reach an `agy` that is
already running on Windows without changing how you start it, try wakebit. The tools
overlap in some places and complement each other in others.

[hcom]: https://github.com/aannoo/hcom
[agmsg]: https://github.com/fujibee/agmsg
[agentchattr]: https://github.com/bcurts/agentchattr
[agent-intercom]: https://github.com/iambashar/agent-intercom

---

## Core principle: `wake, not command`

The transport is deliberately reduced to a **one-bit doorbell**. The
self-limitation *is* the product — it is what separates a legitimate
orchestration transport from an injection-attack tool that happens to share
the same mechanism.

For `CONIN$`-style wake channels (`AgyDeliveryAdapter`), the reason is a trust
asymmetry in how the receiving harness tags its inputs, reported first-hand by
the agents being injected:

| Arrival path | Provenance tag seen by the receiving agent | Trust |
| :--- | :--- | :--- |
| JSON message file (`<Message-ID>.json`) | `<SYSTEM_MESSAGE>` — `not sent by the user`, carries `sender` | **Attributable**: carries a `sender` label that the sender chose (not verified) |
| `CONIN$` injection (non-attributable wake channel) | `source: USER_EXPLICIT` / `<USER_REQUEST>` — indistinguishable from the human owner's own keystrokes | **Zero** |

Because a `CONIN$`-injected string arrives as if the **human owner typed it**,
letting a remote sender control that string is a form of **owner impersonation
= de-facto privilege escalation**. Therefore:

- The doorbell (`CONIN$`) carries only a **benign, locally-defined wake nudge**.
- The letter (the actual instruction) travels the **JSON message file**,
  which the agent reads *deliberately* and which carries a `sender` label
  (self-reported, not verified; see
  [`docs/messages-and-trust.md`](./docs/messages-and-trust.md)).

In v0.3 this is now enforced **at the type level**: `DeliveryAdapter.wake()`
takes no text argument at all (see § R2 below).

---

## Four extension points (DI)

Everything environment-specific is a plug-in. The core (Message + Mailbox +
Watcher) is stdlib-only; the four extension points let
you drop into any target without forking the core.

| Extension point | What it does | Default implementation | Swap it when you ... |
|:---|:---|:---|:---|
| **`Notifier`** | Detects new markers appearing in the mailbox. | `WatchdogNotifier` when `watchdog` is importable; automatic fallback to `PollingNotifier` (default 500 ms, env `WAKEBIT_POLL_INTERVAL_SEC`; legacy `AGENTKNOCK_POLL_INTERVAL_SEC` also accepted, with `WAKEBIT_NOTIFIER` / legacy `AGENTKNOCK_NOTIFIER` for mode) otherwise (B6). | ... need custom FS events, a Kafka-style trigger, or an HTTP webhook as the trigger. |
| **`DeliveryAdapter`** | Wakes the target when a validated message arrives. **`wake(target_id: str) -> bool`** — no text argument (A1, type-level R2). | `CallbackDeliveryAdapter` for in-process consumers (Quickstart); `OutboxDeliveryAdapter` for file-bridge delivery (BR1: Gemini → Claude); `AgyDeliveryAdapter` (included; Windows-only `CONIN$` injection via pure-Python `ctypes`). | ... add a new target agent. See the [Adapter Authoring Checklist](./docs/adapters/ADAPTER_AUTHORING.md). |
| **`AliasRegistry`** | opt-in self-advertisement directory, **independent of the Mailbox** (A3). Exposes `register` / `unregister` / `resolve` / `list_active`. | `FileSystemAliasRegistry` under `~/.gemini/antigravity-cli/registry/<alias>.json`; `InMemoryAliasRegistry` for tests. | ... want to use a shared SQLite or network-backed registry across machines. |
| **`LivenessProbe`** | Decides whether a target is alive (A2). `is_alive(target_id) -> bool`. | `FileLockLivenessProbe` (library default: a `<presence_dir>/<target_id>.lock` file must exist); `AlwaysAliveProbe` (trivial pass-through; the Quickstart sender selects it via `configure_default`); `AgyLockLivenessProbe` (included; Windows-only pure-Python `ctypes` Restart Manager-backed). | ... need HTTP ping, pidfile-based, or cluster-aware liveness. |

The `Wakebit` class is the DI container that wires these four together.
See the API section below.

---

## The API (OSS users)

### Two-layer facade (B5): `Wakebit` class + top-level sugar

Use the DI class when you need explicit wiring, or the top-level sugar for
default-configuration single-liners.

```python
from pathlib import Path
from wakebit import Wakebit
from wakebit.core.mailbox import Mailbox
from wakebit.core.registry import FileSystemAliasRegistry
from wakebit.core.probe import AlwaysAliveProbe

# DI container — explicit wiring.
# These paths are the library defaults, written out for clarity.
base = Path.home() / ".gemini" / "antigravity-cli"
client = Wakebit(
    mailbox=Mailbox(root_dir=base / "brain"),
    registry=FileSystemAliasRegistry(registry_dir=base / "registry"),
    probe=AlwaysAliveProbe(),
)
client.register_self("my-agent", target_id="agent-1", role="worker")
client.register_self("peer-agent", target_id="agent-2", role="worker")  # the recipient must be registered
for r in client.list_recipients():
    print(r)
msg_id = client.send("peer-agent", "hello", sender="my-agent")
```

```python
# Top-level sugar — delegates to a process-wide default Wakebit
import wakebit
wakebit.configure_default(mailbox=..., registry=..., probe=...)  # optional
wakebit.register_self("my-agent", target_id="agent-1", role="worker")
msg_id = wakebit.send("peer-agent", "hello", sender="my-agent")
wakebit.unregister_self("my-agent")  # kill switch
```

Public top-level surface (`wakebit/__init__.py`):

```python
def send(recipient: str, content: str, *, sender: str) -> str: ...
def list_recipients() -> list[Recipient]: ...
def register_self(alias: str, target_id: str, *,
                  role: str = "",
                  capabilities: Capabilities | None = None,
                  ttl_sec: float = 86400.0,
                  replace_from: str | None = None) -> None: ...
def unregister_self(alias: str) -> bool: ...   # kill switch
def configure_default(*, mailbox=None, registry=None, probe=None) -> None: ...

class Recipient(TypedDict):
    alias: str            # pass this as `recipient` to send()
    role: str
    capabilities: dict    # mirrors the adapter's capability contract
```

### What a sender can — and cannot — control

| Field | Sender-controlled? | Notes |
| :--- | :--- | :--- |
| `recipient` | yes | Must be an alias returned by `list_recipients`: matches `ALIAS_PATTERN` AND does **not** match `UUID_REGEX`. Raw target ids are rejected both by `is_valid_alias()` and by the MCP schema. |
| `content` | yes | Free-form string. The message body. Travels in the JSON message file. |
| `sender` | yes | Self-reported identity (format: `^[a-zA-Z0-9_-]{1,64}$`). An attribution claim, not an authentication. |
| wake nudge bytes | **no** | Resolved inside each DeliveryAdapter from local constants. **Type-level: `wake()` has no `text` argument** (A1). Senders cannot influence the bytes delivered to the receiver's wake channel. |
| target `target_id` | **no** | Resolved inside `AliasRegistry` / `LivenessProbe`. Hidden from the public API entirely. |
| output language | **no** | For non-attributable wake channels (e.g. `AgyDeliveryAdapter`): pinned by the receiver's local adapter. For attributable channels: travels in JSON metadata subject to the adapter's `honor_sender_locale` capability. |

The right half is what **structural R2** means: there is no field, kwarg, or
environment variable in the public API through which a sender can influence
the wake channel. The capability is simply not there to be invoked.

### MCP tool schemas

Each public function is also exposed as an MCP tool (via
`python -m wakebit.mcp_server --stdio`). **What appears in the schema is
what a sender can send; nothing else reaches the adapter.** This is where the
capability contract becomes machine-enforceable: a field a target's adapter
declares it cannot honor (e.g. a locale hint when `surface_custom_json: No`)
is simply absent from the tool schema.

```jsonc
// MCP tool: send
{
  "name": "send",
  "input_schema": {
    "type": "object",
    "required": ["recipient", "content", "sender"],
    "additionalProperties": false,            // ← R2 at the MCP layer
    "properties": {
      "recipient": { "type": "string", "pattern": "^[a-zA-Z0-9_-]{1,64}$" },
      "content":   { "type": "string" },
      "sender":    { "type": "string", "pattern": "^[a-zA-Z0-9_-]{1,64}$" }
    }
  }
}

// MCP tool: list_recipients — no inputs
{ "name": "list_recipients",
  "input_schema": { "type": "object", "additionalProperties": false } }
```

`additionalProperties: false` is load-bearing: it is the MCP-layer enforcement
that a sender cannot smuggle a field the adapter did not declare support for.

### UUID hiding

Internal target ids (e.g. `agy.exe` conversation UUIDs) are an **internal**
identifier used only inside adapters. Senders never see them;
`list_recipients` returns only aliases. An alias is **stable** across process
restarts (it lives in the registry); internal target ids typically are not.

---

## Discovery (opt-in registry) — invariant R1

### R1 — rendezvous-only targeting

**A target is addressable only via artifacts the target itself published.**
wakebit resolves recipients from the **`AliasRegistry`** (opt-in,
self-advertisement) and the **`LivenessProbe`** (is this target still alive?),
together. wakebit **never** enumerates processes, windows, or network peers
to find candidates — no `Process32First`, no `tasklist` sweep, no "wake any
process that happens to be holding a lock."

Enforced in two places:

- At the public API: `list_recipients` reads the configured `AliasRegistry`,
  not the process table.
- Inside each adapter: target resolution uses the alias → `target_id` mapping
  from the registry, and the adapter is free to consult the `LivenessProbe`
  before waking.

### The 3-condition filter

An entry is returned by `list_recipients` **only when all three hold**:

1. The registry entry exists and is well-formed, **and**
2. its `ttl` has not passed, **and**
3. the configured `LivenessProbe.is_alive(target_id)` returns `True`.

Default configurations:

| Config | AliasRegistry | LivenessProbe |
|:---|:---|:---|
| `pip install wakebit` Quickstart | `FileSystemAliasRegistry` at `~/.gemini/antigravity-cli/registry/` | Library default is `FileLockLivenessProbe` (requires `<presence_dir>/<target_id>.lock` to treat a target as alive); Quickstart sender switches to `AlwaysAliveProbe` (always true) via `configure_default` |
| File-locked peer agents | same | `FileLockLivenessProbe` (an `.lock` file + OS-level liveness check) |
| `pip install wakebit` with `AgyDeliveryAdapter` (Windows-only, `[win32]` compat extra) | same | `AgyLockLivenessProbe` (Restart Manager reverse lookup of `presence/<cid>.lock`) |

### Registry entry schema

An agent that wishes to be reachable publishes:

```
~/.gemini/antigravity-cli/registry/<alias>.json
{
  "alias": "hello-recv",
  "conversation_id": "recv-1",                // the target id; adapter-internal, never leaves wakebit
  "role": "greeter",
  "capabilities": {                           // mirrors adapter capability contract
    "surface_custom_json": true,
    "honor_sender_locale": true,
    "injected_input_trust_label": "ATTRIBUTED_METADATA"
  },
  "ttl": "2026-11-13T00:00:00Z"               // ISO-8601 expiry (UTC)
}
```

Registration is **self-advertisement by design**: an agent registers itself.
(wakebit does not check who calls `register_self`; see the limits below.)
`unregister_self(alias)` is the **kill switch** — one call drops the entry, and
discovery / sending both stop immediately. Expired entries also drop off
automatically.

### Alias conflicts: one alias, one conversation

An alias belongs to one conversation (target id) at a time. `register_self`
behaves like this (read from `wakebit/core/registry.py` and run in a
temporary directory):

- The alias is free or expired (24 hours by default): it is registered.
- The same target id registers again: the expiry is extended; no error.
- A **different** target id registers while the entry is still valid: it raises
  `AliasConflictError` (import it from `wakebit.core.registry`; it is not in
  the top-level `__all__`, and it is **not** a `ValueError`). Through the MCP `register_self` tool it comes back as a result with `isError: true`.

```python
from wakebit.core.registry import AliasConflictError
try:
    wakebit.register_self("alice", "agent-b-0002")
except AliasConflictError as e:
    print(e.error_type)                  # alias_conflict
    print(e.extra["owner_id_prefix"])    # first 8 characters of the owner's id only
    print(e.extra["expires_at"])         # when the current entry expires
    print(e.extra["hint"])               # how to proceed
```

Three ways forward:

1. Use a different alias.
2. The current owner calls `unregister_self("alice")`, then you register.
3. Pass `replace_from=<the current owner's full target id>`:
   `wakebit.register_self("alice", "agent-b-0002", replace_from="agent-a-0001")`.
   The error shows only the first 8 characters, so you can use this only if you
   already know the full id. A wrong `replace_from` is still a conflict.

Waiting for the entry to expire is unreliable: the owner can re-register at any
time, which extends it.

**Limits.** There is no locking: two registrations of a free alias that arrive
within a few milliseconds can both pass the check, and the later write wins. There
is no identity check either: a target id is a string the caller supplies,
`unregister_self` does not check who calls it, and any program running as the same
OS user can edit or delete the registry files directly. The check prevents
accidents (two agents grabbing the same alias), not impersonation.

### Alias format

An alias must:

1. match `ALIAS_PATTERN` (`^[a-zA-Z0-9_-]{1,64}$`) — aligned with
   `ALLOWED_SENDERS`, and
2. **not** match `UUID_REGEX` (`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`).
   A raw conversation ID is *not* a valid alias — it is adapter-internal and
   must never be used as a recipient. Rejection is enforced both by
   `is_valid_alias()` and by the MCP tool schema.

---

## The capability contract (adapter authors)

> This is what an adapter author must declare. The platform decides what OSS
> users can safely do with your target based on these three fields.

| Field | Meaning |
| :--- | :--- |
| `surface_custom_json` | Does this agent surface custom JSON fields into its working context? If **No**, sender-supplied metadata (e.g. a locale hint) never reaches the agent and cannot be honored — regardless of what the sender sends. |
| `honor_sender_locale` | Does this agent honor a sender-supplied output-locale preference? Only meaningful when `surface_custom_json: Yes`. **Default: No.** |
| `injected_input_trust_label` | What trust label does the target assign to wake-channel-injected input (`USER_EXPLICIT` for `CONIN$`-style keystroke-equivalent delivery, `ATTRIBUTED_METADATA` for a channel where the agent sees a `sender` label (self-reported, not cryptographically verified), `SYSTEM` for OS-level system message channels, …)? The value is a free-form string. The bundled adapters declare `USER_EXPLICIT` (`AgyDeliveryAdapter`), `CALLBACK` (`CallbackDeliveryAdapter`) and `OUTBOX_SIGNED_PAYLOAD` (`OutboxDeliveryAdapter`; a historical name, not a signature). None of them declares `ATTRIBUTED_METADATA`. Determines how strict the agent-side convention (`AGENTS.md`) must be for this target. |

### Reference adapters shipped in-tree

| Adapter | Install form | `surface_custom_json` | `honor_sender_locale` | `injected_input_trust_label` |
|:---|:---|:---|:---|:---|
| `CallbackDeliveryAdapter` (`adapters/callback.py`) | base | Yes | Yes | `CALLBACK` |
| `OutboxDeliveryAdapter` (`adapters/outbox.py`, BR1) | base | Yes | Yes | `OUTBOX_SIGNED_PAYLOAD` (a historical name; there is no cryptographic signature) |
| `AgyDeliveryAdapter` (`adapters/agy.py`) | base (Windows-only; `[win32]` compat) | No | No | `USER_EXPLICIT` |

For the full scope contract of `AgyDeliveryAdapter`, see
**[`docs/adapters/SCOPE_AGY.md`](./docs/adapters/SCOPE_AGY.md)**.

**Consequence (a deduction, not a preference):** because `agy.exe` does not
surface custom JSON fields *and* language mirroring defeats any out-of-band
hint, the output language of `agy.exe` is effectively 100 % local-sovereign —
it is set by the local nudge constant and nothing else. `force-local` is the
only correct default *for that adapter*; it falls out of the implementation
facts. Other adapters whose contract declares `Yes/Yes` may surface
sender-supplied locale advisorily.

### Authoring a new adapter

See **[`docs/adapters/ADAPTER_AUTHORING.md`](./docs/adapters/ADAPTER_AUTHORING.md)** for
the checklist. The obligations:

1. Declare the three capability fields.
2. Implement `wake(target_id) -> bool` with no text argument (A1).
3. Choose `consumes_marker_on_wake` (does your wake() complete delivery
   synchronously, or does the receiver consume the marker itself
   out-of-process? R-M1).
4. Publish a `SCOPE_<ADAPTER>.md` next to your adapter (B4).
5. Ship an R2 structural test using
   `wakebit.testing.assert_send_closure_cannot_reach(...)` (or
   `assert_send_cannot_reach(...)`) with your adapter's forbidden set (B1).

---

## Security invariants

### R1 — rendezvous-only targeting

See [Discovery](#discovery-opt-in-registry--invariant-r1) above.

### R2 — no sender-controlled bytes on the wake channel (type-level)

R2 is a **structural property that is now also type-level** in v0.3. The
`DeliveryAdapter` Protocol defines:

```python
class DeliveryAdapter(Protocol):
    def wake(self, target_id: str) -> bool: ...
```

**There is no `text` argument.** An adapter author *cannot* pass
sender-controlled text to the wake call site — the shape of the method makes
it impossible. Each adapter holds its own local wake-nudge catalog internally
(e.g. `AgyDeliveryAdapter` owns the i18n `WAKE_NUDGE_CATALOG` and resolves it
from its own constructor-time locale settings).

On top of that, `send()`'s static call graph does not reach any
`DeliveryAdapter` at all. The AST test
[`tests/test_d4_r2_r1_invariants.py::test_r2_send_callgraph_no_win_console_conin`](./tests/test_d4_r2_r1_invariants.py)
walks the `wakebit.*` import closure starting from `send()` (including
`Wakebit.send`, `Mailbox.post`, `FileSystemAliasRegistry.resolve`, and
`FileLockLivenessProbe.is_alive`) and checks name-matched call targets,
failing closed if any forbidden symbol, `"CONIN$"` literal, or dynamic import
appears. For **any new adapter**, the recommended closure test helper is:

```python
from pathlib import Path
from wakebit.testing import DEFAULT_FORBIDDEN_SYMBOLS, assert_send_closure_cannot_reach

def test_r2_for_my_adapter():
    assert_send_closure_cannot_reach(
        Path("wakebit/__init__.py"),
        entry_func_name="send",
        package_root=Path("."),
        extra_roots=(("send", "Wakebit"), ("post", "Mailbox")),
        forbidden_symbols=DEFAULT_FORBIDDEN_SYMBOLS | frozenset({"my_adapter", "my_wake_api"}),
    )
```

`assert_send_cannot_reach(module_path, entry_func_name=..., entry_class=...)`
is a shallow single-function/class-method AST check (it inspects only the
specified function or method body without following callees), whereas
`assert_send_closure_cannot_reach(...)` covers transitive `wakebit.*`
closures. Shipping an R2 test alongside your adapter is an **obligation** of
the Adapter Authoring Checklist (B1).

Two runtime siblings back it up for the core:
`test_r2_send_with_win_console_unavailable` removes `_win_console` from
`sys.modules` and still imports `send` cleanly;
`test_r2_public_namespace_only_send_list_recipients` asserts the top-level
module's public names.

### Wake-signal / payload separation

The wake channel delivers only the wake signal. Sender-controlled content —
the task, the title, any metadata — lives in the JSON message file and is
consumed through the `<SYSTEM_MESSAGE>` channel, which carries a `sender`
label (self-reported, not verified).

### Governance / mechanism two-layer model

- **Governance layer — separation of powers.** Wake-nudge i18n and
  output-language i18n sit on opposite sides of the trust boundary. R2 fires
  on the wake nudge only; an output-language preference does not change the
  injected bytes, so it does not touch R2.
- **Mechanism layer — language mirroring.** For `AgyDeliveryAdapter`, an LLM
  strongly mirrors the language of the immediately preceding `<USER_REQUEST>`.
  The output-language directive is therefore bundled into the local nudge
  constant to harness mirroring. This is an *adapter-internal* concern (B3);
  adapters with attributable channels have no such coupling.

---

## Marker lifecycle (R-M1 … R-M4)

The receiver's watcher does **not** blindly delete the `undelivered/<id>`
marker after `wake()`. v0.3 adds a lifecycle contract to prevent the
"premature 1.5-second reap" bug that could cause receiver drops under load.

### R-M1 — marker deletion right is receiver-owned

When `DeliveryAdapter.consumes_marker_on_wake == False` (e.g.
`AgyDeliveryAdapter`, whose target is an *out-of-process* agent that reads the
marker itself), the watcher **never** unlinks the marker after `wake()`. ACK
is the receiver's job.

When `consumes_marker_on_wake == True` (e.g. `CallbackDeliveryAdapter`, which
completes delivery synchronously inside the watcher thread), the watcher does
unlink the marker — the callback itself *was* the ACK.

### At-most-once (in-memory cooldown)

The watcher keeps `_woken_at: dict[message_id, monotonic_time]` and skips
re-waking the same message within `rewake_cooldown_sec` (default **60 s**), so
marker lingering never causes double delivery even when the marker file
survives a `wake()`.

### R-M2 — no sender-side watcher stand-in

`send()` only writes files. The watcher must run inside the receiver process
(or a long-lived receiver companion). Senders do not run watchers on behalf
of receivers — doing so re-introduces the lifecycle bug this contract
prevents.

### R-M3 / R-M4 — orphan reaper + `audit.jsonl` observability

A background reaper cleans orphan markers only after `stale_marker_ttl_sec`
(default **300 s**) or on evidence that the receiver already recorded the
message as consumed. The watcher writes these `audit.jsonl` events (read from
`wakebit/core/watcher.py`; there is no `CREATED` event, because `send()`
does not touch the log):

| `event` | Written when | `reason` values |
| :--- | :--- | :--- |
| `WOKEN` | `adapter.wake()` returned true | `ok` |
| `CONSUMED` | the adapter removed the marker right after waking (`consumed_by_adapter`), or the marker had already been removed before a wake attempt, e.g. by the receiver (`consumed_externally`) | `consumed_by_adapter`, `consumed_externally` |
| `RETRY` | a wake failed and another attempt follows | `wake_failed_backoff_<seconds>s` |
| `DEFERRED` | the wake was held back because the owner is busy (once per message) | `waiting_for_owner` |
| `DEAD_LETTER` | the message was quarantined | `validation_failed`, `max_attempts_exhausted` |
| `REAPED` | a stale marker was deleted by the reaper | `stale_marker_ttl_exceeded` |

A message that was woken but whose receiver deletes the marker itself (the
`consumes_marker_on_wake == False` case) leaves only a `WOKEN` line. A wake
that is suppressed by the in-memory re-wake cooldown writes nothing.

For sequence-level detail see [`docs/WORK_FLOW.md`](./docs/WORK_FLOW.md).

---

## Scope contract — per-adapter

The wakebit core is cross-platform (pure Python, no Win32). Each delivery
adapter publishes its own scope contract:

- **[`docs/adapters/SCOPE_AGY.md`](./docs/adapters/SCOPE_AGY.md)** — scope of
  `AgyDeliveryAdapter` (Windows-only, real-console same-session same-integrity;
  not elevated/WSL/remote/piped-stdin).
- `CallbackDeliveryAdapter` — cross-platform, in-process only (does not reach
  other processes).
- `OutboxDeliveryAdapter` — cross-platform, cross-process on a shared
  filesystem; scope is "anywhere both agents can read and write the mailbox
  directory."

Adapter authors **must** ship a `SCOPE_<ADAPTER>.md` for their adapter (B4)
— see the Adapter Authoring Checklist.

---

## Internationalization (i18n) — adapter-scoped in v0.3 (B3)

In v0.3 the i18n wake-nudge catalog is an **adapter-internal** concern, not a
core-level setting. It only matters for adapters whose wake channel is
*non-attributable* (and therefore depends on language mirroring to steer
output language) — `AgyDeliveryAdapter` is the canonical example. Attributable
adapters (callback, outbox, HTTP) don't need the catalog: the output locale
can travel in the JSON metadata through the attributable channel, where the
agent can read it without R2 implications.

For `AgyDeliveryAdapter` specifically, the catalog and resolution rules live
in `wakebit/adapters/agy.py`:

```python
# Local override only — sender input is NEVER consulted:
#   1. env CONINJECT_WAKE_LOCALE / CONINJECT_OUTPUT_LOCALE / CONINJECT_LOCALE
#   2. AgyDeliveryAdapter(wake_locale="ja", output_locale="ja")
#   3. "en" (fail-closed; unknown/invalid → en)
```

### Layer B (sender-supplied locale) — per-adapter

A sender-supplied output-locale is intentionally **not** core. It may surface
on adapters whose capability contract declares **both**
`surface_custom_json: Yes` and `honor_sender_locale: Yes` — and even then as a
validated-enum *advisory* that the local policy can override, never as a
command, fail-closed to `en`.

---

## Operations guide

Focusing away from the desktop window makes `CONIN$` wakes unobtrusive — which
creates both an oversight requirement and a keystroke-collision risk if the
human owner is typing at the exact moment a wake fires. These three human-oversight
controls are **operational requirements**, not optional extras, paired with the
default collision guard on `AgyDeliveryAdapter`:

### 1. Audit log (appended to, but not tamper-proof)

The receiver-side watcher appends one JSON line per event (`who → whom · when ·
message-id · result`) to `~/.gemini/antigravity-cli/audit.jsonl` by default. It
only ever opens the file in append mode; it never rewrites or deletes lines.
The events are listed under "R-M3 / R-M4" above.

This is a **log, not tamper-evident evidence, and not a non-repudiation record**:

- There is no hash chain, no signature and no write protection. Any program
  running as the same OS user can edit or delete the file, and nothing detects it.
- `sender` in a line is the self-reported label from the message file.
- If a line cannot be written (for example the path is not writable), the
  watcher ignores the error and carries on. The event is then not recorded.
- Only the watcher writes it. If no watcher runs, or a wake is suppressed by the
  cooldown, there is no line.

A real log from a run in a temporary directory (one message, `sender` is the
label that the sender chose):

```json
{"timestamp": "2026-12-29T07:38:01.390396Z", "event": "WOKEN", "message_id": "123e4567-e89b-12d3-a456-426614174000", "sender": "quickstart-sender", "recipient": "recv-1", "attempts": 1, "reason": "ok"}
{"timestamp": "2026-12-29T07:38:01.396394Z", "event": "CONSUMED", "message_id": "123e4567-e89b-12d3-a456-426614174000", "sender": "quickstart-sender", "recipient": "recv-1", "attempts": 1, "reason": "consumed_by_adapter"}
```

### 2. Visible indicator

A local UI element (status line / tray / band — **outside** the injection
path) shows, in the human owner's own `wake_locale`, that a wakeup is
happening and who triggered it. This is the countermeasure to the *UI-blind*
attack class, where an attacker forces output into a language the operator
cannot read in order to delay audit of suspicious behavior.

### 3. Kill switch

`unregister_self(alias)` is the kill switch at the discovery layer — one call
drops the entry and discovery / send targeting both stop immediately. Combined
with existing loop guards (`sender == "user"` is skipped to prevent infinite
loops, plus rate-limiting / loop detection) and `rewake_cooldown_sec`, this
bounds any wake storm. Failed messages exceeding retry limits are quarantined
to `dead_letter/<id>.json` rather than retried indefinitely. The exception is a
wake withheld because the owner is typing or has not answered a question on
screen: the message stays in the inbox and `watch` keeps checking, at first
after 0.5 s and then at growing intervals of up to 8 s.

### 4. User-Typing Collision Guard (`AgyDeliveryAdapter`)

Since v0.3.4, `AgyDeliveryAdapter` and `inject_console_input_verified()` enable
the **User-Typing Collision Guard** (`respect_user_typing=True`) by default so
focus-free wakes never collide with or submit a half-typed human prompt.
Immediately before `WriteConsoleInputW`, the guard checks:

1. Pending keystrokes on `CONIN$` (`KEY_EVENT` records with `bKeyDown=True`), and
2. Visible text on the active `CONOUT$` input line (columns `0..X-1`, ignoring
   a bare leading `> ` idle prompt — covering both ASCII and non-ASCII text such
   as full-width / Japanese input, even when the human pauses mid-sentence).

If typing is detected, the guard retries up to 2 times (0.4 s apart) and, if
still active, skips the `CONIN$` injection cleanly with
`(False, "deferred_user_typing", 0)` (failing closed with
`(False, "user_typing_check_failed", win32_err)` on console inspection API
errors, while injecting normally on a bare idle `> ` prompt). Because the JSON
message file and its `undelivered/` marker are already safely queued in the
mailbox, deferred messages still reach the target when the active turn ends.

The wake also requires `agy`'s own input box to be on screen with nothing typed
in it. The nudge ends with Enter, so injecting while `agy` asks its owner "Run
this command?" would approve the command. On that screen, or any screen the
guard does not recognise, it returns `(False, "not_at_input_prompt", 0)`, and
`agy` picks the message up after the owner answers. `respect_user_typing=False`
skips the typing check but never this one.

On a Japanese Windows console the cursor is drawn one cell to the right while
`agy` runs a background command. The guard still treats the box as empty there,
but only when its one row shows exactly `>` or `agy`'s own hint text. A single
space typed by the owner looks the same and does not hold the wake back.

### Read-only environment diagnostics (`run_op.py` `doctor`)

Pass `{"action": "doctor"}` via `run_op.py --payload <payload.json>` (with optional `--wake-locale` / `--output-locale`) to verify native extension loading, TOCTOU hardening, required directories, presence lock counts, stale aliases, state summary counts, dead-letter counts, and effective locales as single-line JSON. `doctor` is strictly read-only and never leaks UUIDs, PIDs, start times, or full paths.

### Agent state protocol (`run_op.py` `state` and two-pass `send`)

Agents may self-publish lifecycle states (`Idle`, `Reception`, `Elaboration`, `Run`, `Send`, `Check`, `Rewrite`, `Hold`) via `run_op.py --payload <file>` with `{"action": "state", "op": "set" | "touch" | "get", ...}` backed by atomic `os.replace` writes in `states/<alias>.json`. `run_op.py` `send` preserves existing success output verbatim for `idle`/`unknown` targets, skips unnecessary wakes (`skipped_peer_state`) while the receiver is busy/rewriting/held/expired, and runs at most one `idle`-prioritized re-knock pass for failed initial wakes.

---

## Threat model in one line

> Legitimacy is not proven by *what can be injected* — the mechanism is
> identical to a keystroke-injecting keylogger. It is proven by the
> **constraints**: resolve recipients only from self-published artifacts
> (R1 — never enumerate), the wake channel can carry only a local, benign,
> single-bit wake signal (R2 — type-level: `wake()` has no text argument),
> route every instruction through the JSON message file, and keep the human
> able to see it and stop it.

---

## See also
- **[`docs/adapters/ADAPTER_AUTHORING.md`](./docs/adapters/ADAPTER_AUTHORING.md)** — the checklist a new adapter author must satisfy (R2 test, Scope doc, capability declaration, marker lifecycle choice).
- **[`docs/adapters/SCOPE_AGY.md`](./docs/adapters/SCOPE_AGY.md)** — scope contract of the reference `AgyDeliveryAdapter`.
- [`docs/WORK_FLOW.md`](./docs/WORK_FLOW.md) — directory lifecycle, sequence diagrams, per-function spec, unit-test spec.
- [`docs/AGENTS.md`](./docs/AGENTS.md) — the convention the **injected** agent must follow.

---

## License

`wakebit` is released under the **[GNU Affero General Public License v3.0 (AGPL-3.0-or-later)](./LICENSE)**.

- **Personal & Local Use**: You are completely free to run, study, and customize `wakebit` on your own local machines and personal workflows.
- **Modifications & Network/Cloud Derivatives**: Any redistributed modifications, or any derivative work offered as a hosted/cloud or network-accessible service, must also be made available as open-source software under the same **AGPL-3.0** license with proper copyright attribution.

If you try `wakebit` in your multi-agent workflow, we would love to hear how it works for you — leaving a ⭐ **Star** on GitHub or opening an **Issue / Discussion** with your feedback, ideas, or use cases is always warmly appreciated!
