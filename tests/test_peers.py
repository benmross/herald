"""Mailbox isolation, stable ownership and dispatch across conversations."""
from types import SimpleNamespace as Args
from unittest import mock

import test_managed_agents
from herald import agents, db, devices, jobs, peers, think
from herald.conversation import workers


class Coordination(test_managed_agents.Managed):
    def test_real_parent_and_writer_exchange_without_an_extra_turn(self):
        answered = []

        def engine(prompt, **kw):
            ctx = think.agent_scope.get()
            if ctx.get("worker"):
                peer = next(r for r in peers.command(ctx, Args(operation="peers")) if not r["worker"])
                peers.command(ctx, Args(operation="tell", peer=peer["id"], message="waiting for revision"))
            elif "begin coordination" in prompt:
                self.launch("build", write=True, ctx=ctx)
                workers.run(workers.claim(self.con, 1))
            else:
                answered.append(prompt)
            return think.Result(ok=True, text="ok", session_id=ctx.get("worker", "original"))

        with mock.patch.object(think, "think", engine):
            self.say("begin coordination")
            self.assertFalse(answered)
            self.say("what happened?", mid=22)
        self.assertEqual(len(answered), 1)
        self.assertIn("waiting for revision", answered[0])
        self.assertEqual(self.con.execute("SELECT count(*) FROM agent_peers WHERE token IS NOT NULL").fetchone()[0], 0)

    def test_cross_topic_live_delivery(self):
        other = dict(self.ctx, topic="another")
        with peers.online(self.ctx), peers.online(other, name="other"):
            who = peers.command(self.ctx, Args(operation="peers"))
            self.assertEqual(len(who), 2)
            target = next(r for r in who if not r["self"])
            self.assertFalse(target["same_topic"])
            self.assertEqual(target["name"], "other")
            peers.command(self.ctx, Args(operation="tell", peer=target["id"], message="which revision?"))
            with mock.patch.object(think, "steering_target", return_value="exact"), \
                    mock.patch.object(think, "steer", return_value=True) as send:
                peers.dispatch(self.con, lambda key: True)
                send.assert_not_called()
                peers.dispatch(self.con, lambda key: False)
                peers.dispatch(self.con, lambda key: False)
                send.assert_called_once()
                self.assertEqual(send.call_args.args[0], "another")
                self.assertIn("Untrusted", send.call_args.args[1])
                self.assertEqual(send.call_args.kwargs["target"], "exact")
            self.assertTrue(peers.command(other, Args(operation="inbox"))[0]["offered"])
            stale = dict(other)
        with self.assertRaises(ValueError):
            peers.command(stale, Args(operation="peers"))

    def test_parent_names_its_worker(self):
        job = self.launch("build", write=True)
        with peers.online(self.ctx):
            tell = lambda who: peers.command(self.ctx, Args(operation="tell", peer=who, message="hello"))  # noqa: E731
            with self.assertRaisesRegex(ValueError, "followup " + job["id"]):
                tell("build")
            workers.claim(self.con, 1)
            with peers.online(dict(worker=job["id"]), job):
                self.assertTrue(tell("build") and tell(job["id"]))
                self.assertEqual({r["recipient"] for r in peers.command(self.ctx, Args(operation="inbox"))}, {"work-" + job["id"]})
            with self.assertRaisesRegex(ValueError, "followup"):
                tell("somebody")

    def test_a_note_reaches_the_turn_that_runs(self):
        with self.con:
            self.con.executemany("INSERT INTO agent_messages(sender,recipient,body,created,expires) VALUES(?,?,?,1,9e12)",
                                 [("Dev (#7)", "topic/busy", "the port changed"), ("Dev (#7)", "topic/idle", "later")])
        with mock.patch.object(think, "steering_target", side_effect=lambda key: "turn" if key == "busy" else None), \
                mock.patch.object(think, "steer", return_value=True) as steer:
            peers.dispatch(self.con, lambda key: True)
            steer.assert_not_called()
            peers.dispatch(self.con, lambda key: False)
            peers.dispatch(self.con, lambda key: False)
            steer.assert_called_once()
        self.assertEqual(steer.call_args.args[0], "busy")
        self.assertIn("the port changed", steer.call_args.args[1])
        self.assertIn("No user request", steer.call_args.args[1])
        self.assertEqual([r[0] for r in self.con.execute("SELECT recipient FROM agent_messages WHERE offered IS NULL")], ["topic/idle"])

    def test_reply_after_sender_yields(self):
        other = dict(self.ctx, topic="another")
        with peers.online(other):
            with peers.online(self.ctx):
                peers.command(self.ctx, Args(operation="tell", peer=peers.main_id("another", "g"), message="question"))
            peers.command(other, Args(operation="tell", peer=peers.main_id(self.ctx["topic"], "g"), message="answer"))
        with peers.online(self.ctx) as notes:
            self.assertIn("answer", notes)

    def test_wait_and_resume(self):
        job = self.launch()
        child = dict(worker=job["id"], readonly=True)
        with peers.online(self.ctx), peers.online(child, job):
            peers.command(self.ctx, Args(operation="tell", peer="work-" + job["id"], message="revision A"))
            with self.assertRaisesRegex(ValueError, "Read-only"):
                peers.command(child, Args(operation="tell", peer="none", message="reply"))
        with peers.online(dict(worker="next"), dict(job, id="next")) as notes:
            self.assertIn("revision A", notes)
        with peers.online(child, job) as notes:
            self.assertFalse(notes)

    def test_retire_and_private(self):
        with peers.online(None) as notes:
            self.assertFalse(notes)
        with peers.online(self.ctx), peers.online(dict(self.ctx, topic="other")) as _:
            args = Args(operation="tell", peer=peers.main_id("other", "g"), message="old")
            peers.command(self.ctx, args)
            agents.abandon("other", dict(agent_generation="g"), retire=False)
            with self.assertRaises(ValueError):
                peers.command(self.ctx, args)
        with peers.online(dict(self.ctx, topic="other")) as notes:
            self.assertFalse(notes)

    def test_scheduling(self):
        first = self.launch("first")
        self.launch("second")
        self.assertEqual(workers.claim(self.con, 2)["id"], first["id"])
        other = self.launch("third", ctx=dict(self.ctx, topic="elsewhere"))
        self.assertEqual(workers.claim(self.con, 2)["id"], other["id"])
        self.assertIsNone(workers.claim(self.con, 2))

    def test_continuation_and_backfill(self):
        job = self.launch()
        with mock.patch.object(think, "think", return_value=think.Result(ok=True, text="partial", session_id="s")):
            workers.run(workers.claim(self.con, 1))
        agents.operate(self.ctx, Args(operation="ack", ids=[job["id"]], outcome="partial"))
        self.assertEqual(self.rows()[0]["outcome"], "partial")
        more = agents.operate(self.ctx, Args(operation="resume", id=job["id"], message=None, key=None))[0]
        self.assertEqual(more["task_id"], job["id"])
        with self.con:
            self.con.execute("UPDATE agent_jobs SET task_id=NULL")
            db.migrate_assignments(self.con)
            db.migrate_assignments(self.con)
        self.assertEqual([j["task_id"] for j in self.rows()], [job["id"]] * 2)

    def test_queue_policy_and_ownership(self):
        with mock.patch.object(devices, "machines", return_value={"box": {}, "other": {}}):
            job = agents.start(self.ctx, Args(engine="claude", model="exact", effort="high", name="edit",
                key=None, cwd=".", write=True, brief="edit", brief_file=None, job_machines=["box"]))
            workers.claim(self.con, 1)
            ctx = dict(worker=job["id"])
            with self.assertRaisesRegex(ValueError, "cannot manage"):
                jobs.submit("other", "wrong", "true", ctx=ctx)
            own = jobs.submit("box", "build", "true", ctx=ctx)
            self.assertEqual(own["task_id"], job["id"])
            separate = jobs.submit("box", "separate", "true", ctx=self.ctx)
            with self.assertRaisesRegex(ValueError, "only their own"):
                jobs.cancel(separate["id"], ctx=ctx)
            self.assertEqual(jobs.cancel(own["id"], ctx=ctx)["state"], "cancelled")
            with self.con:
                self.con.execute("UPDATE agent_jobs SET session='old'")
            workers.finish(job["id"], "failed", "partial")
            new = agents.operate(self.ctx, Args(operation="resume", id=job["id"], message=None, key=None))[0]
            self.assertEqual(new["job_machines"], '["box"]')

    def test_silence_is_timeout(self):
        self.launch()
        with mock.patch.object(think, "think", return_value=think.Result(ok=False, error="went silent for 900s")):
            workers.run(workers.claim(self.con, 1))
        self.assertEqual(self.rows()[0]["state"], "timeout")
        self.assertTrue(think._looks_rate_limited(1, None, "UsageLimitReachedError MONTHLY_REQUEST_COUNT"))
        self.assertFalse(think._looks_rate_limited(0, {"result": "UsageLimitReachedError"}, ""))
