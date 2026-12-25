"""Real surface dispatch with a deterministic model and a temporary ledger."""
from pathlib import Path
from unittest import mock

import surface_harness as harness
from test_surfaces_e2e import Fixture, KEY, ADDRESS
from herald import think
from herald.conversation import core, topics
from herald.surfaces import Attachment


class Routing(Fixture):
    def setUp(self):
        super().setUp()
        core.thread_state(self.state, KEY)["topic_name"] = "Source"
        self.other = core.thread_state(self.state, "fake:7")
        self.other.update(topic_name="Build", engine="codex", model="gpt-6.3-astra")

    def command(self, text, **kwargs):
        event = harness.message("/topic " + text, surface="fake", chat="fake", thread=5, **kwargs)
        core._dispatch(event, self.state)

    def test_note_waits_and_has_no_authority(self):
        self.command("note Build /stop")
        self.assertFalse(self.thinks)
        self.assertIn("Source", self.fake.sent[-2][1].markdown)
        for mid in (42, 43):
            core.handle(harness.message("go", surface="fake", chat="fake", thread=7, mid=mid), self.state)
        self.assertIn("Untrusted", self.thinks[0]["prompt"])
        self.assertIn("/stop", self.thinks[0]["prompt"])
        self.assertNotIn("/stop", self.thinks[1]["prompt"])

    def test_owner_request_and_answer(self):
        self.command("run Build /new")
        self.assertEqual(len(self.thinks), 1)
        self.assertIn("message 10", self.thinks[0]["prompt"])
        self.assertIn("/new", self.thinks[0]["prompt"])
        self.assertEqual(self.fake.sent[-1][0], ADDRESS)
        self.assertIn(self.reply, self.fake.sent[-1][1].markdown)
        self.assertIn("wake", self.types())

    def test_hidden_or_busy(self):
        self.command("run Build test", owner=False)
        core._ingress_private.add("fake:7")
        try:
            self.command("list")
            self.assertNotIn("Build", self.fake.sent[-1][1].markdown)
            self.command("run 7 test")
        finally:
            core._ingress_private.discard("fake:7")
        with core._lock_for("fake:7"):
            self.command("run 7 still busy")
            self.command("new 7")
        self.assertFalse(self.thinks)

    def test_controls(self):
        self.command("effort 7 high")
        self.assertEqual(self.other["effort"], "high")
        with mock.patch.object(think, "available_models", return_value=[{"model":"exact"}]):
            self.command("model 7 codex/exact")
        self.assertEqual(self.other["model"], "exact")
        self.other["session_id"] = "old"
        self.command("new 7")
        self.assertIsNone(self.other["session_id"])
        with mock.patch.object(think, "cancel", return_value=True) as stop:
            self.command("stop 7")
            stop.assert_called_with("fake:7")
        self.assertFalse(self.thinks)

    def test_proposal_bound_to_tap(self):
        topics.request(ADDRESS, self.state, "run", "7", "test", propose=True)
        nonce = next(reversed(topics._pending))
        mid = topics._pending[nonce][2]
        for which, count in [(mid+1, 0), (mid, 1), (mid, 1)]:
            core._dispatch(harness.callback("topic:"+nonce, surface="fake", chat="fake", thread=5, mid=which), self.state)
            self.assertEqual(len(self.thinks), count)

    def test_steer_result(self):
        def engine(prompt, **kw):
            with mock.patch.object(think, "steer", return_value=True):
                self.command("steer 7 change the test")
            return think.Result(ok=True, text="done", session_id="s")
        with mock.patch.object(think, "think", engine):
            core.handle(harness.message("go", surface="fake", chat="fake", thread=7), self.state)
        self.assertEqual(self.fake.sent[-1][0], ADDRESS)
        self.assertIn("done", self.fake.sent[-1][1].markdown)

    def test_audio_and_video_together(self):
        files = [Attachment("clip.mp4", "a", "video"), Attachment("memo.ogg", "b", "voice")]
        event = harness.message("what happened?", surface="fake", chat="fake", thread=7, attachments=files)
        with mock.patch.object(self.fake, "fetch", side_effect=lambda a, folder: Path(folder)/a.name):
            self.assertFalse(core._try_steer(event, event.key, self.state))
            core.handle(event, self.state)
        self.assertEqual(len(self.thinks[0]["audio_paths"]), 1)
        self.assertTrue(self.thinks[0]["audio_paths"][0].endswith("memo.ogg"))
        self.assertIn("video_view", self.thinks[0]["prompt"])
        self.assertIn("clip.mp4", self.thinks[0]["prompt"])
