"""/app: moving a Telegram topic's Claude conversation to the Claude app, offline.

A Telegram turn is a `claude -p` process that Remote Control cannot attach
to. /app lets the topic go of the conversation and resumes the same session as
a background session with Remote Control (lib/herald/rcresume.py). These
tests stub the launch; nothing here starts an engine.
"""

from __future__ import annotations

import pathlib
import sys
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from herald import rcresume  # noqa: E402

sys.path.insert(0, str(ROOT / "tests"))
import surface_harness as harness  # noqa: E402


class ImmediateThread:
    def __init__(self, target=None, **_):
        self.target = target

    def start(self):
        self.target()


class MoveToApp(unittest.TestCase):
    def setUp(self):
        self.mod = harness.Conversation()
        harness.reset_core(self)
        harness.guard_network(self)
        self.sent: list[str] = []
        for name, value in (
                ("send", lambda address, text, **kw: self.sent.append(text) or [len(self.sent)]),
                ("_checkpoint", lambda state: None),
                ("_remember_turn", mock.Mock()),
                ("tgturns", mock.Mock()),
                ("threading", types.SimpleNamespace(Thread=ImmediateThread))):
            patcher = mock.patch.object(self.mod, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ts = {"engine": "claude", "session_id": "abc-123", "turns": 4,
                   "model": "opus", "topic_name": "Bubble Wrap release"}

    def move(self, raw="", busy=False, pv=None, result=None, error=None):
        active = [{"service": "telegram", "key": "k"}] if busy else []
        launch = mock.Mock(return_value=result or {"id": "deadbeef", "name": "x", "link": "https://claude.ai/code/s"},
                           side_effect=error)
        with mock.patch.object(self.mod.activity, "active", return_value=active), \
                mock.patch.object(rcresume, "move_to_app", launch):
            self.mod._move_to_app({}, "k", harness.message("/app", chat=1, mid=9), self.ts, pv, raw)
        return launch

    def test_moves_the_session_and_detaches_the_topic(self):
        launch = self.move()
        launch.assert_called_once_with("abc-123", "bubble-wrap-release", model="opus", effort=None)
        self.assertIsNone(self.ts["session_id"])
        self.assertEqual(self.ts["handoff_from"], "abc-123")
        self.assertEqual(self.ts["moved_to_app"], {"abc-123": "bubble-wrap-release"})
        self.assertIn("https://claude.ai/code/s", self.sent[-1])

    def test_a_typed_name_wins(self):
        launch = self.move("Release Work")
        self.assertEqual(launch.call_args.args[1], "release-work")

    def test_refuses_while_a_turn_runs(self):
        launch = self.move(busy=True)
        launch.assert_not_called()
        self.assertEqual(self.ts["session_id"], "abc-123")

    def test_refuses_other_engines_and_empty_topics(self):
        self.ts["engine"] = "codex"
        self.move().assert_not_called()
        self.ts.update(engine="claude", session_id=None)
        self.move().assert_not_called()

    def test_refuses_private(self):
        self.move(pv={"scratch": "/tmp/x"}).assert_not_called()
        self.assertEqual(self.ts["session_id"], "abc-123")

    def test_a_failed_launch_says_how_to_continue_here(self):
        self.move(error=RuntimeError("boom"))
        self.assertIn("/resume abc-123", self.sent[-1])

    def test_a_reply_does_not_resume_a_moved_conversation(self):
        self.ts.update(session_id=None, moved_to_app={"abc-123": "x"})
        row = {"topic": "k", "session_id": "abc-123"}
        with mock.patch.object(self.mod.tgsessions, "lookup", return_value=row), \
                mock.patch.object(self.mod.db, "session"):
            target = self.mod._reply_target(harness.message("back", chat=1, reply_to=5), "k", self.ts)
        self.assertIsNone(target)


class Names(unittest.TestCase):
    def test_names_are_session_safe(self):
        self.assertEqual(rcresume.app_name("Loop Sim!", "x"), "loop-sim")
        self.assertEqual(rcresume.app_name("", "Bubble Wrap release"), "bubble-wrap-release")
        self.assertEqual(rcresume.app_name("", ""), "telegram")


if __name__ == "__main__":
    unittest.main()
