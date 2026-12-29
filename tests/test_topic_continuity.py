"""Renewal continues a topic's work, /new abandons it, Auto moves it on a limit."""
import contextlib
import importlib.machinery
import importlib.util
import json
import pathlib
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from herald import handoff, routing, transcripts  # noqa: E402


def _bridge():
    sys.path.insert(0, str(ROOT / "tests"))
    import surface_harness
    return surface_harness.Conversation()


class Renewal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tg = _bridge()

    def test_context_share_renews_and_missing_telemetry_keeps_the_ceiling(self):
        ts = {"session_id": "a", "turns": 3, "last_ts": time.time(),
              "context_tokens": 800_000, "context_window": 1_000_000}
        self.assertIn("context", self.tg.should_rotate(ts))
        ts.update(context_tokens=100_000)
        self.assertIsNone(self.tg.should_rotate(ts))
        ts.update(context_tokens=None, context_window=None, turns=self.tg.MAX_TURNS)
        self.assertIn("turns", self.tg.should_rotate(ts))

    def test_an_idle_gap_renews_only_when_configured(self):
        ts = {"session_id": "a", "turns": 3, "last_ts": time.time() - 3 * 3600}
        settings = {"telegram.idle_rotate_hours": None, "telegram.general_idle_rotate_hours": 5}
        get = lambda path, default=None: settings.get(path, default)  # noqa: E731
        with mock.patch.object(self.tg.config, "get", side_effect=get):
            self.assertIsNone(self.tg.should_rotate(ts))
            self.assertIsNone(self.tg.should_rotate(ts, is_general=True))
            settings["telegram.idle_rotate_hours"] = 2
            self.assertIn("hours since", self.tg.should_rotate(ts))
            settings["telegram.general_idle_rotate_hours"] = 0
            self.assertIsNone(self.tg.should_rotate(ts, is_general=True))

    def test_a_handoff_clears_the_old_sessions_size_and_keeps_its_work(self):
        ts = {"session_id": "a", "turns": 9, "context_tokens": 9, "context_window": 10,
              "work": {"request": "build it"}}
        self.tg._hand_off(ts, "a", self.tg.handoff.explain("context at 90%"))
        self.assertEqual((ts["handoff_from"], ts["session_id"], ts["turns"]), ("a", None, 0))
        self.assertIsNone(ts.get("context_window"))
        self.assertEqual(ts["work"]["request"], "build it")
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE telegram_sessions(session_id, engine, model, turns)")
        con.execute("INSERT INTO telegram_sessions VALUES('a', 'claude', 'opus', 8)")
        event = handoff.shown(con, ts, "\n## Work\n")
        self.assertEqual(event["reason"], "The last session had used 90% of its context.")
        self.assertEqual(event["text"], "## Work")
        self.assertEqual({k: event["last"][k] for k in ("engine", "model", "turns", "tokens", "window")},
                         {"engine": "claude", "model": "opus", "turns": 9, "tokens": 9, "window": 10})
        ts["handoff_from"] = "b"
        self.assertEqual(handoff.shown(con, ts, "")["reason"], "The last session ended.", "another session's reason")
        ts["handoff_from"] = None
        self.assertIsNone(handoff.shown(con, ts, ""), "nothing handed over, nothing shown")

    def test_the_session_after_new_reads_the_old_turns_but_not_its_work(self):
        ts = {"handoff_from": "a", "handoff_after_new": True, "scratch": "x"}
        with mock.patch.object(self.tg._snapshot(), "orientation", return_value="card"), \
                mock.patch.object(self.tg.handoff, "absorb") as absorb, \
                mock.patch.object(self.tg.handoff, "brief", return_value="") as brief, \
                mock.patch.object(self.tg.handoff, "shown", return_value=None), \
                mock.patch.object(self.tg.db, "session", return_value=contextlib.nullcontext()):
            self.tg.orientation_for(ts, True)
        absorb.assert_not_called()
        self.assertEqual(brief.call_args.args[1], "a")
        self.assertTrue(brief.call_args.kwargs["after_new"])

    def test_a_switch_right_after_new_keeps_the_pre_new_label(self):
        ts = {"handoff_from": "a", "handoff_after_new": True, "session_id": None}
        self.tg._hand_off(ts, None, "x")
        self.assertTrue(ts["handoff_after_new"])
        self.tg._hand_off(ts, "b", "x")
        self.assertNotIn("handoff_after_new", ts)


