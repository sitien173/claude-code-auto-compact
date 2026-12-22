import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent / "bin"
SENDER = BIN / "auto-compact.py"
INJECT = BIN / "inject-rules.py"
MARK = "\N{HEAVY RIGHT-POINTING ANGLE QUOTATION MARK ORNAMENT}"


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _clean_env(**extra):
    env = {k: v for k, v in os.environ.items()
           if k not in ("TMUX", "TMUX_PANE", "AUTO_COMPACT_DETACHED")}
    env.update(extra)
    return env


class TestHelpers(unittest.TestCase):
    def setUp(self):
        self.mod = _load(SENDER, "auto_compact")

    def test_prompt_visible_in_tail(self):
        cap = "old\n" * 20 + MARK + " \n\n\n"
        self.assertTrue(self.mod.prompt_visible(cap, self.mod.PROMPT_MARKER_DEFAULT))

    def test_prompt_outside_tail_is_ignored(self):
        cap = MARK + "\n" + "x\n" * 10
        self.assertFalse(self.mod.prompt_visible(cap, self.mod.PROMPT_MARKER_DEFAULT))

    def test_idle_needs_prompt_and_no_busy_footer(self):
        busy = "x\n" + MARK + "\n  auto mode on - esc to interrupt\n"
        idle = "x\n" + MARK + "\n  auto mode on\n"
        m = self.mod
        self.assertFalse(m.is_idle(busy, MARK, m.BUSY_MARKER_DEFAULT))
        self.assertTrue(m.is_idle(idle, MARK, m.BUSY_MARKER_DEFAULT))
        self.assertFalse(m.is_idle("no prompt here\n", MARK, m.BUSY_MARKER_DEFAULT))

    def test_chunks_and_normalize(self):
        m = self.mod
        self.assertEqual(m.chunks("abcdefg", 3), ["abc", "def", "g"])
        self.assertEqual(m.chunks("", 3), [])
        self.assertEqual(m.normalize_text("a\r\nb\nc\rd"), "a b c d")

    def test_split_state(self):
        m = self.mod
        self.assertEqual(m.split_state("9|s|%1|7|1"), ("9|s|%1|7", True))
        self.assertEqual(m.split_state("9|s|%1|7|0"), ("9|s|%1|7", False))
        self.assertEqual(m.split_state(""), ("", False))

    def test_state_file_matches_shell_key(self):
        path = self.mod.state_file_for("%12", "/tmp")
        self.assertEqual(path.name, "auto-compact.tmux-_12.last")
        path = self.mod.state_file_for("%1", "/tmp", server_pid="25872_")
        self.assertEqual(path.name, "auto-compact.tmux-25872__1.last")

    def test_debounce_inside_and_outside_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "s.last"
            self.assertIsNone(self.mod.debounce_check(state, 1000, 300))
            state.write_text("1000", encoding="ascii")
            self.assertEqual(self.mod.debounce_check(state, 1100, 300), 100)
            self.assertIsNone(self.mod.debounce_check(state, 1300, 300))
            self.assertIsNone(self.mod.debounce_check(state, 1100, 0))

    def test_env_float_fallbacks(self):
        os.environ.pop("AC_TEST_A", None)
        os.environ["AC_TEST_B"] = "1.5"
        try:
            self.assertEqual(self.mod.env_float("AC_TEST_A", 9.0, "AC_TEST_B"), 1.5)
            os.environ["AC_TEST_A"] = "bad"
            self.assertEqual(self.mod.env_float("AC_TEST_A", 9.0), 9.0)
        finally:
            os.environ.pop("AC_TEST_A", None)
            os.environ.pop("AC_TEST_B", None)


