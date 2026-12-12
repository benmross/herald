"""One channel at a time: the primary surface. ntfy was removed on 16 Nov 2026.

`push()` used to be ntfy itself, so `herald notify` without a file and every
cycle-failure alert skipped Telegram entirely. It now reaches the primary
surface, like everything else unprompted.

On 11 Dec 2026 an earlier version of this test mocked a function the
delivery no longer went through, and two "Scout failed: timeout" alerts
reached the owner's phone. Every test here runs against a recording surface
with the network guarded, and checks that nothing else was reached.
"""

import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "tests"))
import surface_harness as harness  # noqa: E402
from herald import notify, surfaces, tgapi  # noqa: E402
from herald.surfaces import Address  # noqa: E402

SECRETS = {"telegram.chat_id": -100111, "telegram.updates_thread_id": 5, "telegram.bot_token": "x"}


class Route(unittest.TestCase):
    def setUp(self):
        self.tg = harness.telegram(self, secrets=SECRETS)
        self.recorded = mock.patch.object(notify, "_record").start()
        self.addCleanup(mock.patch.stopall)

    def test_push_goes_to_the_primary_surface_and_ignores_old_ntfy_arguments(self):
        self.assertTrue(notify.push("Scout failed", "timeout", priority="high",
                                    tags="warning", actions=[{"label": "x"}]))
        sent = self.tg.bot.of("sendMessage")
        self.assertEqual(len(sent), 1)
        self.assertIn("Scout failed", sent[0]["text"])
        self.assertEqual(sent[0]["chat_id"], -100111)
        self.assertEqual(sent[0]["message_thread_id"], 5)

    def test_nothing_reaches_the_real_transport(self):
        self.assertIs(tgapi.call, harness._refuse)
        notify.push("Scout failed", "timeout")
        notify.tell("Digest", "body")
        self.assertEqual(self.tg.bot.methods(), ["sendMessage", "sendMessage"])

    def test_a_failed_send_is_reported_not_rerouted(self):
        self.tg.bot.responses = lambda method, params: {"ok": False, "error_code": 400}
        self.assertFalse(notify.push("Scout failed", "timeout"))
        self.assertEqual(notify.tell("Digest", "body"), "nowhere")
        self.assertFalse(hasattr(notify, "ntfy"))


class Fallback(unittest.TestCase):
    """A primary that cannot deliver hands unprompted messages to the fallback."""

    def test_falls_back_in_order(self):
        harness.guard_network(self)
        down = surfaces.register(harness.FakeSurface("down", fail=True))
        up = surfaces.register(harness.FakeSurface("up"))
        values = {"surfaces.enabled": ["down", "up"], "surfaces.primary": "down",
                  "surfaces.fallback": ["up"]}
        real = notify.config.get
        with mock.patch.object(notify.config, "get", lambda p, d=None: values.get(p, real(p, d))), \
             mock.patch.object(notify, "_record"):
            self.assertTrue(notify.push("Scout failed", "timeout"))
        self.assertEqual(down.sent, [])
        self.assertEqual(len(up.sent), 1)
        self.assertEqual(up.sent[0][1].kind, "notice")


class LiveTopicChat(unittest.TestCase):
    """A thread id belongs to one chat; never lend it to sends in another."""

    def setUp(self):
        harness.telegram(self, secrets=SECRETS)

    def address(self, own):
        with mock.patch.dict("os.environ", {"HERALD_TOPIC": own, "HERALD_TELEGRAM_TOPIC": own}):
            return notify.live_address()

    def test_a_turn_in_the_send_chat_keeps_its_thread(self):
        self.assertEqual(self.address("-100111:2"), Address("telegram", -100111, 2))
        self.assertEqual(self.address("-100111:main"), Address("telegram", -100111, None))

    def test_the_live_place_is_a_key_a_caller_can_store(self):
        """Secret requests keep it in a JSON file and send to it later."""
        with mock.patch.dict("os.environ", {"HERALD_TOPIC": "-100111:2"}):
            self.assertEqual(notify._live_topic_thread(), "-100111:2")
            self.assertEqual(notify.target(notify.live_key()), Address("telegram", -100111, 2))

    def test_a_turn_in_another_chat_falls_back(self):
        self.assertIsNone(self.address("-100222:2"))
        self.assertIsNone(self.address("-100222:main"))

    def test_the_activity_guess_checks_the_chat_too(self):
        live = [{"service": "telegram", "key": "-100222:7"}]
        with mock.patch.dict("os.environ", {"HERALD_TOPIC": "", "HERALD_TELEGRAM_TOPIC": ""}), \
             mock.patch("herald.activity.active", return_value=live):
            self.assertIsNone(notify._live_topic_thread())


if __name__ == "__main__":
    unittest.main()
