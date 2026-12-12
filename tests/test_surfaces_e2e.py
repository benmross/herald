"""The conversation core end to end on a surface with no platform at all.

Every feature of a conversation (a turn, its event stream, its reply, the end
of the turn, approvals, the model picker, private mode, steering, and
unprompted messages from notify) has to work through the Surface interface
alone, or adding Signal or the app would mean touching the core again. The
fake surface here records what it is asked to do; nothing reaches Telegram,
a phone or the network (`surface_harness.guard_network`).
"""
from __future__ import annotations

import contextlib
import json
import pathlib
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

import surface_harness as harness  # noqa: E402
from herald import approvals, claude_accounts, codex_accounts, db, notify, surfaces, think  # noqa: E402
from herald.conversation import core, pickers  # noqa: E402
from herald.surfaces import Address, Capabilities, MessageRef  # noqa: E402

KEY = "fake:5"
ADDRESS = Address("fake", "fake", 5)


class Fixture(unittest.TestCase):
    capabilities = Capabilities(tool_calls=True, events=True, acknowledge_steer=False)

    def setUp(self):
        harness.guard_network(self)
        self.state = {"offset": 0, "threads": {}}
        harness.reset_core(self, self.state)
        self.fake = surfaces.register(harness.FakeSurface("fake", capabilities=self.capabilities))
        self.backup = surfaces.register(harness.FakeSurface("backup", chat="backup"))

        self.con = sqlite3.connect(":memory:", check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(db.SCHEMA)
        self.addCleanup(self.con.close)

        @contextlib.contextmanager
        def session():
            with self.con:
                yield self.con

        settings = {"surfaces.enabled": ["fake", "backup"], "surfaces.primary": "fake",
                    "surfaces.fallback": ["backup"]}
        real_get = core.config.get
        self.thinks: list[dict] = []
        self.script = []        # progress events the stubbed engine emits
        self.reply = "The answer."

        def think_(prompt, **kw):
            self.thinks.append(dict(kw, prompt=prompt))
            for event in self.script:
                kw["on_progress"](event)
            return types.SimpleNamespace(ok=True, cancelled=False, rate_limited=False, text=self.reply,
                                         session_id=kw.get("resume") or "sess-1", cost_usd=0.01,
                                         error=None, model="opus", context_tokens=1200,
                                         context_window=200000)

        patches = [
            mock.patch.object(core.config, "get", lambda p, d=None: settings.get(p, real_get(p, d))),
            mock.patch.object(core.config, "default_engine", return_value="claude"),
            mock.patch.object(core.config, "secret", lambda path, default=None: default),
            mock.patch.object(db, "session", session),
            mock.patch.object(think, "think", think_),
            mock.patch.object(core.routing, "enabled", return_value=False),
            mock.patch.object(claude_accounts, "enabled", return_value=False),
            mock.patch.object(codex_accounts, "enabled", return_value=False),
            mock.patch.object(core, "delta_for", return_value=""),
            mock.patch.object(core, "orientation_for", return_value="card"),
            mock.patch.object(core.activity, "Turn", lambda *a, **k: contextlib.nullcontext()),
            mock.patch.object(core.handoff, "begin", lambda *a, **k: None),
            mock.patch.object(notify, "_record", lambda *a, **k: None),
            mock.patch("builtins.print"),
        ]
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(patches)])

    def say(self, text, mid=10, **kw):
        inbound = harness.message(text, surface="fake", chat="fake", thread=5, mid=mid, general=False, **kw)
        core.handle(inbound, self.state)
        return inbound

    def types(self):
        return [e.type for e in self.fake.events]