class Work(unittest.TestCase):
    def test_outcomes_keep_paths_and_command_names_not_arguments(self):
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / "s.jsonl"
            lines = [{"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Write", "input": {"file_path": "/a.py", "content": "x"}},
                {"type": "tool_use", "name": "Bash", "input": {"command": "git commit -m secret && ls"}},
                {"type": "tool_use", "name": "Bash", "input": {"command": "cat f | herald act email --x"}}]}}]
            path.write_text("\n".join(json.dumps(x) for x in lines))
            done = transcripts.outcomes(path)
        self.assertEqual(done, {"files": ["/a.py"], "actions": ["git commit", "herald act email"]})

    def test_codex_outcomes_read_its_own_shapes(self):
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / "rollout-x.jsonl"
            lines = [{"type": "response_item", "payload": {"type": "custom_tool_call",
                      "input": "*** Begin Patch\n*** Update File: /b.py\n"}},
                     {"type": "response_item", "payload": {"type": "custom_tool_call",
                      "input": 'text( await tools.exec_command({cmd:"git push origin main"}))'}}]
            path.write_text("\n".join(json.dumps(x) for x in lines))
            self.assertEqual(transcripts.outcomes(path),
                             {"files": ["/b.py"], "actions": ["git push"]})

    def test_the_brief_carries_the_work_and_withholds_approval(self):
        con = sqlite3.connect(":memory:")
        text = handoff.brief(con, None, 0, {"request": "ship", "files": ["/a"], "actions": []})
        self.assertIn("ship", text)
        self.assertIn("/a", text)
        self.assertIn("approvals do not carry over", text)

    def test_with_nothing_to_carry_the_brief_is_empty(self):
        self.assertEqual(handoff.brief(sqlite3.connect(":memory:"), None), "")


class Auto(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.execute("CREATE TABLE facts (source, kind, external_id, data)")
        self.now = time.time()

    def _reading(self, engine, used, resets, sampled=None):
        self.con.execute("INSERT INTO facts VALUES ('subscription_usage','snapshot',?,?)", (engine, json.dumps(
            {"sampled_at": sampled or self.now, "windows": [{"used_percent": used, "resets_at": resets}]})))

    def _settings(self, **values):
        base = {"engines.auto.enabled": True, "engines.auto.limit_percent": 99,
                "engines.enabled": ["claude", "codex"], "usage.max_age_minutes": 45, **values}
        return mock.patch.object(routing.config, "get", lambda k, d=None: base.get(k, d))

    def test_a_limit_moves_the_topic_and_ordinary_usage_does_not(self):
        self._reading("claude", 100, self.now + 3600)
        self._reading("codex", 10, self.now + 3600)
        with self._settings():
            self.assertEqual(routing.before_turn(self.con, "claude")[0], "codex")
            self.assertIsNone(routing.before_turn(self.con, "codex"))

    def test_both_at_a_limit_or_a_stale_reading_stays(self):
        self._reading("claude", 100, self.now + 3600)
        self._reading("codex", 100, self.now + 3600)
        with self._settings():
            self.assertIsNone(routing.before_turn(self.con, "claude"))
        self.con.execute("DELETE FROM facts")
        self._reading("claude", 100, self.now + 3600, sampled=self.now - 7200)
        with self._settings():
            self.assertIsNone(routing.before_turn(self.con, "claude"))

    def test_off_pinned_and_single_provider_installs_never_move(self):
        with self._settings(**{"engines.auto.enabled": False}):
            self.assertFalse(routing.enabled({}))
        with self._settings():
            self.assertTrue(routing.enabled({}))
            self.assertFalse(routing.enabled({"pinned": True}))
        with self._settings(**{"engines.enabled": ["codex"]}):
            self.assertFalse(routing.enabled({}))


if __name__ == "__main__":
    unittest.main()
