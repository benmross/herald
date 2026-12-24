"""Herald's own profile for the Claude sessions it starts, offline.

`think.herald_profile_args()` decides what a background session Herald starts
reads before its first message: Herald's short system prompt instead of
Claude Code's, a fixed tool list, and a settings file that drops bundled and
synced skills and the worktree requirement. `think.claude_permission_mode()`
decides the starting permission mode, shared with bin/herald-brain.

Nothing here launches an engine.
"""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))

from herald import think  # noqa: E402


def _config(settings: dict):
    return mock.patch.object(think.config, "get", side_effect=lambda k, d=None: settings.get(k, d))


class SessionProfile(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        patcher = mock.patch.object(think.config, "HOME", pathlib.Path(self.home.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_default_profile_replaces_prompt_tools_and_settings(self):
        with _config({}):
            args = think.herald_profile_args()
        prompt = args[args.index("--system-prompt") + 1]
        self.assertTrue(prompt.startswith("You are Herald"))
        self.assertNotIn("{host}", prompt)
        tools = args[args.index("--tools") + 1].split(",")
        self.assertEqual(tuple(tools), think.HERALD_PROFILE_TOOLS)
        self.assertNotIn("Agent", tools, "workers are the only way to delegate")
        with _config({"engines.delegation.enabled": False}):
            native = think.herald_profile_args()
        self.assertIn("Agent", native[native.index("--tools") + 1].split(","))
        self.assertNotIn("SendUserFile", tools)
        self.assertNotIn("EnterWorktree", tools)
        self.assertIn("--strict-mcp-config", args)
        settings = json.loads(pathlib.Path(args[args.index("--settings") + 1]).read_text())
        self.assertEqual(settings["worktree"]["bgIsolation"], "none")
        self.assertTrue(settings["disableBundledSkills"])
        self.assertFalse(settings["syncClaudeAiSkills"])
        self.assertFalse(settings["syncClaudeAiPlugins"])

    def test_where_the_person_reads_is_filled_in(self):
        with _config({}):
            tg = think.herald_profile_args("telegram")
            bg = think.herald_profile_args()
        tg_prompt, bg_prompt = (a[a.index("--system-prompt") + 1] for a in (tg, bg))
        self.assertNotIn("{where}", tg_prompt + bg_prompt)
        self.assertIn("through Telegram", tg_prompt)
        self.assertIn("Claude app", bg_prompt)

    def test_variadic_tools_is_followed_by_a_single_valued_option(self):
        # --tools takes several values; a prompt right after it would be eaten.
        with _config({}):
            args = think.herald_profile_args()
        self.assertTrue(args[args.index("--tools") + 2].startswith("--"))

    def test_stock_profile_adds_nothing(self):
        with _config({"engines.claude.session_profile": "default"}):
            self.assertEqual(think.herald_profile_args(), [])

    def test_prompt_names_no_person(self):
        text = (pathlib.Path(think.config.ROOT) / "config" / "claude-session-prompt.md").read_text()
        self.assertNotRegex(text, r"\bBen\b|rosserver|UMD")


class PermissionMode(unittest.TestCase):
    def test_explicit_setting_wins(self):
        with _config({"engines.claude.permission_mode": "plan"}):
            self.assertEqual(think.claude_permission_mode("brain"), "plan")

    def test_engine_mode_decides_otherwise(self):
        for mode, expected in (("herald", "bypassPermissions"), ("auto", "auto")):
            with _config({}), mock.patch("herald.safety.engine_mode", return_value=mode):
                self.assertEqual(think.claude_permission_mode("brain"), expected)


if __name__ == "__main__":
    unittest.main()
