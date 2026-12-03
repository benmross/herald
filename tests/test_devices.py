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


if __name__ == "__main__":
    unittest.main()
