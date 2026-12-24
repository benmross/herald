"""The record of a long run, who is given it, and the watch that wakes an idle
topic: quiet while anything is under way, gone when the user is there."""
import json
import os
import time
import unittest
from types import SimpleNamespace as Args
from unittest import mock

import surface_harness as harness
import test_managed_agents
from test_surfaces_e2e import KEY
from herald import agents, devices, jobs, longrun, think, waiting
from herald.conversation import core, waits, workers


class Fixture(test_managed_agents.Managed):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(devices, "machines", lambda: {"here": {"local": True}})
        p.start()
        self.addCleanup(p.stop)
        self.clock = time.time()
        for module in (longrun, waits):
            p = mock.patch.object(module.time, "time", lambda: self.clock)
            p.start()
            self.addCleanup(p.stop)

    def cli(self, op, ctx=None, **kw):
        fields = dict(op=op, json=False, goal=None, until=None, branch=None, next=None, decision=None, why="done")
        with mock.patch.dict(os.environ, {"HERALD_AGENT_SCOPE": json.dumps(self.ctx if ctx is None else ctx)}), mock.patch("sys.stderr"):
            return longrun.command(Args(**{**fields, **kw}))

    def watch(self):
        self.assertEqual(self.cli("set", goal="light the cave", next=["bake", "compare"], branch=["app: cave"], decision=["merge?"]), 0)
        self.assertEqual(self.cli("watch", until="6h"), 0)
        self.ts["last_ts"] = self.clock

    def later(self, seconds):
        """Time passes, and the daemon looks once."""
        self.clock += seconds
        waits.look_after(self.state, KEY)
        return len(self.thinks)

    def state_(self):
        run = longrun.get(KEY)
        return run["state"], run["note"]

    def user(self, text, mid=40):
        message = harness.message(text, surface="fake", chat="fake", thread=5, mid=mid, general=False)
        with mock.patch.object(core, "_maybe_restart"):
            core._dispatch(message, self.state)


for name in [n for n in dir(test_managed_agents.Managed) if n.startswith("test_")]:
    setattr(Fixture, name, None)


class Record(Fixture):
    def test_a_field_replaces_and_stays_small(self):
        self.cli("set", goal="light the cave", next=["bake", "compare"])
        self.cli("set", next=["compare"])
        run = longrun.get(KEY)
        self.assertEqual((run["goal"], run["next_steps"]), ("light the cave", ["compare"]))
        self.assertEqual(self.cli("set", next=["x"] * 13), 2)
        self.assertEqual(self.cli("set", next=["x" * 301]), 2)
        self.assertEqual(longrun.get(KEY)["next_steps"], ["compare"])
        self.cli("set", next=[""])
        self.assertEqual(longrun.get(KEY)["next_steps"], [])

    def test_what_runs_is_read_and_not_remembered(self):
        self.cli("set", goal="g")
        job = self.launch("painter")["id"]
        bake = jobs.submit("here", "bake", "true", ctx=self.ctx)
        shown = longrun.text(longrun.get(KEY))
        self.assertIn("worker painter", shown)
        self.assertIn("machine job bake", shown)
        workers.finish(job, "done", "x")
        jobs.cancel(bake["id"])
        with self.con:
            self.con.execute("UPDATE agent_jobs SET acknowledged=1")
        self.assertIn("Under way: nothing", longrun.text(longrun.get(KEY)))

    def test_a_successor_reads_it_first_and_a_new_conversation_does_not(self):
        self.cli("set", goal="light the cave", next=["bake"])
        self.ts["last_ts"] = self.clock
        self.say("go on")
        self.assertNotIn("light the cave", self.thinks[-1]["prompt"], "the session that wrote it knows it")
        self.ts.update(context_tokens=90, context_window=100)
        self.say("go on", mid=12)
        self.assertIsNone(self.thinks[-1]["resume"])
        self.assertIn("Goal: light the cave", self.thinks[-1]["prompt"])
        self.say("/new", mid=13)
        self.say("something else", mid=14)
        self.assertNotIn("light the cave", self.thinks[-1]["prompt"])
        self.cli("set", goal="paint")
        self.assertEqual(longrun.get(KEY)["next_steps"], [], "a new run inherits nothing")

    def test_only_the_conversation_writes_it(self):
        self.assertEqual(self.cli("set", ctx={"worker": "w"}, goal="x"), 2)
        self.assertEqual(self.cli("set", ctx={"topic": "terminal"}, goal="x"), 2)
        self.assertEqual(self.cli("show", ctx={"topic": "terminal"}), 0)
        self.assertEqual(self.cli("watch", until="6h"), 2, "no goal")
        self.cli("set", goal="x")
        self.assertEqual(self.cli("watch"), 2, "no end")
        self.assertIsNone(longrun.get(KEY)["ends_at"])

    def test_times(self):
        now = 1798106400.0  # 5:00 AM in New York on 24 December 2026
        import zoneinfo
        with mock.patch.object(longrun.config, "tz", return_value=zoneinfo.ZoneInfo("America/New_York")):
            noon = longrun.when("12:00", now)
            self.assertEqual(noon - now, 7 * 3600)
            self.assertEqual((longrun.when("12:00 PM", now), longrun.when("7h", now), longrun.when("2026-12-24 12:00", now)), (noon,) * 3)
            self.assertEqual(longrun.when("4:00 AM", now) - now, 23 * 3600)
            for bad in ("", "noonish", "25:00", "13:00 PM", "2026-12-24 04:00"):
                with self.assertRaises(ValueError):
                    longrun.when(bad, now)