@unittest.skipUnless(os.name == "nt", "Windows sender path only")
class TestNotInMux(unittest.TestCase):
    def test_skips_outside_psmux(self):
        proc = subprocess.run(
            [sys.executable, str(SENDER), "summary"],
            capture_output=True, text=True, env=_clean_env(), timeout=10,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("not running inside psmux/tmux", proc.stderr)


class TestInjectRules(unittest.TestCase):
    def test_emits_rules_with_script_path(self):
        proc = subprocess.run(
            [sys.executable, str(INJECT)], capture_output=True, text=True,
            env=_clean_env(CLAUDE_PLUGIN_ROOT=str(BIN.parent)), timeout=10,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("<auto-compact-plugin>", ctx)
        self.assertIn("\n# Auto-compact\n", ctx)  # body is not indented
        name = "auto-compact.py" if os.name == "nt" else "auto-compact.sh"
        self.assertIn(name, ctx)

    def _rules(self, **extra):
        proc = subprocess.run(
            [sys.executable, str(INJECT)], capture_output=True, text=True,
            env=_clean_env(CLAUDE_PLUGIN_ROOT=str(BIN.parent), **extra), timeout=10,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]

    def test_ceiling_default(self):
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_COMPACT_CEILING"}
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            ctx = self._rules()
        self.assertIn("(~180k tokens)", ctx)
        self.assertIn("180,000 tokens. This is the prompt-cache break-even", ctx)

    def test_ceiling_from_env(self):
        ctx = self._rules(CLAUDE_COMPACT_CEILING="300_000")
        self.assertIn("(~300k tokens)", ctx)
        self.assertIn("300,000 tokens. The user set this ceiling", ctx)
        self.assertNotIn("180,000", ctx)

    def test_ceiling_invalid_falls_back(self):
        for raw in ("abc", "0", "-5"):
            self.assertIn("180,000 tokens.", self._rules(CLAUDE_COMPACT_CEILING=raw))


MUX = shutil.which("psmux") or shutil.which("tmux")

CHILD = """import os, sys, time
try:
    import msvcrt
    def key_waiting(): return msvcrt.kbhit()
except ImportError:
    import select
    def key_waiting(): return bool(select.select([sys.stdin], [], [], 0)[0])
out = sys.argv[1]
def w(s):
    with open(out, 'a', encoding='utf-8') as fh:
        fh.write(s + '\\n')
w('ENV ' + os.environ.get('TMUX', '') + '|' + os.environ.get('TMUX_PANE', ''))
def busy(secs):
    end = time.time() + secs
    while time.time() < end:
        sys.stdout.write('* Working\\n' + MARK + '\\n  esc to interrupt\\n'); sys.stdout.flush()
        if key_waiting():
            w('EARLY')
            return
        time.sleep(0.3)
for _ in range(2):
    busy(3)
    sys.stdout.write('\\n' * 15 + MARK + ' \\n  idle\\n'); sys.stdout.flush()
    w('GOT ' + input())
time.sleep(60)
""".replace("MARK", repr(MARK))


@unittest.skipUnless(
    MUX and os.environ.get("AUTO_COMPACT_MUX_TEST") == "1",
    "set AUTO_COMPACT_MUX_TEST=1 with psmux/tmux on PATH",
)
class TestEndToEnd(unittest.TestCase):
    """Drives a scratch psmux/tmux session; never the caller's own pane."""

    SESSION = "auto-compact-selftest"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.out = os.path.join(self.tmp, "out.txt")
        child = os.path.join(self.tmp, "child.py")
        with open(child, "w", encoding="utf-8") as fh:
            fh.write(CHILD)
        subprocess.run([MUX, "kill-session", "-t", self.SESSION], capture_output=True)
        subprocess.run(
            [MUX, "new-session", "-d", "-s", self.SESSION, "--",
             sys.executable, child, self.out],
            check=True, capture_output=True, timeout=15,
        )
        for _ in range(50):
            if os.path.exists(self.out):
                break
            time.sleep(0.1)
        time.sleep(1)

    def tearDown(self):
        subprocess.run([MUX, "kill-session", "-t", self.SESSION], capture_output=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sends_compact_then_continuation(self):
        with open(self.out, encoding="utf-8") as fh:
            first = fh.readline().strip()
        tmux_env, pane = first[len("ENV "):].split("|")
        env = _clean_env(
            TMUX=tmux_env, TMUX_PANE=pane, TMP=self.tmp, TEMP=self.tmp,
            TMPDIR=self.tmp, AUTO_COMPACT_TMUX=MUX, AUTO_COMPACT_FORCE_PY="1",
            AUTO_COMPACT_CONTINUATION_START_SECS="1",
        )
        proc = subprocess.run(
            [sys.executable, str(SENDER), "/x summary", "go on"],
            capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertIn("detached to background", proc.stdout)
        deadline = time.time() + 20
        lines = []
        while time.time() < deadline:
            with open(self.out, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
            if len(lines) >= 3:
                break
            time.sleep(0.5)
        # No key may arrive while the fake session is busy.
        self.assertEqual(lines[1:3], ["GOT /compact /x summary", "GOT go on"])

        again = subprocess.run(
            [sys.executable, str(SENDER), "again"],
            capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertIn("debounce", again.stdout)

    def test_stops_when_pane_goes_away(self):
        with open(self.out, encoding="utf-8") as fh:
            first = fh.readline().strip()
        tmux_env, pane = first[len("ENV "):].split("|")
        log = os.path.join(self.tmp, "worker.log")
        env = _clean_env(
            TMUX=tmux_env, TMUX_PANE=pane, TMP=self.tmp, TEMP=self.tmp,
            TMPDIR=self.tmp, AUTO_COMPACT_TMUX=MUX, AUTO_COMPACT_FORCE_PY="1",
            AUTO_COMPACT_LOG=log, AUTO_COMPACT_IDLE_TIMEOUT_SECS="15",
        )
        proc = subprocess.run(
            [sys.executable, str(SENDER), "never sent"],
            capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertIn("detached to background", proc.stdout)
        # Kill the target while the worker waits for idle. A stale TMUX can
        # make psmux resolve the pane id on another server; the worker must
        # notice the identity change and stop instead of typing there.
        subprocess.run([MUX, "kill-session", "-t", self.SESSION], capture_output=True)
        deadline = time.time() + 20
        text = ""
        while time.time() < deadline:
            if os.path.exists(log):
                with open(log, encoding="utf-8") as fh:
                    text = fh.read()
                if text:
                    break
            time.sleep(0.5)
        self.assertNotIn("sent /compact", text)
        self.assertTrue("stopped:" in text or "did not become idle" in text, text)

    def test_leaves_copy_mode_before_typing(self):
        # In copy mode the multiplexer gives keys to copy mode, not to the
        # program, and capture-pane still shows the idle prompt.
        with open(self.out, encoding="utf-8") as fh:
            first = fh.readline().strip()
        tmux_env, pane = first[len("ENV "):].split("|")
        log = os.path.join(self.tmp, "worker.log")
        env = _clean_env(
            TMUX=tmux_env, TMUX_PANE=pane, TMP=self.tmp, TEMP=self.tmp,
            TMPDIR=self.tmp, AUTO_COMPACT_TMUX=MUX, AUTO_COMPACT_FORCE_PY="1",
            AUTO_COMPACT_LOG=log, AUTO_COMPACT_CONTINUATION_START_SECS="1",
        )
        subprocess.run([MUX, "copy-mode", "-t", self.SESSION],
                       check=True, capture_output=True, timeout=15)
        proc = subprocess.run(
            [sys.executable, str(SENDER), "/x summary", "go on"],
            capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertIn("detached to background", proc.stdout)
        deadline = time.time() + 20
        lines = []
        while time.time() < deadline:
            with open(self.out, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
            if len(lines) >= 3:
                break
            time.sleep(0.5)
        self.assertEqual(lines[1:3], ["GOT /compact /x summary", "GOT go on"])
        with open(log, encoding="utf-8") as fh:
            self.assertIn("left copy mode", fh.read())


if __name__ == "__main__":
    unittest.main()
