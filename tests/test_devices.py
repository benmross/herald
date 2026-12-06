"""Device claims and probe parsing, offline: no SSH, no tailscale, no browser."""
import datetime as dt
import pathlib
import tempfile
import unittest
from unittest import mock

from herald import devices, preview


class Claims(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.patches = [
            mock.patch.object(devices, "LEASES", self.tmp / "leases.json"),
            mock.patch.object(devices, "LOCK", self.tmp / "leases.lock"),
            mock.patch.object(devices, "machines", lambda: {"box": {"ssh": "box"}, "mac": {}}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_shared_claims_stack_and_exclusive_blocks(self):
        a, _ = devices.claim("box", "build", by="s1")
        b, _ = devices.claim("box", "tests", by="s2")
        self.assertTrue(a and b)
        none, conflicts = devices.claim("box", "gpu render", exclusive=True, by="s3")
        self.assertIsNone(none)
        self.assertEqual({c["what"] for c in conflicts}, {"build", "tests"})
        devices.release("box")
        c, _ = devices.claim("box", "gpu render", exclusive=True, by="s3")
        self.assertTrue(c)
        blocked, conflicts = devices.claim("box", "anything", by="s4")
        self.assertIsNone(blocked)
        self.assertEqual(conflicts[0]["id"], c["id"])
        other, _ = devices.claim("mac", "simulator", by="s4")
        self.assertTrue(other, "a claim on one machine must not block another")

    def test_expired_claims_disappear(self):
        lease, _ = devices.claim("box", "old job", exclusive=True, by="dead session")
        past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
        with mock.patch.object(devices, "_now", return_value=past + dt.timedelta(hours=3)):
            self.assertEqual(devices.leases(), [])
            fresh, _ = devices.claim("box", "new job", exclusive=True, by="s2")
        self.assertTrue(fresh)

    def test_unknown_machine(self):
        with self.assertRaises(KeyError):
            devices.claim("nowhere", "x")


class Parsing(unittest.TestCase):
    def test_probe_output_and_render(self):
        info = devices._parse("load=1.5 1.0 0.5\ncpus=8\nmem_used_mb=4096\nmem_total_mb=16384\n"
                              "disk_free_gb=40\nvms=winlab\ntop=qemu 90% 8000MB\ntop=x 1% 1MB\n"
                              "gpu=RTX, 50, 1000, 6144, 70\nempty=\n")
        self.assertEqual(info["top"], ["qemu 90% 8000MB", "x 1% 1MB"])
        self.assertNotIn("empty", info)
        info.update(name="box", reachable=True, role="r", ssh="box", leases=[])
        text = devices.render([info])
        self.assertIn("mem 4.0/16 GB", text)
        self.assertIn("VMs winlab", text)
        self.assertIn("50% busy", text)
        down = devices.render([{"name": "mac", "reachable": False, "error": "timed out",
                                "role": "", "ssh": "mac", "leases": []}])
        self.assertIn("UNREACHABLE: timed out", down)

    def test_dev_server_refusal_is_recognised(self):
        vite = ('Blocked request. This host ("rosserver.example.ts.net") is not allowed.\n'
                'To allow this host, add "rosserver.example.ts.net" to preview.allowedHosts')
        self.assertTrue(preview.BLOCKED.search(vite))
        self.assertTrue(preview.BLOCKED.search("Invalid Host header"))
        self.assertFalse(preview.BLOCKED.search("Welcome to the dashboard"))



class QueuedInstalls(unittest.TestCase):
    def setUp(self):
        from herald import macinstall
        self.m = macinstall
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.patches = [
            mock.patch.object(macinstall, "QUEUE", self.tmp / "q.json"),
            mock.patch.object(macinstall, "_ensure_timer", lambda: None),
            mock.patch.object(macinstall, "_ssh_target", lambda n: n),
            mock.patch.object(macinstall.subprocess, "run"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_waits_while_asleep_then_installs_once_and_tells_the_user(self):
        self.m.enqueue("/b/App.app", "mini", "macbook", False, "Try the new setup.")
        self.m.enqueue("/b/App.app", "mini", "macbook", True, "Newer note.")
        self.assertEqual(len(self.m._load()), 1, "a re-queued build replaces the older entry")
        from herald import notify
        with mock.patch.object(self.m, "reachable", return_value=False), \
                mock.patch.object(notify, "push") as push:
            self.assertEqual(self.m.drain(), [])
            push.assert_not_called()
        self.assertEqual(len(self.m._load()), 1)
        done = {"app": "App.app", "version": "1.2 (30)"}
        with mock.patch.object(self.m, "reachable", return_value=True), \
                mock.patch.object(self.m, "install", return_value=done) as inst, \
                mock.patch.object(notify, "push") as push:
            self.m.drain()
        inst.assert_called_once_with("/b/App.app", "mini", "macbook", True)
        self.assertIn("App 1.2 (30) is now on your macbook. Newer note.", push.call_args[0][1])
        self.assertEqual(self.m._load(), [])

    def test_gives_up_after_a_day(self):
        self.m.enqueue("/b/App.app", "mini", "macbook", False, "")
        rows = self.m._load()
        rows[0]["queued"] = (dt.datetime.now().astimezone() - dt.timedelta(hours=25)).isoformat()
        self.m._save(rows)
        with mock.patch.object(self.m, "reachable", return_value=False):
            said = self.m.drain()
        self.assertIn("gave up", said[0])
        self.assertEqual(self.m._load(), [])


class TailnetNames(unittest.TestCase):
    def test_only_peers_on_the_users_own_account_count(self):
        import json
        from herald import safety
        status = {"Self": {"UserID": 1, "HostName": "server", "DNSName": "server.t.ts.net."},
                  "Peer": {"a": {"UserID": 1, "HostName": "Sam's Mac mini",
                                 "DNSName": "sams-mac-mini.t.ts.net."},
                           "b": {"UserID": 2, "HostName": "friends-box",
                                 "DNSName": "friends-box.other.ts.net."}}}
        fake = mock.Mock(stdout=json.dumps(status))
        with mock.patch("subprocess.run", return_value=fake):
            names = safety.tailnet_hosts(None)
        self.assertIn("sams-mac-mini", names)
        self.assertNotIn("friends-box", names)
        self.assertTrue(safety.host_allowed("sams-mac-mini", names))
        self.assertFalse(safety.host_allowed("friends-box", names))


class ProjectClaims(unittest.TestCase):
    def test_repo_claims_need_no_machine_and_block_a_second_releaser(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        with mock.patch.object(devices, "LEASES", tmp / "l.json"), \
                mock.patch.object(devices, "LOCK", tmp / "l.lock"), \
                mock.patch.object(devices, "machines", lambda: {}):
            first, _ = devices.claim("repo:app/release", "Android 1.0.6", exclusive=True, by="a")
            second, conflicts = devices.claim("repo:app/release", "Android 1.0.6", by="b")
            text = devices.render_repo_claims(devices.leases())
        self.assertTrue(first)
        self.assertIsNone(second)
        self.assertEqual(conflicts[0]["by"], "a")
        self.assertIn("app/release (EXCLUSIVE", text)


class Sweep(unittest.TestCase):
    def test_old_previews_stop_unless_kept(self):
        from herald import sweep
        old = (dt.datetime.now().astimezone() - dt.timedelta(days=5)).isoformat()
        new = dt.datetime.now().astimezone().isoformat()
        rows = [{"name": "old", "created": old, "url": "u1"},
                {"name": "kept", "created": old, "url": "u2", "keep": True},
                {"name": "new", "created": new, "url": "u3"}]
        with mock.patch.object(sweep.preview, "_load", return_value=rows), \
                mock.patch.object(sweep.preview, "stop") as stop:
            done = sweep.stale_previews(sweep.DEFAULTS, act=True)
        stop.assert_called_once_with("old")
        self.assertEqual(len(done), 1)
        with mock.patch.object(sweep.preview, "_load", return_value=rows), \
                mock.patch.object(sweep.preview, "stop") as stop:
            sweep.stale_previews(sweep.DEFAULTS, act=False)
        stop.assert_not_called()

    def test_pressure_and_unclaimed_work(self):
        from herald import sweep
        status = [{"name": "box", "reachable": True, "leases": [], "disk_free_gb": "10",
                   "disk_total_gb": "200", "swap_used_mb": "7000", "swap_total_mb": "8000",
                   "vms": "winlab", "simulators_booted": "2"},
                  {"name": "busy", "reachable": True, "leases": [{"id": "x"}], "vms": "big"}]
        found = sweep.pressure(status, sweep.DEFAULTS) + sweep.unclaimed_heavy(status)
        text = " | ".join(found)
        self.assertIn("box: disk 10 GB free", text)
        self.assertIn("swap 6/7 GB", text)
        self.assertIn("winlab running with no claim", text)
        self.assertNotIn("big", text, "a claimed machine's VM is someone's work")

    def test_idle_workers_stop_only_server_children_with_nothing_running(self):
        from herald import sweep
        now_ms = dt.datetime.now().timestamp() * 1000
        hours_ago = lambda h: now_ms - h * 3600 * 1000  # noqa: E731
        recs = [
            {"pid": 11, "status": "idle", "statusUpdatedAt": hours_ago(10), "name": "Old chat"},
            {"pid": 12, "status": "idle", "statusUpdatedAt": hours_ago(1), "name": "Recent"},
            {"pid": 13, "status": "busy", "statusUpdatedAt": hours_ago(10), "name": "Working"},
            {"pid": 14, "status": "idle", "statusUpdatedAt": hours_ago(10), "name": "Terminal"},
            {"pid": 15, "status": "idle", "statusUpdatedAt": hours_ago(10), "name": "Has a job"},
        ]
        with mock.patch.object(sweep, "_records", return_value=recs), \
                mock.patch.object(sweep, "_served_by_rc_server", side_effect=lambda p: p != 14), \
                mock.patch.object(sweep, "_has_children", side_effect=lambda p: p == 15), \
                mock.patch.object(sweep, "_rss_mb", return_value=200), \
                mock.patch.object(sweep.os, "kill") as kill:
            done = sweep.idle_workers(sweep.DEFAULTS, act=True)
        kill.assert_called_once_with(11, sweep.signal.SIGTERM)
        self.assertEqual(len(done), 1)
        self.assertIn("Old chat", done[0])
        with mock.patch.object(sweep, "_records", return_value=recs), \
                mock.patch.object(sweep, "_served_by_rc_server", return_value=True), \
                mock.patch.object(sweep, "_has_children", return_value=False), \
                mock.patch.object(sweep, "_rss_mb", return_value=0), \
                mock.patch.object(sweep.os, "kill") as kill:
            sweep.idle_workers(sweep.DEFAULTS, act=False)
        kill.assert_not_called()

    def test_server_detection_reads_the_parent_command(self):
        from herald import sweep
        stat = ["S", "100"] + ["0"] * 18

        def check(argv):
            with mock.patch.object(sweep, "_stat", return_value=stat), \
                    mock.patch.object(sweep, "_argv", return_value=argv):
                return sweep._served_by_rc_server(5)
        self.assertTrue(check(["claude", "remote-control", "--name", "h", "--spawn", "same-dir", ""]))
        self.assertTrue(check(["claude", "remote-control", "--spawn=worktree", ""]))
        self.assertFalse(check(["claude", "remote-control", "--spawn", "session", ""]))
        self.assertFalse(check(["tmux", "new-session", "claude", "--remote-control", "x", ""]))

    def test_auto_named_session_is_labelled_by_its_first_prompt(self):
        from herald import sweep
        with tempfile.TemporaryDirectory() as tmp:
            proj = pathlib.Path(tmp) / "projects" / "-x"
            proj.mkdir(parents=True)
            (proj / "abc.jsonl").write_text(
                '{"type":"session-owner"}\n'
                '{"parentUuid":null,"type":"user","message":{"role":"user","content":"How do I play with my brother?"}}\n')
            with mock.patch.object(sweep, "CLAUDE_DIR", pathlib.Path(tmp)):
                self.assertEqual(sweep.session_label({"name": "herald-9a", "sessionId": "abc"}),
                                 "“How do I play with my brother?”")
                self.assertEqual(sweep.session_label({"name": "Development workflow"}),
                                 "Development workflow")

    def test_message_only_mentions_what_happened(self):
        from herald import sweep
        self.assertEqual(sweep.message({"cleaned": [], "report": []}), "")
        msg = sweep.message({"cleaned": ["stopped preview a"], "report": []})
        self.assertTrue(msg.startswith("The daily sweep cleaned up:"))


if __name__ == "__main__":
    unittest.main()