class Watch(Fixture):
    def test_an_idle_topic_is_woken_and_ever_more_rarely_if_that_leads_to_nothing(self):
        self.watch()
        self.assertEqual(self.later(30), 0, "it has only just gone quiet")
        self.assertEqual(self.later(31), 1)
        prompt = self.thinks[0]["prompt"]
        for part in ("No new user message", "not an approval", "Goal: light the cave", "- bake"):
            self.assertIn(part, prompt)
        self.assertEqual(self.thinks[0]["resume"], "original")
        self.assertEqual(self.later(61), 1)
        self.assertEqual(self.later(120), 2)
        self.assertEqual(self.later(181), 2)
        self.assertEqual(self.later(400), 3)
        self.assertIn("started nothing", self.thinks[-1]["prompt"])
        self.cli("set", next=["bake", "compare"])
        self.assertEqual(self.later(61), 3, "the same words again are no progress")
        self.cli("set", next=["compare"])
        self.assertEqual(self.later(61), 4)

    def test_quiet_while_something_is_outstanding(self):
        self.watch()
        begin = {
            "a worker": lambda: self.launch("w"), "a job": lambda: jobs.submit("here", "bake", "true", ctx=self.ctx),
            "a wait": lambda: waiting.add(self.ctx, "unit", "x", machine="here"),
            "a turn": lambda: core.tgturns.receive(core.local_inbound(self.fake.address_for(KEY), "x"), KEY)}
        end = {"a worker": "UPDATE agent_jobs SET acknowledged=1", "a job": "UPDATE device_jobs SET finished=1",
               "a wait": "UPDATE waits SET state='delivered'", "a turn": "UPDATE telegram_turns SET status='done'"}
        for what, start in begin.items():
            with self.subTest(what):
                before = len(self.thinks)
                start()
                self.assertEqual(self.later(7000), before)
                with self.con:
                    self.con.execute(end[what])
                    self.con.execute("UPDATE topic_runs SET woken=NULL")
                self.clock -= 7000
                self.assertEqual(self.later(61), before + 1)
        core._lock_for(KEY).acquire()
        self.assertEqual(self.later(7000), len(self.thinks))
        core._lock_for(KEY).release()

    def test_a_limit_card_holds_it(self):
        self.watch()
        self.ts["limit_choice"] = {"waiting": True}
        self.assertEqual(self.later(7000), 0)
        self.assertEqual(self.state_()[0], "watching")

    def test_the_user_writing_pauses_it_at_once(self):
        self.watch()
        self.user("I'm up, let me look at it")
        self.assertEqual(self.state_(), ("open", "the user wrote"))
        self.assertIn("is paused because the user wrote", self.thinks[-1]["prompt"])
        self.assertEqual(self.later(7000), 1)
        self.cli("watch")
        self.assertEqual(self.later(100), 2, "turned on again with the same end")

    def test_stop_new_private_and_the_end_time(self):
        for text, state in (("/stop", ("open", "the user said stop")), ("/new", ("ended", "the conversation was left"))):
            self.watch()
            self.user(text)
            self.assertEqual(self.state_(), state)
            self.assertEqual(self.later(7000), 0)
        self.ts["agent_generation"] = "g"
        self.watch()
        core._ingress_private.add(KEY)
        self.assertEqual((self.later(100), self.state_()[0]), (0, "open"))
        core._ingress_private.clear()
        self.watch()
        self.assertEqual((self.later(6 * 3600), self.state_()), (0, ("open", "its time is over")))

    def test_it_hands_over_when_the_context_is_full(self):
        self.watch()
        self.ts.update(context_tokens=90, context_window=100)
        self.assertEqual(self.later(61), 1)
        self.assertIsNone(self.thinks[0]["resume"])
        self.assertIn("which you take over", self.thinks[0]["prompt"])

    def test_the_daemon_looks_at_it(self):
        self.watch()
        self.clock += 61
        watcher = waits.Watcher(self.state)
        with mock.patch.object(watcher, "_look", lambda key, target, *args: target(*args)):
            watcher.tick()
        self.assertEqual(len(self.thinks), 1)
        self.assertEqual([r[0] for r in self.con.execute("SELECT status FROM telegram_turns")], ["done"])


if __name__ == "__main__":
    unittest.main()
