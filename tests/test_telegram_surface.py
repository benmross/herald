"""Telegram through the surface layer sends exactly what the bridge sent.

Before surfaces, bin/herald-telegram and notify.py built Bot API calls
themselves. A Telegram-only install must not notice the refactor, so these
pin the parameters of each kind of message against what those produced: a
reply's HTML and its fallback, a picker's or approval's keyboard, the
progress card, a document upload, typing in General. Nothing reaches
Telegram: the surface's Bot API is a recorder.
"""
from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

import surface_harness as harness  # noqa: E402
from herald import notify, tgtext  # noqa: E402
from herald.conversation import core  # noqa: E402
from herald.surfaces import Address, Capabilities, MessageRef, Outbound, Progress  # noqa: E402

CHAT, UPDATES = -100123, 77
SECRETS = {"telegram.chat_id": CHAT, "telegram.updates_thread_id": UPDATES, "telegram.user_id": 42,
           "telegram.bot_token": "x"}
NO_PREVIEW = {"is_disabled": True}


class Parity(unittest.TestCase):
    def setUp(self):
        self.tg = harness.telegram(self, secrets=SECRETS)
        self.api = self.tg.bot
        for p in (mock.patch.object(notify, "_record", lambda *a, **k: None), mock.patch("builtins.print")):
            p.start()
            self.addCleanup(p.stop)

    def test_the_surface_is_telegram_shaped(self):
        caps = self.tg.capabilities
        self.assertFalse(caps.events)
        self.assertTrue(caps.acknowledge_steer)
        self.assertTrue(caps.progress_under_reply)
        self.assertEqual(self.tg.address_for(f"{CHAT}:5"), Address("telegram", CHAT, 5))
        self.assertEqual(self.tg.address_for(f"{CHAT}:main"), Address("telegram", CHAT, None))
        self.assertIsNone(self.tg.address_for("app:5"))
        self.assertEqual(Address("telegram", CHAT, 5).key, f"{CHAT}:5", "topic keys are unchanged")

    def test_a_reply_is_html_in_its_topic(self):
        core.send(Address("telegram", CHAT, 5), "**Done.** See `x_y`.", kind="reply")
        self.assertEqual(self.api.calls, [("sendMessage", {
            "chat_id": CHAT, "text": tgtext.to_html("**Done.** See `x_y`."), "parse_mode": "HTML",
            "link_preview_options": NO_PREVIEW, "message_thread_id": 5})])

    def test_a_reply_in_general_has_no_thread(self):
        core.send(Address("telegram", CHAT, None), "hi")
        self.assertNotIn("message_thread_id", self.api.of("sendMessage")[0])

    def test_a_rejected_markup_goes_out_plain(self):
        self.api.responses = [{"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities"}]
        core.send(Address("telegram", CHAT, 5), "*x*")
        first, second = self.api.of("sendMessage")
        self.assertEqual(first["parse_mode"], "HTML")
        self.assertEqual(second, {"chat_id": CHAT, "text": "*x*", "link_preview_options": NO_PREVIEW,
                                  "message_thread_id": 5})

    def test_prebuilt_html_is_sent_as_is(self):
        core.send(Address("telegram", CHAT, 5), "<b>guide</b>", markup=False)
        self.assertEqual(self.api.of("sendMessage")[0], {
            "chat_id": CHAT, "text": "<b>guide</b>", "parse_mode": "HTML",
            "link_preview_options": NO_PREVIEW, "message_thread_id": 5})

    def test_notify_lands_in_updates_as_html(self):
        self.assertTrue(notify.telegram("**Digest**"))
        self.assertEqual(self.api.of("sendMessage")[0], {
            "chat_id": CHAT, "text": tgtext.to_html("**Digest**"), "parse_mode": "HTML",
            "link_preview_options": NO_PREVIEW, "message_thread_id": UPDATES})

    def test_buttons_are_an_inline_keyboard(self):
        self.assertTrue(notify.buttons("Still real?", [[("Keep", "obl:1:k"), ("Done", "obl:1:d")]]))
        self.assertEqual(self.api.of("sendMessage")[0], {
            "chat_id": CHAT, "text": tgtext.to_html("Still real?"), "parse_mode": "HTML",
            "link_preview_options": NO_PREVIEW, "message_thread_id": UPDATES,
            "reply_markup": {"inline_keyboard": [[{"text": "Keep", "callback_data": "obl:1:k"},
                                                  {"text": "Done", "callback_data": "obl:1:d"}]]}})

    def test_an_approval_has_yes_and_no_and_reports_where_it_landed(self):
        landed = []
        self.assertTrue(notify.ask(9, "Send it?", on_sent=lambda *a: landed.append(a)))
        params = self.api.of("sendMessage")[0]
        self.assertEqual(params["reply_markup"], {"inline_keyboard": [[
            {"text": "Yes, do it", "callback_data": "approve:9"}, {"text": "No", "callback_data": "deny:9"}]]})
        self.assertEqual((params["parse_mode"], params["message_thread_id"]), ("HTML", UPDATES))
        self.assertEqual(landed, [(CHAT, UPDATES, 1)])

    def test_a_literal_approval_is_unformatted(self):
        notify.ask(9, "a *b*", plain=True)
        params = self.api.of("sendMessage")[0]
        self.assertEqual(params["text"], "a *b*")
        self.assertNotIn("parse_mode", params)

    def test_a_document_upload(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "plan.pdf"
            path.write_bytes(b"%PDF")
            self.assertTrue(notify.telegram_document(path, caption="The plan", thread_id=5))
        method, params = self.api.calls[0]
        self.assertEqual(method, "sendDocument")
        self.assertEqual({k: v for k, v in params.items() if not k.startswith("_")},
                         {"chat_id": CHAT, "message_thread_id": 5, "caption": "The plan"})
        self.assertEqual((params["_field"], params["_filename"], params["_blob"]), ("document", "plan.pdf", b"%PDF"))

    def test_a_refused_photo_falls_back_to_a_document(self):
        self.api.responses = [{"ok": False, "error_code": 400, "description": "PHOTO_INVALID_DIMENSIONS"}]
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "wide.png"
            path.write_bytes(b"png")
            self.assertTrue(notify.telegram_photo(path))
        self.assertEqual(self.api.methods(), ["sendPhoto", "sendDocument"])

    def test_the_progress_card_is_sent_then_edited(self):
        address = Address("telegram", CHAT, 5)
        state = Progress(header="working · 7s · 1 step", lines=["‣ Read: a.py"])
        ref = self.tg.progress(address, "t", state)
        self.assertEqual(ref, MessageRef(address, 1))
        expected = "<i>working · 7s · 1 step</i>\n" + tgtext.code_block("‣ Read: a.py")
        self.assertEqual(self.api.of("sendMessage")[0], {
            "chat_id": CHAT, "text": expected, "parse_mode": "HTML", "link_preview_options": NO_PREVIEW,
            "message_thread_id": 5})
        done = Progress(header="done · 9s · 1 step", lines=["✓ Read: a.py"], done=True)
        self.tg.progress(address, "t", done, ref)
        self.assertEqual(self.api.of("editMessageText")[0], {
            "chat_id": CHAT, "message_id": 1, "parse_mode": "HTML", "link_preview_options": NO_PREVIEW,
            "text": "<i>done · 9s · 1 step</i>\n" + tgtext.code_block("✓ Read: a.py")})

    def test_a_running_turn_shows_a_card_through_the_working_block(self):
        address = Address("telegram", CHAT, 5)
        working = core.Working(address, surface=self.tg)
        working.on_progress(type("P", (), {"kind": "tool", "text": "Bash: ls", "tool": "t1"})())
        working._publish()
        method, params = self.api.calls[-1]
        self.assertEqual(method, "sendMessage")
        self.assertIn(tgtext.escape("‣ Bash: ls"), params["text"])
        self.assertTrue(params["text"].startswith("<i>working · "))

    def test_typing_in_general_names_the_general_topic(self):
        self.tg.typing(Address("telegram", CHAT, None))
        self.assertEqual(self.api.calls[0], ("sendChatAction", {
            "chat_id": CHAT, "action": "typing", "message_thread_id": 1}))

    def test_an_edit_with_no_buttons_removes_them(self):
        ref = MessageRef(Address("telegram", CHAT, 5), 3)
        core.replace(ref, "Model set.")
        self.assertEqual(self.api.of("editMessageText")[0], {
            "chat_id": CHAT, "message_id": 3, "text": "Model set.", "link_preview_options": NO_PREVIEW,
            "reply_markup": {"inline_keyboard": []}})

    def test_a_turn_event_never_reaches_telegram(self):
        core.emit(Address("telegram", CHAT, 5), "turn.started", "t")
        self.assertEqual(self.api.calls, [])


class OnlyTheRecorder(unittest.TestCase):
    def test_the_real_transport_is_refused(self):
        harness.telegram(self, secrets=SECRETS)
        from herald import tgapi
        with self.assertRaises(AssertionError):
            tgapi.call("sendMessage", chat_id=1, text="x")

    def test_a_fake_surface_is_not_telegram(self):
        harness.guard_network(self)
        fake = harness.FakeSurface(capabilities=Capabilities())
        fake.send(Address("fake", "fake", None), Outbound(markdown="x"))
        self.assertEqual(len(fake.sent), 1)


if __name__ == "__main__":
    unittest.main()
