"""Exercise concurrent workers and planned reloads without launching any engine."""
from types import SimpleNamespace as Args
from unittest import mock

import test_worker_logins
from herald import activity, admission, devices, peers, think
from herald.conversation import core, workers


class Admission(test_worker_logins.Fixture):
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
        with mock.patch.object(admission, "pressure", return_value=True):
            supervisor.tick(self.con)
        self.assertEqual(self.rows()[0]["state"], "queued")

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

    def test_checkpoint_and_no_new_launches(self):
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
            self.assertIsNone(workers.claim(self.con, 0))
            core._maybe_restart()
            restart.assert_not_called()
            with self.con:
                self.con.execute("UPDATE agent_jobs SET state='waiting' WHERE state='running'")
            core._maybe_restart()
            restart.assert_called_once()
        workers.recover(self.con)
        self.assertEqual(self.rows()[0]["state"], "waiting")
        self.assertEqual(workers.claim(self.con, 0)["name"], "another")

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
