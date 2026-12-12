"""The way back to Telegram while Herald runs on another surface.

With Telegram turned off nothing polls its bot, so a message sent there would
vanish. The lifeline answers it with where Herald is now, and `/telegram`
from the owner switches back. Its Bot API calls go to a recorder here.
"""
from __future__ import annotations

import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

import surface_harness as harness  # noqa: E402
from herald.surfaces import lifeline  # noqa: E402

OWNER = 42


def update(text, sender=OWNER, chat=-100, thread=None, uid=1):
    msg = {"message_id": uid, "text": text, "chat": {"id": chat}, "from": {"id": sender}}
    if thread:
        msg["message_thread_id"] = thread
    return {"update_id": uid, "message": msg}


class Lifeline(unittest.TestCase):
    def setUp(self):
        harness.guard_network(self)
        self.calls = []
        self.secrets = {"telegram.bot_token": "x", "telegram.user_id": OWNER, "telegram.chat_id": -100}
        self.settings = {}
        for p in (mock.patch.object(lifeline.tgapi, "call", lambda method, **kw: self.calls.append((method, kw))
                                    or {"ok": True, "result": []}),
                  mock.patch.object(lifeline.config, "secret", lambda path, d=None: self.secrets.get(path, d)),
                  mock.patch.object(lifeline.config, "get", lambda path, d=None: self.settings.get(path, d)),
                  mock.patch("builtins.print")):
            p.start()
            self.addCleanup(p.stop)

    def test_only_when_telegram_is_off_and_was_used(self):
        self.assertFalse(lifeline.wanted(["telegram", "app"]))
        self.assertTrue(lifeline.wanted(["app"]))
        self.secrets = {"telegram.bot_token": "x"}
        self.assertFalse(lifeline.wanted(["app"]), "never used: no lifeline by default")
        self.settings["surfaces.telegram.lifeline"] = True
        self.assertTrue(lifeline.wanted(["app"]))
        self.secrets = {}
        self.assertFalse(lifeline.wanted(["app"]), "no token, nothing to poll")

    def test_it_can_be_turned_off(self):
        self.settings["surfaces.telegram.lifeline"] = False
        self.assertFalse(lifeline.wanted(["app"]))

    def test_a_message_gets_one_pointer(self):
        told = {}
        self.assertFalse(lifeline.handle(update("hello", thread=9), "the Herald app", told))
        self.assertFalse(lifeline.handle(update("again", thread=9, uid=2), "the Herald app", told))
        self.assertEqual(len(self.calls), 1)
        method, params = self.calls[0]
        self.assertEqual((method, params["chat_id"], params["message_thread_id"]), ("sendMessage", -100, 9))
        self.assertIn("the Herald app", params["text"])
        self.assertIn("/telegram", params["text"])

    def test_someone_else_is_ignored(self):
        with mock.patch.object(lifeline, "switch_back") as switch:
            self.assertFalse(lifeline.handle(update("/telegram", sender=7), "the Herald app", {}))
        switch.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_telegram_switches_back_and_restarts_when_idle(self):
        written = {}
        with mock.patch.object(lifeline.config, "set_users", lambda values: written.update(values)), \
             mock.patch.object(lifeline.config, "reload"), \
             mock.patch.object(lifeline.activity, "request_restart") as restart:
            self.settings["surfaces.enabled"] = ["app"]
            self.assertTrue(lifeline.handle(update("/telegram"), "the Herald app", {}))
        self.assertEqual(written, {"surfaces.enabled": ["telegram", "app"], "surfaces.primary": "telegram"})
        restart.assert_called_once()
        self.assertEqual(restart.call_args[0][0], ["herald-telegram.service"])
        self.assertIn("Switching Herald back to Telegram", self.calls[0][1]["text"])


if __name__ == "__main__":
    unittest.main()
