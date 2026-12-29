"""Exercise concurrent workers and planned reloads without launching any engine."""
import time
from types import SimpleNamespace as Args
from unittest import mock

import test_worker_logins
from herald import activity, admission, devices, peers, think
from herald.conversation import core, workers


class Admission(test_worker_logins.Fixture):
    real_pressure = staticmethod(admission.pressure)

    def start_one(self, name, **kw):
        return self.start(name=name, **kw)

    def test_unlimited_and_explicit_override(self):
        for i in range(6):
            self.start_one(str(i), write=False)
        for i in range(6):
            self.assertEqual(workers.claim(self.con, 0)["name"], str(i))
        self.start_one("extra", write=False)
        self.assertIsNone(workers.claim(self.con, 4))

    def test_pressure_holds_queued_work(self):
        self.start_one("edit")
        supervisor = workers.Supervisor(self.state)
        with mock.patch.object(admission, "pressure", return_value="low available memory: 1 GB"):
            supervisor.tick(self.con)
        self.assertEqual(self.rows()[0]["state"], "queued")
        self.assertEqual(self.rows()[0]["blocked"], "low available memory: 1 GB")

    def test_clean_file_cache_is_not_held_memory(self):
        mib = admission.MIB
        stat = dict(anon=500, shmem=300, active_file=2000, inactive_file=4000, file_dirty=10, file_writeback=0, slab_reclaimable=200)
        (self.tmp / "memory.current").write_text(str(7100 * mib))
        (self.tmp / "memory.stat").write_text("\n".join(f"{k} {v * mib}" for k, v in stat.items()))
        self.assertEqual(admission._held(self.tmp) // mib, 910)  # files in /tmp (shmem) and dirty pages stay counted
        (self.tmp / "memory.stat").unlink()
        self.assertEqual(admission._held(self.tmp) // mib, 7100)
        with mock.patch.object(admission, "headroom", return_value=(500, "3 GB available")):
            self.assertIn("3 GB available", self.real_pressure())
        with mock.patch.object(admission, "headroom", return_value=(5000, "")):
            self.assertIsNone(self.real_pressure())

    def test_a_worker_held_open_is_asked_once(self):
        self.start_one("edit")
        job = workers.claim(self.con, 0)
        supervisor = workers.Supervisor(self.state)
        rows = lambda: self.con.execute("SELECT id,attempt,state,engine FROM agent_jobs").fetchall()  # noqa: E731
        with mock.patch.object(think, "asleep", return_value=True), mock.patch.object(think, "steer", return_value=True) as steer:
            for at in (0, 30, 61, 200, 900):
                supervisor.nudge(rows(), 1000 + at)
            steer.assert_called_once_with("agent-" + job["id"], workers.LEFTOVER)
            with mock.patch.object(think, "asleep", return_value=False):
                supervisor.nudge(rows(), 2000)  # it works again, and sleeps again
            supervisor.nudge(rows(), 2100)
            supervisor.nudge(rows(), 2300)
            steer.assert_called_once()

    def test_a_patient_restart_has_no_deadline(self):
        with mock.patch.object(activity, "RESTART_REQUEST", self.tmp / "restart.json"), \
                mock.patch.object(activity, "pending_restart", new=self.read_request):
            activity.request_restart(["test"], "first", soon=True, patient=True)
            activity.request_restart(["test"], "another session's")
            self.assertNotIn("requested_at", self.read_request())
            self.assertFalse(activity.expired(self.read_request()))

    def test_a_restart_leaves_running_sessions_alone_by_default(self):
        with mock.patch.object(activity, "RESTART_REQUEST", self.tmp / "restart.json"), \
                mock.patch.object(activity, "pending_restart", new=self.read_request), \
                mock.patch.object(activity, "active", return_value=[]), \
                mock.patch.object(think, "steer", return_value=True) as steer, \
                mock.patch.object(core.subprocess, "run") as restart:
            activity.request_restart(["test"], "a change")
            self.assertIsNone(activity.pausing())
            job = self.start_one("edit")
            workers.claim(self.con, 0)
            with self.con:
                self.con.execute("UPDATE agent_jobs SET session='saved'")
                self.con.execute("""INSERT INTO waits(id,topic,generation,worker,kind,target,created)
                    VALUES('w','topic','g',?,'process','42',1)""", (job["id"],))
            supervisor = workers.Supervisor(self.state)
            supervisor.running[job["id"]] = mock.Mock(is_alive=lambda: True)
            supervisor.look_at = time.time() + 99
            with mock.patch.object(think, "asleep", return_value=True), mock.patch.object(activity, "expired", return_value=False):
                supervisor.tick(self.con)
                core._maybe_restart()  # held open by a command of its own, which a restart would end
            restart.assert_not_called()
            steer.assert_not_called()
            with self.con:
                self.con.execute("UPDATE agent_jobs SET state='waiting'")
            core._maybe_restart()
            restart.assert_called_once()

    def test_a_request_can_hurry_an_earlier_one(self):
        with mock.patch.object(activity, "RESTART_REQUEST", self.tmp / "restart.json"), \
                mock.patch.object(activity, "pending_restart", new=self.read_request):
            activity.request_restart(["test"], "whenever")
            activity.request_restart(["test"], "now please", soon=True)
            self.assertIn("requested_at", self.read_request())
            activity.request_restart(["test"], "whenever")
            self.assertIn("requested_at", self.read_request())

    def test_claims_are_all_or_nothing(self):
        a, b = "repo:project/main", "repo:project/deploy/staging"
        with mock.patch.object(devices, "LEASES", self.tmp / "leases.json"), mock.patch.object(
                devices, "LOCK", self.tmp / "leases.lock"):
            lease, _ = devices.claim(b, "another topic", exclusive=True, by="other")
            job = self.start_one("edit", owns=[a, b])
            self.assertIsNone(workers.claim(self.con, 0))
            self.assertIn(b, self.rows()[0]["blocked"])
            self.assertEqual(len(devices.leases()), 1)
            with self.assertRaises(ValueError):
                devices.release(lease["id"], requester="wrong")
            devices.release(lease["id"], requester="other")
            claimed = workers.claim(self.con, 0)
            self.assertEqual({r["assignment"] for r in devices.leases()}, {job["id"]})
            self.assertFalse(devices.claim(a, "new", exclusive=True)[0])
            workers.run(claimed)
            self.assertFalse(devices.leases())

    def test_checkpoint_allows_new_launches(self):
        job = self.start_one("edit")
        workers.claim(self.con, 0)
        with self.con:
            self.con.execute("UPDATE agent_jobs SET session='saved'")
        self.start_one("another", write=False)
        live = [dict(key="agent-" + job["id"], pid=42, service="telegram")]
        with mock.patch.object(activity, "active", return_value=live):
            self.assertEqual(activity.checkpoint_workers(), 1)
            self.assertEqual(activity.checkpoint_workers(), 0)
        self.assertIn("wait process 42", self.rows()[0]["steering"])
        with mock.patch.object(activity, "pending_restart", return_value={"units": ["test"]}), \
                mock.patch.object(activity, "active", return_value=[]), mock.patch.object(
                    activity, "clear_restart_request"), mock.patch.object(core.subprocess, "run") as restart:
            another = workers.claim(self.con, 0)
            self.assertEqual(another["name"], "another")
            workers.finish(another["id"], "done", "finished")
            core._maybe_restart()
            restart.assert_not_called()
            with self.con:
                self.con.execute("UPDATE agent_jobs SET state='waiting' WHERE state='running'")
            core._maybe_restart()
            restart.assert_called_once()
        workers.recover(self.con)
        self.assertEqual(self.rows()[0]["state"], "waiting")
        self.assertIsNone(workers.claim(self.con, 0))

    def restart(self, age, active):
        request = {"units": ["test"], "requested_at": time.time() - age}
        with mock.patch.object(activity, "pending_restart", return_value=request), \
                mock.patch.object(activity, "active", return_value=[dict(key=k) for k in active]), \
                mock.patch.object(activity, "clear_restart_request"), \
                mock.patch.object(core.subprocess, "run") as restart:
            core._maybe_restart()
            return restart.called

    def test_supervisor_still_launches_while_pending(self):
        self.start_one("new")
        supervisor = workers.Supervisor(self.state)
        with mock.patch.object(activity, "pending_restart", return_value={"units": ["test"]}), \
                mock.patch.object(workers.threading, "Thread") as thread:
            supervisor.tick(self.con)
            thread.return_value.start.assert_called_once()
        self.assertEqual(self.rows()[0]["state"], "running")

    def test_repeated_requests_keep_the_deadline(self):
        with mock.patch.object(activity, "RESTART_REQUEST", self.tmp / "restart.json"), \
                mock.patch.object(activity, "pending_restart", new=self.read_request):
            activity.request_restart(["test"], "initial", soon=True)
            first = self.read_request()["requested_at"]
            activity.request_restart(["test"], "again")
            self.assertTrue(activity.pausing())
            self.assertEqual(self.read_request()["requested_at"], first)

    def read_request(self):
        import json
        path = activity.RESTART_REQUEST
        return json.loads(path.read_text()) if path.exists() else None

    def test_supervisor_asks_new_workers_once_per_attempt(self):
        job = self.start_one("edit")
        workers.claim(self.con, 0)
        with self.con:
            self.con.execute("UPDATE agent_jobs SET session='saved'")
        supervisor = workers.Supervisor(self.state)
        live = [dict(key="agent-" + job["id"], pid=42, service="telegram")]
        with mock.patch.object(activity, "active", return_value=live), \
                mock.patch.object(activity, "pending_restart", return_value={"units": ["test"]}), \
                mock.patch.object(think, "steer", return_value=True) as steer:
            supervisor.tick(self.con)
            supervisor.tick(self.con)
            steer.assert_called_once()
            self.assertIn("wait process 42", steer.call_args.args[1])
            self.assertIsNone(self.rows()[0]["steering"])

    def test_reader_can_pause_without_a_wait(self):
        self.start_one("read", write=False, read_only=True)
        with mock.patch.object(activity, "pending_restart", return_value={"units": ["test"]}), \
                mock.patch.object(think, "think", return_value=think.Result(
                    ok=True, session_id="reader", text=activity.PAUSED)):
            workers.run(workers.claim(self.con, 0))
        self.assertEqual(self.rows()[0]["state"], "waiting")
        workers.recover(self.con)
        self.assertEqual(workers.claim(self.con, 0)["session"], "reader")

    def test_saved_wait_with_held_result_does_not_block(self):
        job = self.start_one("edit")
        workers.claim(self.con, 0)
        with self.con:
            self.con.execute("UPDATE agent_jobs SET session='saved'")
            self.con.execute("""INSERT INTO waits(id,topic,generation,worker,kind,target,created)
                VALUES('w','topic','g',?,'process','42',1)""", (job["id"],))
        active = ["agent-" + job["id"]]
        self.assertFalse(self.restart(10, active))
        with mock.patch.object(think, "asleep", return_value=True):
            self.assertTrue(self.restart(10, active))
        workers.recover(self.con)
        self.assertEqual(self.rows()[0]["state"], "waiting")
        self.assertIsNone(workers.claim(self.con, 0))

    def test_deadline_resumes_only_unfinished_saved_worker(self):
        job = self.start_one("edit")
        workers.claim(self.con, 0)
        for name in ("finished", "cancelled"):
            self.start_one(name, write=False)
            workers.claim(self.con, 0)
        with self.con:
            self.con.execute("UPDATE agent_jobs SET session=name")
            self.con.execute("UPDATE agent_jobs SET state='cancelling' WHERE name='cancelled'")
        active = ["agent-" + job["id"]]
        self.assertFalse(self.restart(298, active))
        self.assertTrue(self.restart(301, active))
        workers.finish(self.rows()[1]["id"], "done", "already finished")
        workers.recover(self.con)
        workers.recover(self.con)
        self.assertEqual([r["state"] for r in self.rows()], ["queued", "done", "cancelled"])
        resumed = workers.claim(self.con, 0)
        self.assertEqual(resumed["session"], "edit")
        self.assertIn("Rerun interrupted", resumed["steering"])
        self.assertIsNone(workers.claim(self.con, 0))

    def test_only_journalled_chats_can_be_interrupted(self):
        self.assertFalse(self.restart(301, ["chat"]))
        with self.con:
            self.con.execute("""INSERT INTO telegram_turns(id,topic,status,payload,session_id,created_at,updated_at)
                VALUES('turn','chat','running','{}','saved',1,1)""")
        with mock.patch.dict(core._running_turns, chat="turn"):
            self.assertFalse(self.restart(299, ["chat"]))
            self.assertTrue(self.restart(301, ["chat"]))
            with self.con:
                self.con.execute("""UPDATE telegram_turns SET payload='{"meta":{"approval_session":"saved"}}'""")
            self.assertFalse(self.restart(301, ["chat"]))

    def test_quota_reset_parks_until_owner_recovers(self):
        self.start_one("edit", login="1", wait_reset=True)
        def stop(prompt, **kwargs):
            from herald import claude_accounts as ca
            ca.bind("saved", self.rows_[0])
            self.rows_[0]["usage"]["fiveHour"]["pct"] = 100
            return think.Result(ok=False, session_id="saved", error="usage limit", rate_limited=True)
        with mock.patch.object(think, "think", stop):
            workers.run(workers.claim(self.con, 0))
        job = self.rows()[0]
        self.assertEqual(job["state"], "waiting")
        self.assertTrue(job["retry_at"])
        workers.recover(self.con)
        workers.due_resets(self.con, job["retry_at"] - 1)
        self.assertIsNone(workers.claim(self.con, 0))
        workers.due_resets(self.con, job["retry_at"])
        ready = workers.claim(self.con, 0)
        self.assertEqual(ready["session"], "saved")
        self.assertIn("partial work", ready["steering"])

    def test_new_work_waits_for_first_verified_opening(self):
        for row in self.rows_:
            row["usage"]["fiveHour"]["pct"] = 100
        self.start_one("new", wait_reset=True)
        with mock.patch.object(think, "think") as launch:
            workers.run(workers.claim(self.con, 0))
            launch.assert_not_called()
        job = self.rows()[0]
        self.assertEqual(job["state"], "waiting")
        self.assertIsNone(job["session"])
        import time
        self.assertAlmostEqual(job["retry_at"], time.time() + 1800, delta=300)
        self.rows_[0]["usage"]["fiveHour"]["pct"] = 0
        workers.due_resets(self.con, job["retry_at"])
        workers.run(workers.claim(self.con, 0))
        self.assertEqual(self.rows()[0]["state"], "done")

    def test_scoped_peer_access(self):
        task = self.start_one("edit", peers="topic")
        workers.claim(self.con, 0)
        ctx = dict(worker=task["id"])
        other = dict(self.ctx, topic="other")
        with peers.online(ctx, task), peers.online(other), peers.online(self.ctx):
            self.assertEqual(len(peers.command(ctx, Args(operation="peers"))), 2)
            self.assertEqual(len(peers.command(other, Args(operation="peers"))), 2)
            with self.assertRaises(ValueError):
                peers.command(other, Args(operation="tell", peer="work-" + task["id"], message="test"))
        with peers.online(ctx, dict(task, policy='{"peers":"off"}')):
            self.assertNotIn("peer_token", ctx)
