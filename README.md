# claude-code-auto-compact

Fire Claude Code's `/compact` automatically, from the background, with no focus
stealing. Runs on macOS and Linux (tmux) and on native Windows
([psmux](https://github.com/marlocarlo/psmux)).

`/compact` summarizes a long conversation — but it's manual. You have to notice
the window filling and type it yourself. This project lets **Claude decide when
to compact** (at a token ceiling, or when a context sensor says the window is
filling) and submits `/compact <summary>` into its own session. Claude writes the
summary, so the post-compact session keeps exactly the state that matters.

Two pieces, both shipped here:

1. **`auto-compact.sh`** (macOS/Linux) / **`auto-compact.py`** (Windows) — submits `/compact <summary>` (+ optional follow-up
   prompt) into the running session, driven by a behavioral rule that tells
   Claude when to call it.
2. **`context-sensor.py`** — a hook that measures live token usage and injects a
   `<context-usage>` reminder when it crosses a threshold, so Claude knows *when*
   to compact (or, as a subagent, to hand off).

Install it as a **plugin** (one command, auto-wires the hooks and rule) or
**manually** (symlink scripts + edit your config). Both are below.

## How delivery works

Submitting a slash command into a TUI from the outside is the hard part. The
script runs inside tmux and writes `/compact` straight to the pane's PTY via
`tmux send-keys` — no window focus, no synthetic keystrokes, no race with you
typing elsewhere. Works under any terminal (iTerm2, Ghostty, WezTerm, kitty,
Terminal.app, …).

Not in tmux → no-ops silently. Safe to call unconditionally.

On Windows, psmux plays the role of tmux. It has a tmux-compatible CLI
(`send-keys`, `capture-pane`) and sets `$TMUX` / `$TMUX_PANE` in its panes.
`auto-compact.py` drives it from Python, because Git Bash rewrites the
`/compact` argument into a Windows path (`C:/Program Files/Git/compact`) when
it calls a native `.exe`.

## Requirements

- Claude Code and Python 3.8+ (for the hooks).
- **macOS / Linux:** `tmux`, bash, coreutils.
- **Windows 10/11 (native):** [psmux](https://github.com/marlocarlo/psmux) 3.x.
  Tested with psmux 3.4.0 and Python 3.14. The hooks need a POSIX `sh`, which
  Git for Windows provides (Claude Code on Windows already uses it).

---

## Step 1 (Windows): run Claude Code inside psmux

Install psmux, then open a **new** terminal so the updated `PATH` loads:

```powershell
winget install marlocarlo.psmux
```

Start a psmux session and run Claude Code in it:

```powershell
psmux new-session -s cc
claude
```

Check that the pane is detected (run inside the psmux pane):

```powershell
$env:TMUX; $env:TMUX_PANE
```

Both must print a value. If they are empty, `auto-compact.py` skips with a
notice. Then continue at Step 2.

## Step 1 (macOS / Linux): run Claude Code inside tmux

Both install paths require Claude Code to run inside tmux so `$TMUX_PANE` is set.

Install tmux:

```bash
brew install tmux          # macOS
sudo apt install tmux      # Debian / Ubuntu
sudo dnf install tmux      # Fedora / RHEL
sudo pacman -S tmux        # Arch
```

Make every Claude Code shell run in its own tmux session. Add to the **top** of
`~/.zshrc` (or `~/.bashrc`):

```zsh
if [[ $- == *i* && -z "$TMUX" && -z "$NO_TMUX" ]] && command -v tmux >/dev/null 2>&1; then
  exec tmux new-session -A -s "cc-$$"
fi
```

Each new tab gets its own session (`cc-<shell-pid>`); bypass with `NO_TMUX=1 zsh`.
Optional `~/.tmux.conf`: `set -g mouse on`, `set -g history-limit 100000`,
`set -s escape-time 10`, `set -g focus-events on`.

### Terminal notes

tmux is a standalone program — it runs identically inside any terminal emulator,
and the snippet above works everywhere. The only per-terminal difference is
native tmux integration:

| Terminal | Notes |
|---|---|
| **iTerm2** | Optional native control mode: `exec tmux -CC new-session -A -s "cc-$$"` renders tmux windows as real iTerm2 tabs. `send-keys` still works, so auto-compact is unaffected. The plain snippet is also fine. |
| **Ghostty / Alacritty / GNOME Terminal / Konsole** | Use the snippet as-is. |
| **kitty / WezTerm** | Use the snippet. Their built-in windowing/multiplexers are *not* tmux and don't set `$TMUX`, so you still need real tmux. |

The requirement is always the same: Claude Code must run inside a real tmux
session. A terminal's own tabs/splits don't count.

---

## Step 2, Option A: install as a plugin (recommended)

The plugin bundles both scripts, registers the hooks for you, and injects the
behavioral rule each session — no symlinks, no `settings.json` edits, no pasting
into `CLAUDE.md`.

```text
/plugin marketplace add sitien173/claude-code-auto-compact
/plugin install claude-code-auto-compact@sitien173
```

That's it. The plugin wires up:

- **SessionStart hook** → injects the auto-compact rule (with the bundled
  script's resolved absolute path) every session, including after a compaction.
  On Windows the rule calls `auto-compact.py` with the hook's Python
  interpreter.
- **UserPromptSubmit + PostToolUse hooks** → run the context sensor.

Tune behavior with the [environment variables](#configuration) below.

## Step 2, Option B: install manually (standalone scripts)

Use this if you don't want the plugin, or want to customize the rule wording.

### Clone + symlink

```bash
git clone https://github.com/sitien173/claude-code-auto-compact.git
cd claude-code-auto-compact
chmod +x bin/*.sh bin/*.py

mkdir -p ~/.claude/bin
ln -s "$(pwd)/bin/auto-compact.sh"    ~/.claude/bin/auto-compact.sh
ln -s "$(pwd)/bin/context-sensor.py"  ~/.claude/bin/context-sensor.py # sensor hook only
```

On Windows, copy the scripts instead of linking them, and use
`~/.claude/bin/auto-compact.py` wherever this section says `auto-compact.sh`:

```powershell
New-Item -ItemType Directory -Force "$HOME\.claude\bin" | Out-Null
Copy-Item bin\auto-compact.py, bin\context-sensor.py "$HOME\.claude\bin\"
```

The Windows call is `python ~/.claude/bin/auto-compact.py "<summary>"`. In
`settings.json`, the sensor hook command is
`python ~/.claude/bin/context-sensor.py`.

### Add the rule to CLAUDE.md

`auto-compact.sh` only fires when Claude calls it. Paste this into
`~/.claude/CLAUDE.md`. Opus's context window is 1M tokens, but the ~180k ceiling
below still stands — it's a prompt-cache break-even point, not a fraction of the
window. Tune only if your cache/cost trade-off differs. (The plugin's rules hook
reads the ceiling from `CLAUDE_COMPACT_CEILING`; in this manual copy, edit the
number by hand.)

```markdown
# Auto-compact

Compact strictly based on volume ceilings and major phase shifts. Do NOT compact
based on arbitrary task counts. Compacting too early destroys cache economics.

Trigger `~/.claude/bin/auto-compact.sh` ONLY at these two moments:

1. **The 180k Volume Ceiling:** when the active context crosses ~180,000 tokens.
   - *Why:* the prompt-cache break-even point. The window's raw size is not a
     reason to ride higher.
2. **Major phase shifts:** immediately after a plan is finalized (not between
   spec and plan), or after closing a development loop (feature branch finished,
   major bug resolved). Not after trivial sub-tasks.

Invoke:
    ~/.claude/bin/auto-compact.sh "<summary_with_preservations>" ["<continuation>"]

- `<summary_with_preservations>`: dictate what must survive — files touched,
  branch/PR, open decisions, architectural constraints, RED/GREEN test state.
- `<continuation>`: pass when work remains (e.g. "start next phase"); omit when
  the session is done.

Discipline:
- Never ask permission. When a trigger applies, just run the script.
- The call ends the turn. No further tool calls; anything else must travel in
  `<continuation>` or it races with /compact and gets wiped.
- Don't compact at the end of a session with no next task.
```

Manual invocation any time:

```bash
~/.claude/bin/auto-compact.sh "<summary>" ["<continuation>"]
```

### Register the sensor hook (optional)

The sensor injects a `<context-usage>` reminder when usage crosses a threshold,
so Claude knows the window is filling. Merge into `~/.claude/settings.json`:

```json
{
  "hooks": {
    "UserPromptSubmit": [ { "hooks": [ { "type": "command", "command": "~/.claude/bin/context-sensor.py" } ] } ],
    "PostToolUse":      [ { "hooks": [ { "type": "command", "command": "~/.claude/bin/context-sensor.py" } ] } ]
  }
}
```

Then add this to `~/.claude/CLAUDE.md` so Claude reacts to the reminder:

````markdown
# Context-aware compact

A hook injects `<context-usage>` when usage crosses a threshold:
1. No tag → keep working.
2. Soft tier (no `status`) → finish the sub-task, then call
   `~/.claude/bin/auto-compact.sh "<summary>"` at the next natural stop.
3. Hard tier (`status="critical"`) → stop before the next tool call, call
   `~/.claude/bin/auto-compact.sh` now with a rich summary (+ continuation arg).

If you are a subagent and see `status="critical"`, do NOT compact (your context
is ephemeral). Stop and return a `<handoff>` with: done, remaining, findings,
next-step (exact file/function/command), files-touched.
````

In a subagent, Claude Code gives the hook the main session's
`transcript_path` plus an `agent_id`. So the sensor measures the subagent's own
transcript (`<session>/subagents/agent-<agent_id>.jsonl`) instead, and sends a
subagent only the hard tier, marked `scope="subagent"`. If that file is not
found, the sensor sends nothing, so the main session's usage never makes a
subagent stop.

(The plugin injects both of these rule blocks automatically — manual users paste
them by hand.)

---

## Configuration

**Sensor** (`context-sensor.py`):

| Variable | Default | Purpose |
|---|---|---|
| `CLAUDE_COMPACT_SOFT` | `100000` | Soft-tier token threshold. |
| `CLAUDE_COMPACT_HARD` | `160000` | Hard-tier token threshold. |
| `CLAUDE_COMPACT_WINDOW` | `300000` | Denominator for the `%` display. |
| `CLAUDE_COMPACT_DEBUG` / `_FILE` | unset / `<tempdir>/claude-compact-sensor.log` | Log tiering decisions. `<tempdir>` is `/tmp` on macOS/Linux and `%TEMP%` on Windows. |

**Rules hook** (`inject-rules.py`):

| Variable | Default | Purpose |
|---|---|---|
| `CLAUDE_COMPACT_CEILING` | `180000` | Volume ceiling, in tokens, that the injected rule tells Claude to compact at. Accepts `300000`, `300_000` or `300,000`. A missing, invalid or non-positive value gives the default. |

The sensor tiers act on their own, so keep `CLAUDE_COMPACT_SOFT` and
`CLAUDE_COMPACT_HARD` below the ceiling. Keep all three below Claude Code's own
auto-compact threshold, so the plugin's summary runs first. For example, with
Claude Code's `autoCompactWindow` at 400000, set these in the `env` block of
`~/.claude/settings.json`:

```json
"CLAUDE_COMPACT_SOFT": "200000",
"CLAUDE_COMPACT_HARD": "300000",
"CLAUDE_COMPACT_CEILING": "320000",
"CLAUDE_COMPACT_WINDOW": "400000"
```

The rules hook runs at session start, so start a new session after a change.

**Sender** (`auto-compact.sh` and `auto-compact.py`):

| Variable | Default | Purpose |
|---|---|---|
| `AUTO_COMPACT_DEBOUNCE_SECS` | `300` | Per-pane debounce. `0` = back-to-back. |
| `AUTO_COMPACT_TMUX_ENTER_DELAY_SECS` | `0.4` | Pause before Enter (lets paste detector close). |
| `AUTO_COMPACT_TYPE_CHUNK` | `100` | Characters typed per `send-keys` call. |
| `AUTO_COMPACT_TYPE_GAP_SECS` | `0.04` | Pause between chunks. |
| `AUTO_COMPACT_START_DELAY_SECS` | `1` | Wait before the first idle check. |
| `AUTO_COMPACT_IDLE_TIMEOUT_SECS` | `600` | Give up (send nothing) if the session is not idle by then. |
| `AUTO_COMPACT_BUSY_MARKER` | `esc to interrupt` | Footer text that means a turn is running. |
| `AUTO_COMPACT_PROMPT_MARKER` | `❯` | Text that shows the prompt. |
| `AUTO_COMPACT_CONTINUATION_START_SECS` | `5` | Wait after `/compact` before the next idle check. |
| `AUTO_COMPACT_CONTINUATION_TIMEOUT_SECS` | `240` | Give up on the continuation after this time. |

Windows only (`auto-compact.py`):

| Variable | Default | Purpose |
|---|---|---|
| `AUTO_COMPACT_TMUX` | first of `tmux`, `psmux`, `pmux` on `PATH` | Multiplexer CLI to call. |
| `AUTO_COMPACT_LOG` | unset | File for the detached worker's log lines. |

## How it works

The non-obvious engineering, documented inline in `bin/auto-compact.sh`:

- **Typing, not pasting.** `tmux send-keys -l` sends the whole text as one
  burst, and Claude Code's TUI shows a long burst as `[Pasted text #1]`. A
  slash command inside a paste is not run as a command: Claude Code sends it to
  the model as a normal message. So the script types the text in chunks of
  `AUTO_COMPACT_TYPE_CHUNK` characters, `AUTO_COMPACT_TYPE_GAP_SECS` apart,
  and turns line breaks into spaces. It then pauses
  (`AUTO_COMPACT_TMUX_ENTER_DELAY_SECS`) before Enter.
- **Not blocking /compact.** The script self-forks to the background and returns
  immediately, so Claude Code's Bash tool doesn't stall the `/compact` it just
  triggered.
- **No duplicate wipes.** A per-pane debounce refuses a second compact within
  `AUTO_COMPACT_DEBOUNCE_SECS`, so a fresh summary isn't overwritten before any
  work accumulates on top of it.
- **Waiting for idle.** The script starts while Claude's own turn is still
  running. Text typed into a busy session arrives as a mid-turn message, not as
  a slash command. So the detached copy waits until the pane shows the `❯`
  prompt and no `esc to interrupt` footer in 2 checks in a row, and only then
  types `/compact`.
- **Ordered continuation.** When a follow-up prompt is given, the script waits
  for the session to be idle again after `/compact` before sending it, so it
  isn't swallowed as part of `/compact`'s summary argument.
- **Right pane only.** The script records the pane identity
  (`#{pid}|#{session_name}|#{pane_id}|#{pane_pid}`) before it detaches, and
  checks it before each capture and key send. If the pane is gone or now
  resolves to a different pane, it stops. psmux falls back to another server
  when `$TMUX` names a stopped one, so `%1` can otherwise reach another session.
- **Out of copy mode.** If you scroll back in the pane, tmux and psmux put it
  in copy mode. Keys sent then go to copy mode, not to Claude Code, and
  `capture-pane` still shows the idle prompt. So before each key send, the
  script reads `#{pane_in_mode}` and, if it is `1`, sends
  `send-keys -X cancel`. If the pane stays in copy mode, the script stops. The
  pane then jumps back to the bottom of the scrollback. The wait for idle does
  not leave copy mode, so you can scroll back while a turn runs.

## Tests

```bash
python3 -m unittest discover tests -v
```

Covers the sensor's token parsing and tiering, the sender helpers, and the
rules hook; no tmux required. To also run the end-to-end test against a
scratch psmux/tmux session (it never touches your own pane):

```bash
AUTO_COMPACT_MUX_TEST=1 python -m unittest discover tests -v
```

## License

MIT — see [LICENSE](LICENSE).
