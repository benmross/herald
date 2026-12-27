"""How fast logins are used, who keeps a share, and pausing before a limit."""
import datetime as dt
import json
import time
from types import SimpleNamespace as Args
from unittest import mock

import test_worker_logins
from herald import agents, capacity, claude_accounts as ca, config, pace, think, waiting
from herald.conversation import workers

A, B = "account1@example.com", "account2@example.com"


class Pace(test_worker_logins.Fixture):
    def samples(self, login, *points, ends=None, engine="claude"):
        """points: (minutes ago, percent)"""
        now, self.ends = time.time(), ends or time.time() + 4 * 3600
        with self.con:
            self.con.executemany("INSERT INTO login_samples VALUES(?,?,?,?,?)",
                                 [(engine, login, now - m * 60, used, self.ends) for m, used in points])

    def running(self, name, login=A, **kw):
        self.start(name=name, cwd=str(self.dir(name)), **kw)
        job = workers.claim(self.con, 0)
        with self.con:
            self.con.execute("UPDATE agent_jobs SET session=?,account=?,started=? WHERE id=?", ("s-" + name, json.dumps(
                {"claude_account_preference": {"email": login}}), time.time() - 1800, job["id"]))
        return job["id"]

    def dir(self, name):
        (self.tmp / name).mkdir(exist_ok=True)
        return self.tmp / name

    def view(self, login=A):
        return next(v for v in pace.outlook(self.con) if v.login.name == login)

    # -- forecast

    def test_the_present_pace_says_when_it_runs_out(self):
        self.running("one")
        self.samples(A, (50, 10), (20, 40), (10, 60), (0, 80))
        view = self.view()
        self.assertAlmostEqual(view.rate, 2, delta=.1)
        self.assertAlmostEqual((view.empty_at - time.time()) / 60, 10, delta=1)
        self.assertIn("runs out about", pace.describe(view))
        self.samples(B, (20, 10), (0, 12))
        self.assertIsNone(self.view(B).empty_at)

    def test_a_worker_that_has_just_begun_counts_by_what_its_kind_uses(self):
        self.running("one")
        self.samples(A, (0, 80))
        self.assertAlmostEqual(self.view().rate, 130_000 / 140_000, delta=.01)

    def test_a_sudden_burst_counts_at_once(self):
        self.running("listener")
        self.samples(A, (20, 1), (2, 2), (0, 42))
        self.assertAlmostEqual((self.view().empty_at - time.time()) / 60, 3, delta=.5)

    def test_pace_is_learnt_from_runs(self):
        for i in range(4):
            job = self.start(name=f"w{i}", key=str(i))["id"]
            with self.con:
                self.con.execute("""INSERT INTO runs(ts,label,engine,model,session_id,duration_ms,input_tokens,cache_read,output_tokens)
                    VALUES(?,?,?,?,?,?,?,?,?)""", (dt.datetime.now(dt.timezone.utc).isoformat(), "agent:" + job, "claude", "x", f"s{i}",
                    600_000, 1_000_000, 0, 200_000))
        pace._learnt.clear()
        found = pace.demand(dict(engine="claude", model="exact", effort="high", writable=1))
        self.assertEqual((found.rate, found.units), (200_000, 2_000_000))
        self.assertEqual(pace.units("codex", dict(input_tokens=1000, cache_read=900, cache_write=0, output_tokens=10)), 100 + 90 + 50)

    def test_times(self):
        noon = dt.datetime.now(config.tz()).replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
        self.assertEqual(pace.moment("45m", now=noon), noon + 2700)
        self.assertEqual(pace.moment("8:30PM", now=noon), noon + 8.5 * 3600)
        self.assertEqual(pace.moment("20:30", now=noon), noon + 8.5 * 3600)
        self.assertGreater(pace.moment("8:30AM", now=noon), noon + 19 * 3600)
        with mock.patch.object(pace, "logins", return_value=[pace.Login("codex", "a", 100, noon + 60, noon), pace.Login("codex", "b", 9, noon + 30, noon)]):
            self.assertEqual(pace.moment("reset", "codex", now=noon), noon + 30 + 90)
            self.assertEqual(pace.moment("reset:codex:a", now=noon), noon + 60 + 90)
            for bad in ("reset", "reset:nobody", "soon", "yesterday"):
                with self.assertRaises(ValueError):
                    pace.moment(bad, now=noon)

    # -- reserves

    def keep(self, percent=30, match="sound*", hours=1):
        with mock.patch.object(pace, "logins", return_value=[pace.Login("claude", A, 0, None, 0), pace.Login("claude", B, 0, None, 0)]), self.con:
            return pace.reserve(self.con, self.ctx["topic"], "claude:" + A, percent, match, time.time() + hours * 3600)

    def test_a_reserve_is_only_for_those_it_names(self):
        self.keep()
        self.rows_[0]["usage"]["fiveHour"]["pct"] = 75
        self.rows_[1]["usage"]["fiveHour"]["pct"] = 100
        self.start(name="builder")
        with mock.patch.object(think, "think") as engine:
            workers.run(workers.claim(self.con, 0))
            engine.assert_not_called()
        row = self.rows()[0]
        self.assertEqual(row["state"], "waiting")
        self.assertIn("reserved", row["blocked"])
        self.assertAlmostEqual(row["retry_at"], time.time() + 1800, delta=60)  # the reset comes before its end
        self.start(name="sound-last", cwd=str(self.dir("s")))
        self.assertEqual(self.run_next(think.Result(ok=True, text="ok"))["claude_account_preference"]["email"], A)

    def test_reserves_have_limits(self):
        with self.assertRaises(ValueError):
            self.keep(percent=95)
        with self.assertRaises(ValueError):
            self.keep(hours=30)
        self.keep(60)
        with self.assertRaises(ValueError):
            self.keep(60)

    # -- pausing in time

    def ask(self, asked=None):
        asked = set() if asked is None else asked
        with mock.patch.object(think, "steer", return_value=True) as steer, mock.patch.object(think, "asleep", return_value=False):
            workers.look_ahead(self.con, asked)
        return [c.args[0].removeprefix("agent-") for c in steer.call_args_list]

    def warnings(self):
        return [r["outcome"] for r in self.con.execute("SELECT outcome FROM waits WHERE kind='usage' ORDER BY created")]

    def test_the_topic_is_warned_once_and_early(self):
        self.running("one")
        self.samples(A, (20, 40), (0, 60))
        self.assertEqual(self.ask(), [])
        self.ask()
        self.assertEqual(len(self.warnings()), 1)
        self.assertIn("runs out about", self.warnings()[0])
        self.assertIn("early warning", waiting.describe(dict(self.con.execute("SELECT * FROM waits").fetchone())))

    def test_no_warning_when_the_reset_comes_first(self):
        self.running("one")
        self.samples(A, (20, 40), (0, 60), ends=time.time() + 45 * 60)
        self.ask()
        self.assertEqual(self.warnings(), [])

    def test_the_lowest_priority_pauses_first(self):
        low, high = self.running("extra", priority="low"), self.running("main", priority="high")
        asked = set()
        self.samples(A, (20, 60), (0, 93))
        self.assertEqual(self.ask(asked), [low])
        self.assertEqual(self.ask(asked), [], "the other goes on while the first one ends")
        with self.con:
            self.con.execute("UPDATE agent_jobs SET state='waiting' WHERE id=?", (low,))
        self.assertEqual(self.ask({low}), [high])
        self.assertIn("extra", self.warnings()[0])

    def test_others_pause_before_they_reach_a_reserve(self):
        self.keep(30)
        builder, sound = self.running("builder"), self.running("sound")
        self.samples(A, (20, 40), (0, 67))
        self.assertEqual(self.ask(), [builder])
        self.assertIn("kept for sound*", self.warnings()[0])
        self.assertNotIn(sound, self.ask())

    def test_a_paused_worker_waits_and_goes_on_in_its_session(self):
        self.start(name="builder")
        until = time.time() + 3000

        def engine(prompt, **kw):
            kw["on_progress"](think.Progress("session", "child"))
            workers._pausing[self.rows()[0]["id"]] = (until, "it is nearly used up")
            return think.Result(ok=True, session_id="child", text="walls done, roof next\n" + workers.PAUSED_FOR_USAGE)
        with mock.patch.object(think, "think", engine):
            workers.run(workers.claim(self.con, 0))
        row = self.rows()[0]
        self.assertEqual((row["state"], row["retry_at"], row["report"], row["finished"]), ("waiting", until, "walls done, roof next", None))
        workers.due_resets(self.con, until + 1)
        self.assertEqual(workers.claim(self.con, 0)["session"], "child")

    # -- starting later, moving on

    def test_start_after_a_time(self):
        job = self.start(name="later", after="45m")
        self.assertEqual(job["state"], "waiting")
        self.assertIn("starts", job["blocked"])
        self.start(name="now")  # same directory: one that has not begun owns nothing
        self.assertEqual(workers.claim(self.con, 0)["name"], "now")
        with self.con:
            self.con.execute("UPDATE agent_jobs SET state='done' WHERE name='now'")
        workers.due_resets(self.con, time.time() + 2800)
        ready = workers.claim(self.con, 0)
        self.assertEqual((ready["name"], ready["steering"]), ("later", ""))

    def test_a_parked_worker_moves_to_another_engine(self):
        old = self.running("builder")
        with self.con:
            self.con.execute("UPDATE agent_jobs SET state='waiting',retry_at=?,report='walls done' WHERE id=?", (time.time() + 9000, old))
        go = Args(id=old, login=None, engine="codex", model="exact", effort="high")
        new = agents.move(self.ctx, go)
        self.assertEqual((new["engine"], new["state"]), ("codex", "queued"))
        self.assertIn("walls done", new["brief"])
        rows = {r["id"]: r for r in self.rows()}
        self.assertEqual(rows[old]["state"], "cancelled")
        self.assertTrue(rows[old]["acknowledged"])
        self.assertEqual(agents.move(self.ctx, go)["id"], new["id"], "asked twice, moved once")
        self.assertEqual(workers.claim(self.con, 0)["id"], new["id"])

    def test_commands(self):
        job = self.running("one")
        self.samples(A, (20, 40), (0, 60))
        self.assertIn("60% used", agents.plan_command(self.ctx, Args(operation="forecast"))[0])
        agents.plan_command(self.ctx, Args(operation="priority", id=job, level="low"))
        self.assertIn("one (low)", agents.plan_command(self.ctx, Args(operation="forecast"))[0])
        with self.assertRaises(ValueError):
            agents.plan_command(dict(self.ctx, topic="another"), Args(operation="priority", id=job, level="high"))

    def test_a_checkpoint_is_told_once(self):
        rows = [dict(id=str(i), name="n", state="done", checkpoint="the plan", report="r") for i in range(4)]
        self.assertEqual(workers.reports(rows).count("the plan"), 1)
