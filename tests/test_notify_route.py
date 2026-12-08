"""One channel: Telegram. ntfy was removed on 16 Nov 2026.

`push()` used to be ntfy itself, so `herald notify` without a file and every
cycle-failure alert skipped Telegram entirely.
"""

import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
from herald import notify  # noqa: E402


class Route(unittest.TestCase):
    def test_push_goes_to_telegram_and_ignores_old_ntfy_arguments(self):
        with mock.patch.object(notify, "telegram", return_value=True) as tg:
            self.assertTrue(notify.push("Scout failed", "timeout", priority="high",
                                        tags="warning", actions=[{"label": "x"}]))
        self.assertIn("Scout failed", tg.call_args.args[0])

    def test_a_failed_telegram_is_reported_not_rerouted(self):
        with mock.patch.object(notify, "telegram", return_value=False):
            self.assertFalse(notify.push("Scout failed", "timeout"))
            self.assertEqual(notify.tell("Digest", "body"), "nowhere")
        self.assertFalse(hasattr(notify, "ntfy"))


class LiveTopicChat(unittest.TestCase):
    """A thread id belongs to one chat; never lend it to sends in another."""

    def thread(self, own, chat_id=-100111):
        with mock.patch.dict("os.environ", {"HERALD_TELEGRAM_TOPIC": own}), \
             mock.patch.object(notify, "_telegram_chat_id", return_value=chat_id):
            return notify._live_topic_thread()

    def test_a_turn_in_the_send_chat_keeps_its_thread(self):
        self.assertEqual(self.thread("-100111:2"), 2)
        self.assertIs(self.thread("-100111:main"), notify._GENERAL)

    def test_a_turn_in_another_chat_falls_back(self):
        self.assertIsNone(self.thread("-100222:2"))
        self.assertIsNone(self.thread("-100222:main"))

    def test_the_activity_guess_checks_the_chat_too(self):
        live = [{"service": "telegram", "key": "-100222:7"}]
        with mock.patch.dict("os.environ", {"HERALD_TELEGRAM_TOPIC": ""}), \
             mock.patch.object(notify, "_telegram_chat_id", return_value=-100111), \
             mock.patch("herald.activity.active", return_value=live):
            self.assertIsNone(notify._live_topic_thread())


if __name__ == "__main__":
    unittest.main()
