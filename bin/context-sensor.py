#!/usr/bin/env python3
"""Claude Code context-usage sensor.

Reads a hook payload on stdin, inspects the transcript referenced there,
and emits a hookSpecificOutput.additionalContext JSON blob on stdout when
the last-assistant token usage exceeds configured thresholds.

Silent no-op on any failure: the sensor must never break Claude's turn.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Optional


def parse_last_assistant_usage(transcript_path: str) -> Optional[int]:
    """Return total input tokens on the last assistant entry, or None.

    Total = input_tokens + cache_creation_input_tokens + cache_read_input_tokens.
    Returns None when the file is missing, empty, has no assistant entry with
    usage, or cannot be parsed at all.
    """
    path = Path(transcript_path)
    if not path.is_file():
        return None
    last_total: Optional[int] = None
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("type") != "assistant":
                    continue
                usage = (entry.get("message") or {}).get("usage")
                if not isinstance(usage, dict):
                    continue
                total = (
                    usage.get("input_tokens", 0)
                    + usage.get("cache_creation_input_tokens", 0)
                    + usage.get("cache_read_input_tokens", 0)
                )
                last_total = total
    except OSError:
        return None
    return last_total


def compute_tier(total: int, soft: int, hard: int) -> str:
    """Classify total against soft/hard thresholds.

    Boundaries are inclusive on the higher tier: total == soft returns "soft",
    total == hard returns "hard".
    """
    if total >= hard:
        return "hard"
    if total >= soft:
        return "soft"
    return "under"


_SOFT_TEMPLATE = (
    "<context-usage>{total} tokens ({pct}% of {window_k}k) — approaching "
    "limit. Compact at the next natural stop point (end of user turn, "
    "after current sub-task completes).</context-usage>"
)

_HARD_TEMPLATE = (
    "<context-usage status=\"critical\">{total} tokens ({pct}% of "
    "{window_k}k) — hard threshold exceeded. Main session: call "
    "{script} now, before the next tool call.</context-usage>"
)

# Sent only inside a subagent, and only for the subagent's own context.
_SUBAGENT_HARD_TEMPLATE = (
    "<context-usage status=\"critical\" scope=\"subagent\">{total} tokens "
    "({pct}% of {window_k}k) in this subagent's own context — hard threshold "
    "exceeded. Stop, emit <handoff reason=\"context-limit\"> and return "
    "immediately — do NOT compact.</context-usage>"
)

DEFAULT_SOFT = 100_000
DEFAULT_HARD = 160_000
DEFAULT_WINDOW = 300_000
DEFAULT_DEBUG_LOG = os.path.join(tempfile.gettempdir(), "claude-compact-sensor.log")

# The compact script named in the hard-tier reminder. Windows uses the Python
# sender (psmux); macOS / Linux use the bash sender (tmux).
COMPACT_SCRIPT_HINT = (
    "~/.claude/bin/auto-compact.py" if os.name == "nt"
    else "~/.claude/bin/auto-compact.sh"
)


def _debug_log(message: str) -> None:
    if os.environ.get("CLAUDE_COMPACT_DEBUG") != "1":
        return
    path = os.environ.get("CLAUDE_COMPACT_DEBUG_FILE", DEFAULT_DEBUG_LOG)
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(message + "\n")
    except OSError:
        pass


def subagent_transcript_path(transcript_path: str, agent_id: str) -> Optional[str]:
    """Return the subagent's own transcript path, or None.

    In a subagent, hook input carries agent_id, but transcript_path still
    names the main session's transcript. Claude Code keeps each subagent's
    transcript at <session>/subagents/agent-<agent_id>.jsonl next to the
    main <session>.jsonl. This layout is not documented, so the caller must
    check that the file exists.
    """
    safe = re.sub(r"[^A-Za-z0-9_-]", "", agent_id or "")
    if not safe or not transcript_path:
        return None
    base = Path(transcript_path)
    return str(base.with_suffix("") / "subagents" / ("agent-%s.jsonl" % safe))


def render_reminder(tier: str, total: int, window: int,
                    subagent: bool = False) -> str:
    """Build the reminder XML for a given tier. Returns '' for 'under'.

    A subagent gets only the hard tier: it cannot compact, so the soft tier
    has nothing for it to do.
    """
    if tier == "under" or (subagent and tier == "soft"):
        return ""
    pct = round(100 * total / window) if window > 0 else 0
    window_k = window // 1000
    if subagent:
        fmt = _SUBAGENT_HARD_TEMPLATE
    else:
        fmt = _SOFT_TEMPLATE if tier == "soft" else _HARD_TEMPLATE
    return fmt.format(
        total=total, pct=pct, window_k=window_k, script=COMPACT_SCRIPT_HINT
    )


def _env_int(name: str, default: int) -> int:
    """Read an integer from an environment variable, or return default."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def main() -> int:
    try:
        raw = sys.stdin.read()
    except Exception:
        return 0
    if not raw.strip():
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return 0
    if not isinstance(payload, dict):
        return 0

    transcript_path = payload.get("transcript_path")
    event_name = payload.get("hook_event_name", "")
    if not transcript_path:
        return 0

    # In a subagent, transcript_path names the main session's transcript, so
    # its usage is the parent's. Measure the subagent's own transcript, and
    # stay silent when it cannot be found: a parent's number must never make
    # a subagent stop.
    agent_id = payload.get("agent_id")
    subagent = bool(agent_id)
    if subagent:
        own = subagent_transcript_path(transcript_path, str(agent_id))
        if not own or not Path(own).is_file():
            _debug_log(f"event={event_name} agent_id={agent_id} "
                       "subagent transcript not found; silent")
            return 0
        transcript_path = own

    total = parse_last_assistant_usage(transcript_path)
    if total is None:
        return 0

    soft = _env_int("CLAUDE_COMPACT_SOFT", DEFAULT_SOFT)
    hard = _env_int("CLAUDE_COMPACT_HARD", DEFAULT_HARD)
    window = _env_int("CLAUDE_COMPACT_WINDOW", DEFAULT_WINDOW)

    tier = compute_tier(total, soft, hard)
    _debug_log(
        f"event={event_name} role={'subagent' if subagent else 'main'} "
        f"total={total} soft={soft} hard={hard} tier={tier}"
    )
    reminder = render_reminder(tier, total, window, subagent)
    if not reminder:
        return 0
    output = {
        "hookSpecificOutput": {
            "hookEventName": event_name,
            "additionalContext": reminder,
        }
    }
    sys.stdout.write(json.dumps(output))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)
