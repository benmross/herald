"""An empty tool list means no tools, offline.

A caller that wants one quick answer from its prompt got a session with every
tool: `allowed_tools=[]` fell through as if nothing had been said. Such a call
once searched the whole home folder and hit its time limit.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from herald import claude_accounts, think  # noqa: E402


class NoTools(unittest.TestCase):
    def command(self, allowed):
        seen = []

        def process(engine, cmd, prompt, **kwargs):
            seen.extend(cmd)
            return (0, {}, 0, "", "", False)
        with mock.patch.object(claude_accounts, "enabled", return_value=False), \
                mock.patch.object(think, "_run_process", side_effect=process):
            think._run_claude("request", model="opus", effort="low", cwd=ROOT, timeout=1,
                              idle_timeout=1, allowed_tools=allowed, append_system_prompt=None,
                              json_schema=None, resume=None, permission_mode="plan", add_dirs=None)
        return seen

    def test_an_empty_list_removes_every_tool(self):
        cmd = self.command([])
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertTrue(cmd[cmd.index("--tools") + 2].startswith("--"))

    def test_readonly_scope_cannot_restore_file_access(self):
        with mock.patch.object(think, "agent_scope") as scope:
            scope.get.return_value = {"readonly": True}
            cmd = self.command([])
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertNotIn("Read,Glob,Grep", cmd)

    def test_saying_nothing_leaves_the_tools_alone(self):
        self.assertNotIn("--tools", self.command(None))

    def test_codex_is_refused_rather_than_run_with_its_shell(self):
        r = subprocess.run([sys.executable, str(ROOT / "bin/herald"), "think", "--engine", "codex",
                            "--no-tools", "x"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("claude or kiro", r.stderr)


if __name__ == "__main__":
    unittest.main()
