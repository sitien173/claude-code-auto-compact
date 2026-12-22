#!/usr/bin/env bash
# ~/.claude/bin/auto-compact.sh
# Types /compact <summary> (and optionally a continuation prompt) into the
# current Claude Code session via tmux.
#
# Requires Claude Code to run inside tmux ($TMUX set). The script writes
# directly to the target pane's PTY with `tmux send-keys` — no window focus,
# no synthetic keystrokes, no race with the user typing elsewhere. Works under
# any terminal (iTerm2, Ghostty, WezTerm, Terminal.app).
#
# Usage: auto-compact.sh "<summary>" ["<continuation>"]
#
# Setup: install tmux (`brew install tmux`) and ensure each Claude Code shell
# runs inside a tmux session — see README for the recommended zshrc snippet.

set -euo pipefail

# Windows (Git Bash / MSYS / Cygwin): hand off to the Python sender, which
# drives psmux. Running this bash flow there breaks: Git Bash rewrites the
# "/compact" argument into a Windows path before psmux sees it.
case "${AUTO_COMPACT_NO_WIN_HANDOFF:+skip}$(uname -s 2>/dev/null)" in
    MINGW*|MSYS*|CYGWIN*)
        py=python3
        python3 --version >/dev/null 2>&1 || py=python
        exec "$py" "$(dirname "${BASH_SOURCE[0]}")/auto-compact.py" "$@"
        ;;
esac

summary="${1:-}"
continuation="${2:-}"

# Check environment eligibility BEFORE the detach so the caller's stdout
# carries a clear signal — otherwise a silent `(No output)` from the forked
# parent tricks the calling agent into thinking the script failed.
if [[ -z "${TMUX:-}" || -z "${TMUX_PANE:-}" ]] || ! command -v tmux >/dev/null 2>&1; then
    echo "auto-compact: not running inside tmux (TMUX/TMUX_PANE unset or tmux missing); skipping" >&2
    exit 0
fi

# Self-fork to background so the caller (e.g., Claude Code's Bash tool) isn't
# blocked while /compact runs. A blocked caller keeps the Claude Code CLI
# busy, which prevents /compact from processing and causes it to cancel
# when the continuation arrives. The foreground copy prints confirmation
# and exits; the detached copy does the tmux work.
if [[ "${AUTO_COMPACT_DETACHED:-}" != "1" ]]; then
    # Per-pane debounce. After /compact processes, the post-compact agent
    # has no memory that compact just ran — its context was replaced with
    # the freshly written summary. When the continuation message arrives
    # and the agent crosses another workflow boundary shortly after, it can
    # fire auto-compact.sh again, wiping the prior compact's output before
    # any meaningful work has accumulated on top of it. Recording the
    # last-fire timestamp per tmux pane lets us refuse the duplicate
    # cleanly. Independent panes don't block each other because the state
    # file is keyed on TMUX_PANE.
    # Record the pane identity while this environment is fresh. A client whose
    # TMUX names a stopped server can fall back to another server (psmux does),
    # so the detached copy checks this identity before each capture and send.
    pane_identity="$(tmux display-message -p -t "$TMUX_PANE" '#{pid}|#{session_name}|#{pane_id}|#{pane_pid}' 2>/dev/null || true)"
    if [[ -z "${pane_identity}" ]]; then
        echo "auto-compact: could not query pane ${TMUX_PANE}; skipping" >&2
        exit 0
    fi
    # psmux runs one server per session and each numbers its panes from %1,
    # so the server PID is part of the key.
    server_pid="${pane_identity%%|*}"
    sid_for_state="tmux-${server_pid}_${TMUX_PANE//[^a-zA-Z0-9]/_}"
    state_file="/tmp/auto-compact.${sid_for_state}.last"
    debounce_secs="${AUTO_COMPACT_DEBOUNCE_SECS:-300}"
    now_ts=$(date +%s)
    if [[ "${debounce_secs}" -gt 0 && -f "${state_file}" ]]; then
        last_ts=$(cat "${state_file}" 2>/dev/null || echo 0)
        elapsed=$((now_ts - last_ts))
        if (( elapsed < debounce_secs )); then
            echo "auto-compact: last run ${elapsed}s ago in this pane (debounce ${debounce_secs}s); skipping. The prior /compact already produced a fresh summary; firing again now would replace it before meaningful work has accumulated. Continue working — auto-compact is eligible again at the next workflow boundary after the debounce expires. Override with AUTO_COMPACT_DEBOUNCE_SECS=0 for back-to-back compacts."
            exit 0
        fi
    fi
    echo "${now_ts}" > "${state_file}"

    AUTO_COMPACT_DETACHED=1 AUTO_COMPACT_PANE_IDENTITY="${pane_identity}" nohup "$0" "$@" >/dev/null 2>&1 &
    disown
    echo "auto-compact: detached to background; /compact will fire asynchronously in this session. Do not narrate whether it ran — your context will be replaced when it processes."
    exit 0
fi

