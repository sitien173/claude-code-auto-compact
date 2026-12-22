import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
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

    def test_state_file_matches_shell_key(self):
        path = self.mod.state_file_for("%12", "/tmp")
        self.assertEqual(path.name, "auto-compact.tmux-_12.last")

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


MUX = shutil.which("psmux") or shutil.which("tmux")

CHILD = """import os, sys, time
out = sys.argv[1]
def w(s):
    with open(out, 'a', encoding='utf-8') as fh:
        fh.write(s + '\\n')
w('ENV ' + os.environ.get('TMUX', '') + '|' + os.environ.get('TMUX_PANE', ''))
for _ in range(2):
    sys.stdout.write(MARK + ' ready\\n'); sys.stdout.flush()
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
        self.assertEqual(lines[1:3], ["GOT /compact /x summary", "GOT go on"])

        again = subprocess.run(
            [sys.executable, str(SENDER), "again"],
            capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertIn("debounce", again.stdout)


if __name__ == "__main__":
    unittest.main()