class ATurn(Fixture):
    def test_a_message_runs_a_turn_and_its_reply_ends_it(self):
        self.script = [think.Progress("text", "Reading the notes first."),
                       think.Progress("tool", "Read: notes.md", tool="t1"),
                       think.Progress("tool_detail", json.dumps({
                           "id": "t1", "name": "Write", "state": "running",
                           "input": json.dumps({"file_path": "/tmp/x.md"})}), tool="t1"),
                       think.Progress("tool_done", "ok", tool="t1"),
                       think.Progress("text", "The answer.")]
        self.say("what's in my notes?")

        self.assertEqual(len(self.thinks), 1)
        self.assertTrue(self.thinks[0]["tool_detail"], "a tool_calls surface gets full tool calls")
        # The reply went out as a reply, tagged with the turn.
        replies = [out for _, out in self.fake.sent if out.kind == "reply"]
        self.assertEqual([r.markdown for r in replies], ["The answer."])
        turn = replies[0].turn
        self.assertTrue(turn)
        # Narration before the tool call went out as an interim message.
        self.assertIn("Reading the notes first.", [o.markdown for _, o in self.fake.sent if o.kind == "interim"])
        # The surface was told the turn ended.
        self.assertEqual(self.fake.done, [(turn, "ok")])
        # The event stream, in order.
        types = self.types()
        self.assertEqual(types[0], "turn.started")
        self.assertEqual(types[-1], "turn.ended")
        for expected in ("text", "tool.started", "tool.finished", "files"):
            self.assertIn(expected, types)
        self.assertTrue(all(e.turn == turn for e in self.fake.events))
        texts = [e.data for e in self.fake.events if e.type == "text"]
        self.assertEqual(texts[0]["markdown"], "Reading the notes first.")
        self.assertTrue(texts[0]["interim"])
        self.assertEqual(texts[-1]["markdown"], "The answer.")
        self.assertFalse(texts[-1]["interim"])
        # Each block is a segment as soon as it arrives; the last one turned
        # out to be the answer and was re-sent under the same id.
        self.assertEqual([(t["segment"], t["interim"]) for t in texts], [(0, True), (1, True), (1, False)])
        ended = self.fake.events[-1].data
        self.assertEqual(ended["state"], "ok")
        self.assertEqual(ended["context_tokens"], 1200)
        self.assertEqual(ended["context"], {"tokens": 1200, "window": 200000})
        self.assertEqual(ended["segment"], 1)
        self.assertEqual(ended["usage"]["cost_usd"], 0.01)
        self.assertTrue(ended["answer"])
        files = [e.data for e in self.fake.events if e.type == "files"]
        self.assertEqual(files, [{"path": "/tmp/x.md", "action": "created"}])
        started = self.fake.events[0].data
        self.assertEqual((started["engine"], started["by"]), ("claude", [10]))

    def test_a_reply_is_durable_and_files_the_turn_for_reply_resume(self):
        self.say("hello")
        self.assertEqual(self.con.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
        ids = [r["message_id"] for r in self.con.execute("SELECT message_id FROM telegram_messages")]
        self.assertTrue(ids, "the turn's messages are filed under its session")

    def test_telegram_shaped_surfaces_get_no_events(self):
        quiet = surfaces.register(harness.FakeSurface("fake", capabilities=Capabilities()))
        self.say("hello")
        self.assertEqual(quiet.events, [])
        self.assertEqual([o.kind for _, o in quiet.sent][-1], "reply")

    def test_a_failed_turn_says_so_and_ends_failed(self):
        def failing(prompt, **kw):
            return types.SimpleNamespace(ok=False, cancelled=False, rate_limited=False, text="",
                                         session_id="sess-1", cost_usd=None, error="boom",
                                         context_tokens=None, context_window=None)
        with mock.patch.object(think, "think", failing):
            self.say("hello")
        self.assertIn("That failed: boom", self.fake.texts())
        self.assertEqual(self.fake.done[-1][1], "failed")
        self.assertEqual(self.fake.events[-1].data["state"], "failed")


class Ingest(Fixture):
    def test_an_arrival_is_announced_then_handled(self):
        class Inline:
            """Dispatch on this thread, so nothing outlives the test's database."""
            def __init__(self, target, args=(), daemon=None, **kw):
                self.target, self.args = target, args

            def start(self):
                self.target(*self.args)

        inbound = harness.message("/help", surface="fake", chat="fake", thread=5, mid=41, general=False)
        with mock.patch.object(core.threading, "Thread", Inline), \
             mock.patch.object(core, "_maybe_restart", lambda: None):
            self.assertTrue(core.ingest(inbound))
        received = [e for e in self.fake.events if e.type == "input.received"]
        self.assertEqual((received[0].data, received[0].turn),
                         ({"message": [41], "message_id": 41, "step": None}, None))
        self.assertTrue(self.fake.sent, "/help is answered without a turn")


class Steering(Fixture):
    def test_a_steered_message_is_a_state_not_a_reply(self):
        live = core.Working(ADDRESS, surface=self.fake, turn="turn-1")
        core._live_turns[KEY] = live
        with mock.patch.object(think, "steer", return_value=True), \
             mock.patch.object(think, "current_progress", return_value="Read: notes.md"):
            inbound = harness.message("also check the calendar", surface="fake", chat="fake", thread=5,
                                      mid=33, general=False)
            self.assertTrue(core._try_steer(inbound, KEY, self.state))
        self.assertEqual(self.fake.sent, [], "no 'folding this in' message on this surface")
        steered = [e for e in self.fake.events if e.type == "input.steered"]
        self.assertEqual(steered[0].data["message"], [33])
        self.assertEqual(steered[0].turn, "turn-1")

    def test_telegram_still_acknowledges_a_steer(self):
        tg = harness.telegram(self)
        address = Address("telegram", -100, 5)
        with mock.patch.object(think, "steer", return_value=True), \
             mock.patch.object(think, "current_progress", return_value=""), \
             mock.patch.object(core.config, "get", lambda p, d=None: {"surfaces.enabled": ["telegram"]}.get(p, d)):
            inbound = harness.message("also this", chat=-100, thread=5, mid=7)
            self.assertTrue(core._try_steer(inbound, address.key, self.state))
        self.assertIn("folding this in", tg.api.texts()[0])


class Taps(Fixture):
    def test_an_approval_asked_on_the_surface_is_answered_by_a_tap(self):
        approval = approvals.request(actor="test", kind="mail.send", summary="send it")
        sent = []
        self.assertTrue(notify.ask(approval, "Send the mail?", on_sent=lambda *a: sent.append(a)))
        address, out = self.fake.sent[-1]
        self.assertEqual(out.kind, "request")
        self.assertEqual([b.data for b in out.buttons[0]], [f"approve:{approval}", f"deny:{approval}"])
        ref = MessageRef(address, sent[0][2])
        tap = harness.callback(f"approve:{approval}", surface="fake", chat="fake", thread=address.thread,
                               mid=ref.id)
        with mock.patch.object(core.approvalflow, "matches", return_value=True):
            core._dispatch(tap, self.state)
        self.assertEqual(approvals.get(approval)["state"], approvals.APPROVED)
        self.assertEqual(self.fake.answers[-1], "Approved")
        self.assertIn("approved", self.fake.edits[-1][1].markdown)
        resolved = [e for e in self.fake.events if e.type == "request.resolved"]
        self.assertEqual(resolved[0].data, {"message": ref.id, "data": f"approve:{approval}", "answer": None})

    def test_someone_else_cannot_tap(self):
        approval = approvals.request(actor="test", kind="mail.send", summary="send it")
        tap = harness.callback(f"approve:{approval}", surface="fake", chat="fake", thread=5, owner=False)
        core._dispatch(tap, self.state)
        self.assertEqual(approvals.get(approval)["state"], approvals.PENDING)
        self.assertEqual(self.fake.answers, ["Not your Herald."])

    def test_the_model_picker_offers_buttons_and_a_tap_switches(self):
        rows = [{"engine": "claude", "model": "opus", "name": "Opus"},
                {"engine": "claude", "model": "sonnet", "name": "Sonnet"}]
        with mock.patch.object(pickers, "_model_catalog", return_value=(rows, [])), \
             mock.patch.object(core.config, "enabled_engines", return_value=("claude",)):
            core._dispatch(harness.message("/models", surface="fake", chat="fake", thread=5, general=False),
                           self.state)
            menus = [(a, o) for a, o in self.fake.sent if o.buttons]
            self.assertEqual(len(menus), 1)
            address, menu = menus[0]
            sonnet = next(b for row in menu.buttons for b in row if b.text.endswith("Sonnet"))
            self.assertTrue(sonnet.data.startswith("model:"))
            core._dispatch(harness.callback(sonnet.data, surface="fake", chat="fake", thread=5, mid=102),
                           self.state)
        ts = self.state["threads"][KEY]
        self.assertEqual((ts["engine"], ts["model"]), ("claude", "sonnet"))


class Private(Fixture):
    def setUp(self):
        super().setUp()
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        counter = iter(range(100))
        patches = [mock.patch.object(core.private_mod, "unavailable", return_value=None),
                   mock.patch.object(core.private_mod, "new_scratch",
                                     side_effect=lambda owner: pathlib.Path(scratch.name) / str(next(counter))),
                   mock.patch.object(core.private_mod, "destroy", lambda path: None)]
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])

    def test_a_private_conversation_writes_nothing(self):
        self.say("/private")
        self.assertTrue(core.is_private(KEY))
        self.script = [think.Progress("tool", "Read: x", tool="t1"),
                       think.Progress("tool_detail", json.dumps({"id": "t1", "name": "Read",
                                                                 "state": "running", "input": "{}"}),
                                      tool="t1")]
        self.say("a secret question", mid=11)
        self.assertFalse(self.thinks[-1]["tool_detail"], "no tool detail is recorded for a private turn")
        self.assertIsNotNone(self.thinks[-1]["private"])
        for table in ("outbox", "telegram_turns", "telegram_sessions", "telegram_messages", "native_tools"):
            self.assertEqual(self.con.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0, table)
        # The topic's stored record never learns the private session.
        self.assertIsNone(self.state["threads"].get(KEY, {}).get("session_id"))
        self.assertTrue(all(e.private for e in self.fake.events), "the surface is told to keep them in memory")
        self.assertEqual([o.kind for _, o in self.fake.sent][-1], "reply")


