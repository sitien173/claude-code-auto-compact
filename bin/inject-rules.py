#!/usr/bin/env python3
"""SessionStart hook: inject the auto-compact behavioral rules.

Runs every session (and after a compaction), so the user never has to
hand-edit ~/.claude/CLAUDE.md.

The rules must reference the compact script by ABSOLUTE path: the injected
text is plain model context and does not undergo ${CLAUDE_PLUGIN_ROOT}
expansion, so the path is resolved here at runtime.

* macOS / Linux: the rule invokes bin/auto-compact.sh (tmux).
* Windows: the rule invokes bin/auto-compact.py (psmux) with this exact Python
  interpreter. Paths use forward slashes so the command works unchanged in
  Git Bash and PowerShell (PowerShell needs the & call operator in front).

Output: a hookSpecificOutput.additionalContext JSON blob on stdout. Silent
no-op on any failure: a hook must never break the session.
"""
import json
import os
import sys
from pathlib import Path

# Volume ceiling in the rule text, in tokens. CLAUDE_COMPACT_CEILING overrides
# it. Keep CLAUDE_COMPACT_SOFT and CLAUDE_COMPACT_HARD (context-sensor.py)
# below the ceiling, or the sensor asks for a compact first.
DEFAULT_CEILING = 180_000


def ceiling_tokens() -> int:
    """Return the volume ceiling from CLAUDE_COMPACT_CEILING, or the default.

    Accepts "300000", "300_000" and "300,000". A missing, invalid, or
    non-positive value gives DEFAULT_CEILING.
    """
    raw = os.environ.get("CLAUDE_COMPACT_CEILING", "")
    raw = raw.strip().replace("_", "").replace(",", "")
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_CEILING
    return value if value > 0 else DEFAULT_CEILING


def ceiling_rule(tokens: int) -> str:
    """Return trigger 1 of the rule text for a ceiling of tokens."""
    short = "%dk" % round(tokens / 1000) if tokens >= 1000 else str(tokens)
    if tokens == DEFAULT_CEILING:
        why = ("This is the prompt-cache break-even point, NOT a fraction of\n"
               "   the window — large context windows are not a reason to ride higher.")
    else:
        why = ("The user set this ceiling with CLAUDE_COMPACT_CEILING. A larger\n"
               "   context window is not a reason to ride higher.")
    return ("1. **Volume ceiling (~%s tokens):** when the active context crosses roughly\n"
            "   {:,} tokens. %s" % (short, why)).format(tokens)


def compact_command(root: Path, windows: bool) -> str:
    """Return the command line that runs the compact script."""
    if windows:
        py = Path(sys.executable).as_posix()
        script = (root / "bin" / "auto-compact.py").as_posix()
        return '"%s" "%s"' % (py, script)
    return str(root / "bin" / "auto-compact.sh")


def build_rules(script: str, windows: bool, ceiling: int = DEFAULT_CEILING) -> str:
    trigger_volume = ceiling_rule(ceiling)
    rules = f"""<auto-compact-plugin>
# Auto-compact

Checkpoint the conversation by running `{script}` ("the compact script").
Compact strictly on volume and major phase shifts, NOT on arbitrary task
counts — compacting too early wastes prompt-cache economics.

Trigger the compact script ONLY at these moments:
{trigger_volume}
2. **Major phase shifts:** immediately after a plan is finalized (not between
   spec and plan), or after closing a development loop (feature branch finished,
   major bug resolved). Not after trivial sub-tasks.

Invoke:
    {script} "<summary_with_preservations>" ["<continuation>"]

- `<summary_with_preservations>`: dictate what must survive — files touched,
  branch/PR, open decisions, architectural constraints, RED/GREEN test state.
  An active instruction, not a passive recap.
- `<continuation>`: pass when work remains (e.g. "start next phase"); omit when
  the session is done.

Discipline:
- Never ask permission. When a trigger applies, just run the script.
- The call ends the turn. No further tool calls — anything else must travel in
  `<continuation>` or it races with /compact and gets wiped.
- Don't compact at the end of a session with no next task.

# Context-aware compact

A hook injects `<context-usage>` when usage crosses a threshold:
1. No tag → keep working.
2. Soft tier (no `status`) → finish the sub-task, then run the compact script
   at the next natural stop.
3. Hard tier (`status="critical"`) → stop before the next tool call and run the
   compact script now with a rich summary (+ continuation arg if useful).
If you already ran the compact script this turn, ignore further reminders until
it processes.

# Subagent handoff

If you are a subagent (spawned via the Task tool) and see
`<context-usage status="critical">`, do NOT compact — your context is ephemeral.
Stop and return a `<handoff>` as your final output with: done, remaining,
findings, next-step (exact file/function/command), files-touched.
</auto-compact-plugin>"""
    if windows:
        rules = rules.replace(
            "</auto-compact-plugin>",
            "\n# Windows\n\n"
            "Claude Code must run inside a psmux pane. In the PowerShell tool, put\n"
            "the call operator in front: & " + script + " \"<summary>\"\n"
            "</auto-compact-plugin>",
        )
    return rules


def main() -> int:
    env_root = os.environ.get("CLAUDE_PLUGIN_ROOT")
    root = Path(env_root) if env_root else Path(__file__).resolve().parent.parent
    windows = os.name == "nt"
    rules = build_rules(compact_command(root, windows), windows, ceiling_tokens())
    out = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": rules,
        }
    }
    sys.stdout.write(json.dumps(out))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)
