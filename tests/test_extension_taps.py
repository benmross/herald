"""Extension button taps: namespaced, normalized, and loaded from enabled extensions."""
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from herald import tgcommands  # noqa: E402


class Taps(unittest.TestCase):
    def setUp(self):
        tgcommands._taps = None
        self.addCleanup(setattr, tgcommands, "_taps", None)

    def test_callback_data_is_namespaced_and_bounded(self):
        self.assertEqual(tgcommands.callback_data("checklist", "3"), "x:checklist:3")
        self.assertEqual(tgcommands.parse_tap("x:checklist:3"), ("checklist", "3"))
        for data in ("approve:1", "study:x", "x:", "x:noseparator"):
            self.assertIsNone(tgcommands.parse_tap(data))
        with self.assertRaises(ValueError):
            tgcommands.callback_data("checklist", "y" * 64)

    def test_results_normalize(self):
        self.assertEqual(tgcommands.tap_result(None), {})
        self.assertEqual(tgcommands.tap_result("Done"), {"toast": "Done"})
        out = tgcommands.tap_result({"text": "Today", "buttons": [[("Milk", "x:c:1")]]})
        self.assertEqual(out["markup"], {"inline_keyboard": [[{"text": "Milk", "callback_data": "x:c:1"}]]})
        self.assertEqual(tgcommands.tap_result({"buttons": []})["markup"], {"inline_keyboard": []})
        with self.assertRaises(TypeError):
            tgcommands.tap_result(3)

    def test_handlers_load_from_enabled_extensions_only_when_callable(self):
        with tempfile.TemporaryDirectory() as tmp:
            good, bad = pathlib.Path(tmp, "good"), pathlib.Path(tmp, "bad")
            for d in (good, bad):
                d.mkdir()
            (good / "telegram_callbacks.py").write_text(
                "def on_tap(con, payload, message):\n    return 'ok ' + payload\n")
            (bad / "telegram_callbacks.py").write_text("on_tap = 3\n")
            exts = [types.SimpleNamespace(name="good", path=good),
                    types.SimpleNamespace(name="bad", path=bad)]
            with mock.patch.object(tgcommands.extensions, "enabled", return_value=exts):
                handlers = tgcommands.tap_handlers()
        self.assertEqual(sorted(handlers), ["good"])
        self.assertEqual(handlers["good"].handler(None, "1", {}), "ok 1")


class BridgeTap(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT / "tests"))
        import surface_harness as harness
        self.harness = harness
        self.tg = harness.Conversation()
        harness.reset_core(self)
        self.surface = harness.telegram(self)

    def tap(self, user=7):
        import contextlib
        calls = []
        con = mock.MagicMock()
        handler = mock.Mock(return_value={"toast": "Ticked", "text": "List",
                                          "buttons": [[("A", "x:good:1")]]})
        update = {"callback_query": {"id": "q", "from": {"id": user}, "data": "x:good:1",
                                     "message": {"message_id": 5, "chat": {"id": -1}}}}
        with mock.patch.object(self.surface, "api", side_effect=lambda m, **k: calls.append((m, k))), \
                mock.patch.object(self.tg.config, "secret", return_value=7), \
                mock.patch.object(self.tg.tgcommands, "tap_handlers",
                                  return_value={"good": tgcommands.Tap("good", handler)}), \
                mock.patch.object(self.tg.db, "session",
                                  return_value=contextlib.nullcontext(con)):
            self.tg._handle_extension_tap(self.harness.inbound(update), "-1:2")
        return handler, calls

    def test_owner_tap_runs_and_redraws(self):
        handler, calls = self.tap()
        handler.assert_called_once()
        self.assertEqual(handler.call_args.args[1], "1")
        # Extensions still receive the tapped message in Telegram's shape.
        self.assertEqual(handler.call_args.args[2], {"message_id": 5, "chat": {"id": -1}, "text": ""})
        self.assertEqual([m for m, _ in calls], ["answerCallbackQuery", "editMessageText"])
        self.assertEqual(calls[1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "x:good:1")

    def test_a_stranger_tap_does_nothing(self):
        handler, calls = self.tap(user=8)
        handler.assert_not_called()
        self.assertEqual(calls[0][1]["text"], "Not your Herald.")


if __name__ == "__main__":
    unittest.main()