class Unprompted(Fixture):
    def test_every_old_notify_name_reaches_the_primary_surface(self):
        self.assertTrue(notify.telegram("**hi**"))
        self.assertTrue(notify.push("Scout failed", "timeout", priority="high"))
        self.assertEqual(notify.tell("Digest", "body"), "fake")
        self.assertTrue(notify.buttons("Pick", [[("A", "x:1")]]))
        with tempfile.NamedTemporaryFile(suffix=".pdf") as fh:
            self.assertTrue(notify.telegram_document(fh.name, caption="c"))
        with tempfile.NamedTemporaryFile(suffix=".png") as fh:
            self.assertTrue(notify.telegram_photo(fh.name))
        self.assertEqual(len(self.fake.sent), 4)
        self.assertEqual([k for _, _, _, k in self.fake.files], ["document", "photo"])
        self.assertEqual(self.backup.sent, [])
        self.assertEqual({o.kind for _, o in self.fake.sent} - {"notice", "request"}, set())

    def test_a_failing_primary_falls_back(self):
        self.fake.fail = True
        self.assertEqual(notify.tell("Digest", "body"), "backup")
        self.assertEqual(len(self.backup.sent), 1)
        refs = surfaces.deliver(surfaces.Outbound(markdown="x", kind="notice"))
        self.assertEqual(refs[0].address.surface, "backup")

    def test_a_turn_sends_files_into_its_own_conversation(self):
        with tempfile.NamedTemporaryFile(suffix=".pdf") as fh, \
             mock.patch.dict("os.environ", {"HERALD_TOPIC": KEY}):
            self.assertTrue(notify.telegram_document(fh.name))
        self.assertEqual(self.fake.files[-1][0], Address("fake", "fake", 5))


if __name__ == "__main__":
    unittest.main()
