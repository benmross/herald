"""A turn nobody asked for may end without a message; one that owes the user
something never does."""
import json
import os
import pathlib
import tempfile
import unittest
from types import SimpleNamespace as Args
from unittest import mock

import surface_harness as harness
import test_managed_agents
from test_surfaces_e2e import KEY
from herald import agents, debugtrace, think, waiting
from herald.conversation import core, silence, waits, workers


class Fixture(test_managed_agents.Managed):
    def setUp(self):
        super().setUp()
        self.trace = pathlib.Path(tempfile.mkstemp(suffix=".jsonl")[1])
        self.addCleanup(self.trace.unlink)
        self.codes, self.meanwhile, self.reply = [], None, "All is well."

        def engine(prompt, **kw):
            self.thinks.append(dict(kw, prompt=prompt))
            kw["on_progress"](think.Progress("text", "Let me look at the report."))
            kw["on_progress"](think.Progress("tool", "Bash: herald agent result", tool="t"))
            if self.meanwhile:
                self.meanwhile()
            with mock.patch.dict(os.environ, {"HERALD_AGENT_SCOPE": json.dumps(think.agent_scope.get())}):
                self.codes.append(silence.command(Args(why="nothing changed")))
            kw["on_progress"](think.Progress("text", self.reply))
            return think.Result(ok=self.reply is not None, text=self.reply or "", session_id="original", error=None if self.reply else "boom")
        for p in (mock.patch.object(think, "think", engine), mock.patch.object(think, "last_trace", lambda: self.trace)):
            p.start()
            self.addCleanup(p.stop)

    def wake(self, outcome="ended", **kw):
        with self.con:
            row = waiting.add(self.ctx, "unit", "backup", machine="here")
            waiting.fire(self.con, row["id"], outcome, **kw)
        waits.deliver(self.state, [dict(self.con.execute("SELECT * FROM waits WHERE id=?", (row["id"],)).fetchone())])

    def said(self):
        return [out.markdown for _, out in self.fake.sent] + [p for p in self.fake.progress_states]


for name in [n for n in dir(test_managed_agents.Managed) if n.startswith("test_")]:
    setattr(Fixture, name, None)


class Silent(Fixture):
    def test_nothing_reaches_the_chat_and_the_choice_is_on_record(self):
        self.wake()
        self.assertEqual((self.codes, self.said()), ([0], []))
        self.assertEqual(self.fake.done[-1][1], "silent")
        self.assertEqual(self.fake.events[-1].data["silent"], "nothing changed")
        row = self.con.execute("SELECT status,silent FROM telegram_turns").fetchone()
        self.assertEqual(tuple(row), ("done", "nothing changed"))
        record = json.loads(self.trace.read_text())
        self.assertEqual((record["channel"], record["data"]["text"], record["data"]["reply"]), ("silent", "nothing changed", "All is well."))
        self.assertEqual(self.ts["session_id"], "original", "the conversation itself knows")

    def test_a_good_report_is_acknowledged_all_the_same(self):
        job = self.launch()["id"]
        workers.finish(job, "done", "fine")
        self.meanwhile = lambda: agents.operate(think.agent_scope.get(), Args(operation="ack", ids=[job]))
        workers.deliver(self.state, self.rows())
        self.assertEqual(self.said(), [])
        self.assertIsNotNone(self.rows()[0]["acknowledged"])

    def test_without_the_choice_it_speaks(self):
        with mock.patch.object(silence, "command", return_value=None):
            self.wake()
        self.assertEqual([out.markdown for _, out in self.fake.sent], ["Let me look at the report.", "All is well."],
                         "what was held back is said too, in order")


class Spoken(Fixture):
    def spoke(self, why):
        self.assertIn(self.reply or "That failed: boom", self.said())
        self.assertNotEqual(self.fake.done[-1][1], "silent")
        if why:
            self.assertIn(why, json.loads(self.trace.read_text())["data"]["text"])

    def test_a_turn_the_user_began(self):
        self.say("how is it going?")
        self.assertEqual(self.codes, [2])
        self.spoke(None)

    def test_a_turn_the_user_joined_before_or_after_the_choice(self):
        def write():
            message = harness.message("and the roof?", surface="fake", chat="fake", thread=5, mid=30, general=False)
            message.uid = "m30"
            message.meta["turn_ids"] = [core.tgturns.receive(message, KEY)]
            with mock.patch.object(think, "steer", return_value=True):
                self.assertTrue(core._try_steer(message, KEY, self.state))
        self.meanwhile = write
        self.wake()
        self.assertEqual(self.codes, [2])
        self.spoke(None)
        real = silence.command
        with mock.patch.object(silence, "command", lambda args: (real(args), write())[0]):
            self.meanwhile = None
            self.con.execute("DELETE FROM telegram_turns")
            self.wake()
        self.assertEqual(self.codes, [2, 0])
        self.spoke("the user wrote")

    def test_failures(self):
        self.wake("failed (exit-code)", code=4)
        self.spoke("backup: failed")
        self.trace.write_text("")
        self.wake("the check itself is failing", bad=True)
        self.spoke("the check itself is failing")
        self.trace.write_text("")
        job = self.launch()["id"]
        workers.finish(job, "quota", "partial")
        self.meanwhile = lambda: agents.operate(think.agent_scope.get(), Args(operation="ack", ids=[job]))
        workers.deliver(self.state, self.rows())
        self.spoke("review: quota")

    def test_a_question(self):
        self.reply = "Both are ready. Which one should I merge?"
        self.wake()
        self.spoke("it asks something")

    def test_a_turn_that_fails(self):
        self.reply = None
        self.wake()
        self.spoke("did not end well")


class Trace(unittest.TestCase):
    def test_the_debug_view_shows_it(self):
        from herald import debugui
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(debugtrace.config, "HOME", pathlib.Path(tmp)):
            trace = debugtrace.Trace(engine="claude", label="telegram")
            trace.close()
            debugtrace.Trace.after(trace.path, "silent", {"type": "silent turn", "text": "nothing changed"})
            last = json.loads(trace.path.read_text().splitlines()[-1])
        shown = debugui.normalize(last, 9)
        self.assertEqual(shown["name"], "silent turn")
        self.assertIn("nothing changed", shown["text"])


if __name__ == "__main__":
    unittest.main()
