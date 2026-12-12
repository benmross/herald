"""Engine markers preserve titles and never expose private engine choices."""
import importlib.machinery
import importlib.util
import pathlib
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from herald import tgtopics
from herald.surfaces import Address

sys.path.insert(0, str(ROOT / "tests"))
import surface_harness as harness  # noqa: E402


class Names(unittest.TestCase):
    def test_switch_replaces_the_suffix_without_accumulating_markers(self):
        name = "Research 🔵"
        for engine, dot in tgtopics.DOTS.items():
            name = tgtopics.marked_name(name, engine)
            self.assertEqual(name, "Research " + dot)
            self.assertEqual(tgtopics.marked_name(name, engine), name)

    def test_keeps_internal_emoji_and_fits_the_topic_name_limit(self):
        self.assertEqual(tgtopics.marked_name("Study 🟣 notes", "codex"), "Study 🟣 notes 🔵")
        self.assertEqual(len(tgtopics.marked_name("x" * 128, "kiro")), 128)

    def test_old_root_cannot_undo_a_manual_rename(self):
        ts = {}
        root_reply = {"message_thread_id": 12, "reply_to_message": {
            "message_id": 12, "forum_topic_created": {"name": "Original"}}}
        tgtopics.observe(ts, root_reply)
        self.assertEqual(ts["topic_name"], "Original")
        tgtopics.observe(ts, {"message_thread_id": 12, "forum_topic_edited": {"name": "Renamed"}})
        tgtopics.observe(ts, root_reply)
        tgtopics.observe(ts, {"message_thread_id": 12, "forum_topic_edited": {"icon_custom_emoji_id": ""}})
        self.assertEqual(ts["topic_name"], "Renamed")

    def test_unrelated_root_and_unknown_names_never_get_guessed(self):
        ts = {}
        tgtopics.observe(ts, {"message_thread_id": 12, "reply_to_message": {
            "message_id": 13, "forum_topic_created": {"name": "Other topic"}}})
        rename = Mock()
        tgtopics.sync(ts, "-100123:12", rename, enabled=True, default_engine="claude")
        rename.assert_not_called()

    def test_failed_edit_preserves_the_known_name_for_retry(self):
        ts = {"topic_name": "Study", "engine": "kiro"}
        rename = Mock(return_value=False)
        self.assertFalse(tgtopics.sync(ts, "-100123:12", rename, enabled=True, default_engine="claude"))
        self.assertEqual(ts["topic_name"], "Study")
        rename.return_value = True
        self.assertTrue(tgtopics.sync(ts, "-100123:12", rename, enabled=True, default_engine="claude"))
        self.assertEqual(ts["topic_name"], "Study 🟣")
        rename.assert_called_with("Study 🟣")
        tgtopics.sync(ts, "-100123:12", rename, enabled=True, default_engine="claude")
        self.assertEqual(rename.call_count, 2)

    def test_disabled_feature_and_general_topic_never_edit(self):
        rename = Mock()
        for key, enabled in [("-100123:12", False), ("-100123:main", True), ("-100123:1", True)]:
            tgtopics.sync({"topic_name": "General"}, key, rename, enabled=enabled, default_engine="claude")
        rename.assert_not_called()


class TelegramRename(unittest.TestCase):
    """Telegram's half of a rename: the Bot API call, and what counts as done."""

    def setUp(self):
        self.surface = harness.telegram(self)

    def test_an_unchanged_topic_counts_as_renamed(self):
        self.surface.bot.responses = [{"ok": False, "error_code": 400,
                                       "description": "Bad Request: TOPIC_NOT_MODIFIED"},
                                      {"ok": False, "error_code": 403}]
        address = Address("telegram", -100123, 12)
        self.assertTrue(self.surface.rename(address, "Study 🟣"))
        self.assertFalse(self.surface.rename(address, "Study 🟣"))
        self.assertEqual(self.surface.bot.of("editForumTopic")[0],
                         {"chat_id": -100123, "message_thread_id": 12, "name": "Study 🟣"})

    def test_general_is_never_renamed(self):
        self.assertFalse(self.surface.rename(Address("telegram", -100123, None), "x"))
        self.assertFalse(self.surface.rename(Address("telegram", -100123, 1), "x"))
        self.assertEqual(self.surface.bot.calls, [])


class BridgeNames(unittest.TestCase):
    def setUp(self):
        self.key = "-100123:12"
        self.ts = {"topic_name": "Research", "engine": "claude"}
        self.state = {"threads": {self.key: self.ts}}
        self.mod = harness.reset_core(self, self.state)
        self.surface = harness.telegram(self)

    def test_private_engine_and_renames_do_not_escape_to_saved_state(self):
        self.mod._private[self.key] = {"engine": "kiro", "topic_name": "Private"}
        with patch.object(self.mod.config, "secret", return_value=42):
            edited = harness.inbound({"message": {"chat": {"id": -100123}, "from": {"id": 42},
                "message_thread_id": 12, "forum_topic_edited": {"name": "Private"}}})
        self.mod._sync_topic_name(self.mod._private[self.key], self.key)
        self.mod._observe(edited, self.state)
        self.assertEqual(self.surface.bot.calls, [])
        self.assertEqual(self.ts["topic_name"], "Research")

    def test_successful_noop_does_not_delay_a_later_engine_switch(self):
        self.ts["topic_name"] = "Research 🟠"
        real = self.mod.config.get
        with patch.object(self.mod.config, "get", side_effect=lambda k, d=None:
                          True if k == "telegram.engine_topic_dots" else real(k, d)), \
                patch.object(self.mod.config, "default_engine", return_value="claude"):
            self.mod._sync_topic_name(self.ts, self.key)
            self.ts["engine"] = "codex"
            self.mod._sync_topic_name(self.ts, self.key)
        self.assertEqual(self.surface.bot.calls, [("editForumTopic", {
            "chat_id": -100123, "message_thread_id": 12, "name": "Research 🔵"})])

    def test_response_observation_only_fills_existing_nonprivate_topics(self):
        self.surface.core = self.mod.Core(self.state)
        self.state["threads"]["-100123:13"] = {}
        for thread in (12, 13, 14):
            result = {"message_id": 40, "chat": {"id": -100123}, "message_thread_id": thread,
                      "reply_to_message": {"message_id": thread, "forum_topic_created": {"name": "Old"}}}
            self.surface.bot.responses = [{"ok": True, "result": result}]
            self.surface.call("sendMessage", chat_id=-100123, text="Reply")
        self.assertEqual(self.ts["topic_name"], "Research")
        self.assertEqual(self.state["threads"]["-100123:13"]["topic_name"], "Old")
        self.assertNotIn("-100123:14", self.state["threads"])


if __name__ == "__main__":
    unittest.main()