# tmux send-keys writes directly to the pane's PTY at the multiplexer layer,
# so no focus, no race with the user typing in another window.
target="$TMUX_PANE"
# Substrings in type_text count characters only in a UTF-8 locale; in the C
# locale they count bytes and could split a multi-byte character.
case "${LC_ALL:-${LC_CTYPE:-${LANG:-}}}" in
    *[Uu][Tt][Ff]-8*|*[Uu][Tt][Ff]8*) ;;
    *) export LC_ALL=en_US.UTF-8 ;;
esac
prompt_marker="${AUTO_COMPACT_PROMPT_MARKER:-❯}"
busy_marker="${AUTO_COMPACT_BUSY_MARKER:-esc to interrupt}"

# Exit when the pane is gone or now resolves to a different pane.
# With the arg "leave_mode", also take the pane out of copy mode. In copy mode
# tmux gives keys to copy mode, not to Claude Code, so typed text is lost, and
# capture-pane still shows the normal screen. wait_idle does not leave copy
# mode, so the user can scroll back while a turn runs.
check_pane() {
    local state now mode attempt
    for attempt in 1 2; do
        state="$(tmux display-message -p -t "$target" '#{pid}|#{session_name}|#{pane_id}|#{pane_pid}|#{pane_in_mode}' 2>/dev/null || true)"
        now="${state%|*}"
        mode="${state##*|}"
        if [[ -n "${AUTO_COMPACT_PANE_IDENTITY:-}" && "$now" != "$AUTO_COMPACT_PANE_IDENTITY" ]]; then
            exit 0
        fi
        if [[ "${1:-}" != leave_mode || "$mode" != 1 ]]; then
            return 0
        fi
        if (( attempt == 1 )); then
            tmux send-keys -t "$target" -X cancel 2>/dev/null || true
            sleep 0.2
        fi
    done
    exit 0
}

# Type text in small chunks so Claude Code does not see a paste. One large
# burst becomes "[Pasted text #1]" in the prompt, and a slash command inside a
# paste is sent to the model as a normal message instead of being run. Line
# breaks become spaces, because a typed line break can submit the prompt early.
type_text() {
    local text="${1//$'\r'/ }"
    text="${text//$'\n'/ }"
    local size="${AUTO_COMPACT_TYPE_CHUNK:-100}" gap="${AUTO_COMPACT_TYPE_GAP_SECS:-0.04}" i
    for (( i = 0; i < ${#text}; i += size )); do
        check_pane leave_mode
        tmux send-keys -t "$target" -l -- "${text:i:size}"
        sleep "$gap"
    done
}

# Print the last 12 non-blank-trimmed lines of the pane.
pane_tail() {
    tmux capture-pane -p -t "$target" 2>/dev/null | awk '
        { a[NR] = $0 }
        END {
            n = NR
            while (n > 0 && a[n] ~ /^[[:space:]]*$/) n--
            s = n - 11; if (s < 1) s = 1
            for (i = s; i <= n; i++) print a[i]
        }'
}

# Idle = the prompt shows and the busy footer does not. The prompt glyph
# stays on screen while a turn runs, so the glyph alone is not enough.
pane_idle() {
    local tail_text
    tail_text="$(pane_tail)"
    grep -qF -- "$prompt_marker" <<<"$tail_text" || return 1
    ! grep -qF -- "$busy_marker" <<<"$tail_text"
}

# Wait until the pane is idle in 2 checks in a row. Arg: timeout seconds.
wait_idle() {
    local deadline streak=0
    deadline=$(( $(date +%s) + $1 ))
    while (( $(date +%s) < deadline )); do
        check_pane
        if pane_idle; then
            streak=$((streak + 1))
            (( streak >= 2 )) && return 0
        else
            streak=0
        fi
        sleep 0.5
    done
    return 1
}

# The caller's turn is still running when this copy starts. Text typed now
# would arrive as a mid-turn message instead of a slash command, so wait
# until the turn ends and the session is idle.
sleep "${AUTO_COMPACT_START_DELAY_SECS:-1}"
wait_idle "${AUTO_COMPACT_IDLE_TIMEOUT_SECS:-600}" || exit 0

type_text "/compact ${summary}"
# Claude Code's TUI treats a long uninterrupted burst as a paste and shows
# "[Pasted text]" awaiting an explicit Enter. If we send Enter immediately
# after the text it lands inside the paste window and gets absorbed as
# content. A short pause lets the paste detector close before the Enter
# arrives so it commits the slash command.
sleep "${AUTO_COMPACT_TMUX_ENTER_DELAY_SECS:-0.4}"
check_pane leave_mode
tmux send-keys -t "$target" Enter

if [[ -n "${continuation}" ]]; then
    # Let /compact register and start before we check for idle, otherwise
    # the pre-compact screen is mistaken for the post-compact one and the
    # continuation gets eaten as part of the slash command's argument.
    sleep "${AUTO_COMPACT_CONTINUATION_START_SECS:-5}"
    if wait_idle "${AUTO_COMPACT_CONTINUATION_TIMEOUT_SECS:-240}"; then
        # Settle so the prompt is fully redrawn before we type.
        sleep 1
        type_text "${continuation}"
        sleep "${AUTO_COMPACT_TMUX_ENTER_DELAY_SECS:-0.4}"
        check_pane leave_mode
        tmux send-keys -t "$target" Enter
    fi
fi
exit 0
