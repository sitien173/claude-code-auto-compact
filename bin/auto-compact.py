#!/usr/bin/env python3
"""auto-compact.py - submit /compact <summary> into the running Claude Code session.

Cross-platform entry point:

* macOS / Linux: hands off to auto-compact.sh (tmux).
* Windows: does the same work with psmux (https://github.com/marlocarlo/psmux),
  a native Windows terminal multiplexer with a tmux-compatible CLI. psmux
  writes to the pane's pseudo console, so no window focus and no synthetic
  desktop keystrokes are needed.

Usage: auto-compact.py "<summary>" ["<continuation>"]

Requires Claude Code to run inside a psmux/tmux pane (TMUX and TMUX_PANE set).
Outside one it prints a notice and exits 0, so it is safe to call
unconditionally.

Why Python on Windows instead of auto-compact.sh under Git Bash: Git Bash
rewrites any argument that starts with "/" into a Windows path when it calls a
native .exe, so "/compact" arrives as "C:/Program Files/Git/compact". Python
passes arguments unchanged, and it runs from both the Bash and the PowerShell
tool.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import List, Optional

# The Claude Code prompt glyph (U+276F).
PROMPT_MARKER_DEFAULT = "\N{HEAVY RIGHT-POINTING ANGLE QUOTATION MARK ORNAMENT}"
# Footer text Claude Code shows while a turn runs. The prompt glyph stays on
# screen during a turn, so the glyph alone does not mean "idle".
BUSY_MARKER_DEFAULT = "esc to interrupt"
SCREEN_TAIL_LINES = 12
# Identity of the target pane, recorded by the foreground copy while its
# environment is fresh. A psmux client whose TMUX names a stopped server falls
# back to another server, so "%1" can then resolve to a pane in a different
# session. The worker checks this identity before each capture and key send.
PANE_IDENTITY_FORMAT = "#{pid}|#{session_name}|#{pane_id}|#{pane_pid}"
# The identity plus the copy mode flag, read in one call before each key send.
PANE_STATE_FORMAT = PANE_IDENTITY_FORMAT + "|#{pane_in_mode}"


class PaneChanged(Exception):
    """The target pane is gone, resolves to a different pane, or cannot take keys."""

MUX_CANDIDATES = ("tmux", "psmux", "pmux")

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


# ---------------------------------------------------------------------------
# Pure helpers (unit tested)
# ---------------------------------------------------------------------------

def env_float(name: str, default: float, *fallbacks: str) -> float:
    """Read a float from the first set variable in (name, *fallbacks)."""
    for key in (name,) + fallbacks:
        raw = os.environ.get(key)
        if raw is None or raw.strip() == "":
            continue
        try:
            return float(raw)
        except ValueError:
            return default
    return default


def find_mux(override: Optional[str] = None) -> Optional[str]:
    """Return the path of the multiplexer CLI, or None.

    AUTO_COMPACT_TMUX (override) wins when it resolves. Otherwise the first of
    tmux, psmux, pmux on PATH (psmux installs all three names).
    """
    if override:
        return shutil.which(override)
    for name in MUX_CANDIDATES:
        path = shutil.which(name)
        if path:
            return path
    return None


def state_file_for(pane: str, tmpdir: Optional[str] = None,
                   server_pid: str = "") -> Path:
    """Per-pane debounce state file (same key as the .sh).

    psmux runs one server per session, and each server numbers its panes from
    %1, so the server PID is part of the key.
    """
    sid = "tmux-" + re.sub(r"[^a-zA-Z0-9]", "_", server_pid + pane)
    return Path(tmpdir or tempfile.gettempdir()) / ("auto-compact.%s.last" % sid)


def debounce_check(state_file: Path, now: int, debounce_secs: int) -> Optional[int]:
    """Return seconds since the last run if inside the debounce window, else None."""
    if debounce_secs <= 0 or not state_file.is_file():
        return None
    try:
        last = int(state_file.read_text(encoding="ascii").strip() or "0")
    except (OSError, ValueError):
        return None
    elapsed = now - last
    if 0 <= elapsed < debounce_secs:
        return elapsed
    return None


def prompt_visible(capture: str, marker: str, tail: int = 8) -> bool:
    """True when marker is in the last tail non-blank-trimmed lines of capture."""
    lines = [line.rstrip() for line in capture.splitlines()]
    while lines and not lines[-1]:
        lines.pop()
    return any(marker in line for line in lines[-tail:])


def is_idle(capture: str, prompt_marker: str, busy_marker: str,
            tail: int = SCREEN_TAIL_LINES) -> bool:
    """True when the prompt shows and the busy marker does not.

    Text submitted while Claude Code runs a turn becomes a mid-turn message,
    so a slash command must only be typed when the session is idle.
    """
    if not prompt_visible(capture, prompt_marker, tail):
        return False
    return not prompt_visible(capture, busy_marker, tail)


def normalize_text(text: str) -> str:
    """Turn line breaks into spaces.

    The text is typed, not pasted, and a typed line break can submit the
    prompt early, cutting the summary short.
    """
    return " ".join(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"))


def chunks(text: str, size: int) -> List[str]:
    """Split text into pieces of at most size characters."""
    size = max(1, size)
    return [text[i:i + size] for i in range(0, len(text), size)]


def split_state(state: str):
    """Split a PANE_STATE_FORMAT result into (identity, in_mode)."""
    identity, _, in_mode = state.rpartition("|")
    return identity, in_mode == "1"


def _log(message: str) -> None:
    path = os.environ.get("AUTO_COMPACT_LOG")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Multiplexer calls
# ---------------------------------------------------------------------------

def _mux(mux: str, *args: str) -> subprocess.CompletedProcess:
    flags = CREATE_NO_WINDOW if os.name == "nt" else 0
    return subprocess.run(
        [mux, *args], stdin=subprocess.DEVNULL, capture_output=True,
        creationflags=flags, timeout=15,
    )


def _query(mux: str, pane: str, fmt: str) -> str:
    """Return display-message output for pane, or '' when the query fails."""
    try:
        proc = _mux(mux, "display-message", "-p", "-t", pane, fmt)
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode("utf-8", "replace").strip()


def pane_identity(mux: str, pane: str) -> str:
    """Return the pane identity string, or '' when the query fails."""
    return _query(mux, pane, PANE_IDENTITY_FORMAT)


def _check_pane(mux: str, pane: str, leave_mode: bool = False) -> None:
    """Stop unless the pane is the recorded one.

    With leave_mode, also take the pane out of copy mode. In copy mode the
    multiplexer gives keys to copy mode, not to Claude Code, so typed text is
    lost. capture-pane still shows the normal screen there, so the idle check
    cannot see copy mode. The wait for idle does not leave copy mode, so the
    user can scroll back while a turn runs.
    """
    expected = os.environ.get("AUTO_COMPACT_PANE_IDENTITY", "")
    for attempt in range(2):
        actual, in_mode = split_state(_query(mux, pane, PANE_STATE_FORMAT))
        if expected and actual != expected:
            raise PaneChanged("pane %s is now %r, expected %r" % (pane, actual, expected))
        if not (leave_mode and in_mode):
            return
        if attempt == 0:
            _mux(mux, "send-keys", "-t", pane, "-X", "cancel")
            _log("pane %s was in copy mode; left copy mode" % pane)
            time.sleep(0.2)
    raise PaneChanged("pane %s stays in copy mode" % pane)


def _send(mux: str, pane: str, *keys: str) -> None:
    _check_pane(mux, pane, leave_mode=True)
    _mux(mux, "send-keys", "-t", pane, *keys)


def _type(mux: str, pane: str, text: str) -> None:
    """Type text in small chunks so Claude Code does not see a paste.

    One large burst becomes "[Pasted text #1]" in the prompt. A slash command
    hidden inside a paste is not run as a command; it is sent to the model as
    a normal message. Small chunks with short gaps read as typing.
    """
    size = int(env_float("AUTO_COMPACT_TYPE_CHUNK", 100))
    gap = env_float("AUTO_COMPACT_TYPE_GAP_SECS", 0.04)
    for part in chunks(normalize_text(text), size):
        _send(mux, pane, "-l", "--", part)
        time.sleep(gap)


def _capture(mux: str, pane: str) -> str:
    try:
        proc = _mux(mux, "capture-pane", "-p", "-t", pane)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# Flow
# ---------------------------------------------------------------------------

def _spawn_detached(args: List[str], mux: str, identity: str) -> None:
    env = dict(os.environ)
    env["AUTO_COMPACT_DETACHED"] = "1"
    env["AUTO_COMPACT_TMUX"] = mux
    env["AUTO_COMPACT_PANE_IDENTITY"] = identity
    cmd = [sys.executable, os.path.abspath(__file__)] + args
    base = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    last_error: Optional[OSError] = None
    for flags in (base | CREATE_BREAKAWAY_FROM_JOB, base):
        try:
            subprocess.Popen(
                cmd, env=env, creationflags=flags, close_fds=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except OSError as exc:
            # The job object may forbid breakaway; retry without it.
            last_error = exc
    raise OSError("could not start the detached auto-compact worker: %r" % last_error)


def _foreground(args: List[str]) -> int:
    pane = os.environ.get("TMUX_PANE", "")
    mux = find_mux(os.environ.get("AUTO_COMPACT_TMUX"))
    # Check eligibility BEFORE detaching so the caller gets a clear signal.
    if not os.environ.get("TMUX") or not pane or not mux:
        print("auto-compact: not running inside psmux/tmux (TMUX/TMUX_PANE unset "
              "or psmux missing); skipping", file=sys.stderr)
        return 0

    identity = pane_identity(mux, pane)
    if not identity:
        print("auto-compact: could not query pane %s with %s; skipping" % (pane, mux),
              file=sys.stderr)
        return 0

    debounce = int(env_float("AUTO_COMPACT_DEBOUNCE_SECS", 300))
    state = state_file_for(pane, server_pid=identity.split("|", 1)[0] + "_")
    now = int(time.time())
    elapsed = debounce_check(state, now, debounce)
    if elapsed is not None:
        print("auto-compact: last run %ds ago in this pane (debounce %ds); "
              "skipping. The prior /compact already produced a fresh summary; "
              "firing again now would replace it before meaningful work has "
              "accumulated. Continue working - auto-compact is eligible again at "
              "the next workflow boundary after the debounce expires. Override "
              "with AUTO_COMPACT_DEBOUNCE_SECS=0 for back-to-back compacts."
              % (elapsed, debounce))
        return 0
    try:
        state.write_text(str(now), encoding="ascii")
    except OSError:
        pass

    _spawn_detached(args, mux, identity)
    print("auto-compact: detached to background; /compact will fire "
          "asynchronously in this session. Do not narrate whether it ran - your "
          "context will be replaced when it processes.")
    return 0


def _wait_idle(mux: str, pane: str, prompt_marker: str, busy_marker: str,
               timeout: float, poll: float = 0.5, stable: int = 2) -> bool:
    """Poll the pane until it is idle in stable consecutive checks."""
    deadline = time.time() + timeout
    streak = 0
    while time.time() < deadline:
        _check_pane(mux, pane)
        if is_idle(_capture(mux, pane), prompt_marker, busy_marker):
            streak += 1
            if streak >= stable:
                return True
        else:
            streak = 0
        time.sleep(poll)
    return False


def _worker(args: List[str]) -> int:
    summary = args[0] if args else ""
    continuation = args[1] if len(args) > 1 else ""
    pane = os.environ["TMUX_PANE"]
    mux = os.environ["AUTO_COMPACT_TMUX"]
    enter_delay = env_float("AUTO_COMPACT_TMUX_ENTER_DELAY_SECS", 0.4)
    start_delay = env_float("AUTO_COMPACT_START_DELAY_SECS", 1)
    idle_timeout = env_float("AUTO_COMPACT_IDLE_TIMEOUT_SECS", 600)
    start_wait = env_float("AUTO_COMPACT_CONTINUATION_START_SECS", 5)
    timeout = env_float("AUTO_COMPACT_CONTINUATION_TIMEOUT_SECS", 240)
    marker = os.environ.get("AUTO_COMPACT_PROMPT_MARKER") or PROMPT_MARKER_DEFAULT
    busy = os.environ.get("AUTO_COMPACT_BUSY_MARKER") or BUSY_MARKER_DEFAULT

    # The caller's turn is still running when this worker starts. Text typed
    # now would arrive as a mid-turn message instead of a slash command, so
    # wait until the turn ends and the session is idle.
    time.sleep(start_delay)
    if not _wait_idle(mux, pane, marker, busy, idle_timeout):
        _log("session did not become idle within %ss; /compact not sent" % idle_timeout)
        return 0

    _type(mux, pane, "/compact " + summary)
    # Pause before Enter so the input has settled and any paste detector has
    # closed; an Enter inside a paste window is absorbed as content.
    time.sleep(enter_delay)
    _send(mux, pane, "Enter")
    _log("sent /compact to pane %s" % pane)

    if continuation:
        # Let /compact start before checking for idle, so the pre-compact
        # screen is not mistaken for the post-compact one.
        time.sleep(start_wait)
        if _wait_idle(mux, pane, marker, busy, timeout):
            time.sleep(1)  # let the prompt finish redrawing
            _type(mux, pane, continuation)
            time.sleep(enter_delay)
            _send(mux, pane, "Enter")
            _log("sent continuation")
        else:
            _log("session did not become idle before timeout; continuation dropped")
    return 0


def main(argv: List[str]) -> int:
    if os.name != "nt" and os.environ.get("AUTO_COMPACT_FORCE_PY") != "1":
        script = Path(__file__).resolve().with_name("auto-compact.sh")
        os.execvp("bash", ["bash", str(script)] + argv)
    if os.environ.get("AUTO_COMPACT_DETACHED") == "1":
        try:
            return _worker(argv)
        except PaneChanged as exc:
            _log("stopped: %s" % exc)
            return 0
        except Exception as exc:  # the worker has no stdout; log and give up
            _log("worker failed: %r" % (exc,))
            return 0
    return _foreground(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
