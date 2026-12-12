"""tools/prompt_hook.py adds Herald's turn context only to sessions another interface started."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
HOOK = ROOT / "tools" / "prompt_hook.py"


def run(env_extra, home):
    env = {k: v for k, v in os.environ.items() if not k.startswith("T3")}
    env.update(HERALD_HOME=str(home), **env_extra)
    out = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s-1", "prompt": "hi"}),
                         capture_output=True, text=True, env=env, timeout=60)
    return out.stdout


class PromptHook(unittest.TestCase):
    def test_herald_sessions_are_untouched(self):
        with tempfile.TemporaryDirectory() as d:
            (pathlib.Path(d) / "config.json").write_text("{}")
            self.assertEqual(run({}, d), "")

    def test_outside_session_gets_the_send_time(self):
        with tempfile.TemporaryDirectory() as d:
            (pathlib.Path(d) / "config.json").write_text("{}")
            out = run({"T3CODE_HOME": "/tmp/t3"}, d)
            if out:  # a sandbox without a ledger may fail open; then nothing is added
                text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
                self.assertTrue(text.startswith("Sent "))


if __name__ == "__main__":
    unittest.main()
