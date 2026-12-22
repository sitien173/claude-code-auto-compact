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


def state_file_for(pane: str, tmpdir: Optional[str] = None) -> Path:
    """Per-pane debounce state file, keyed on TMUX_PANE (same key as the .sh)."""
    sid = "tmux-" + re.sub(r"[^a-zA-Z0-9]", "_", pane)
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


def _capture(mux: str, pane: str) -> str:
    try:
        proc = _mux(mux, "capture-pane", "-p", "-t", pane)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# Flow
# ---------------------------------------------------------------------------

def _spawn_detached(args: List[str], mux: str) -> None:
    env = dict(os.environ)
    env["AUTO_COMPACT_DETACHED"] = "1"
    env["AUTO_COMPACT_TMUX"] = mux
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

    debounce = int(env_float("AUTO_COMPACT_DEBOUNCE_SECS", 300))
    state = state_file_for(pane)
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

    _spawn_detached(args, mux)
    print("auto-compact: detached to background; /compact will fire "
          "asynchronously in this session. Do not narrate whether it ran - your "
          "context will be replaced when it processes.")
    return 0


def _worker(args: List[str]) -> int:
    summary = args[0] if args else ""
    continuation = args[1] if len(args) > 1 else ""
    pane = os.environ["TMUX_PANE"]
    mux = os.environ["AUTO_COMPACT_TMUX"]
    enter_delay = env_float("AUTO_COMPACT_TMUX_ENTER_DELAY_SECS", 0.4)
    start_wait = env_float("AUTO_COMPACT_CONTINUATION_START_SECS", 5)
    timeout = env_float("AUTO_COMPACT_CONTINUATION_TIMEOUT_SECS", 240)
    marker = os.environ.get("AUTO_COMPACT_PROMPT_MARKER") or PROMPT_MARKER_DEFAULT

    _mux(mux, "send-keys", "-t", pane, "-l", "/compact " + summary)
    # Claude Code shows a long burst as [Pasted text]; an Enter sent inside
    # the paste window is absorbed as content. Pause so the detector closes.
    time.sleep(enter_delay)
    _mux(mux, "send-keys", "-t", pane, "Enter")
    _log("sent /compact to pane %s" % pane)

    if continuation:
        # Let /compact start before looking for the prompt, so the pre-compact
        # prompt is not mistaken for the post-compact one.
        time.sleep(start_wait)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if prompt_visible(_capture(mux, pane), marker):
                time.sleep(1)  # let the prompt finish redrawing
                _mux(mux, "send-keys", "-t", pane, "-l", continuation)
                _mux(mux, "send-keys", "-t", pane, "Enter")
                _log("sent continuation")
                break
            time.sleep(2)
        else:
            _log("prompt marker not seen before timeout; continuation dropped")
    return 0


def main(argv: List[str]) -> int:
    if os.name != "nt" and os.environ.get("AUTO_COMPACT_FORCE_PY") != "1":
        script = Path(__file__).resolve().with_name("auto-compact.sh")
        os.execvp("bash", ["bash", str(script)] + argv)
    if os.environ.get("AUTO_COMPACT_DETACHED") == "1":
        try:
            return _worker(argv)
        except Exception as exc:  # the worker has no stdout; log and give up
            _log("worker failed: %r" % (exc,))
            return 0
    return _foreground(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
