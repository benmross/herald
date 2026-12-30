"""`herald surfaces` and `herald app setup`: the guided switch to the app.

Both write only the person's config, in an order that never leaves the daemon
without a surface or digests going somewhere switched off, and neither runs
anything as root or restarts a service. Tailscale is replaced by a fake; the
config is a temporary home; nothing reaches the network.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

import surface_harness as harness  # noqa: E402
from herald import config, surfaces  # noqa: E402
from herald.surfaces import manage  # noqa: E402
from herald.surfaces.app import admin, pairing  # noqa: E402

ADDRESS, NAME = "100.64.0.10", "server.example-tailnet.ts.net"


class _Home(unittest.TestCase):
    def setUp(self):
        harness.guard_network(self)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home = pathlib.Path(d.name)
        self.data = self.home / "app-data"
        (self.home / "config.json").write_text(json.dumps({"surfaces": {"app": {"data_dir": str(self.data)}}}))
        (self.home / "secrets.json").write_text(json.dumps({"telegram": {"bot_token": "1:x", "chat_id": -100}}))
        for name, value in {"HOME": self.home, "CONFIG_PATH": self.home / "config.json",
                            "SECRETS_PATH": self.home / "secrets.json", "_cache": None, "_secrets": None}.items():
            p = mock.patch.object(config, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(manage, "daemon_state", lambda: "active")
        p.start()
        self.addCleanup(p.stop)

    def user(self) -> dict:
        return json.loads((self.home / "config.json").read_text())


class Ordering(_Home):
    def test_status_of_a_telegram_install(self):
        info = manage.status()
        rows = {r["name"]: r for r in info["surfaces"]}
        self.assertTrue(rows["telegram"]["enabled"] and rows["telegram"]["primary"])
        self.assertFalse(rows["app"]["enabled"])
        self.assertEqual(info["primary"], "telegram")

    def test_the_app_cannot_be_enabled_before_it_can_start(self):
        with self.assertRaises(manage.Refused) as cm:
            manage.enable("app")
        self.assertIn("surfaces.app.host", str(cm.exception))
        self.assertNotIn("enabled", self.user().get("surfaces", {}))
        with self.assertRaises(manage.Refused):
            manage.enable("signal")

    def test_switching_over_and_back_in_a_safe_order(self):
        lines = manage.enable("app", force=True)
        self.assertEqual(self.user()["surfaces"]["enabled"], ["telegram", "app"])
        self.assertEqual(self.user()["surfaces"]["primary"], "telegram", "the primary is pinned, not moved")
        self.assertIn("unprompted messages still go to telegram", lines[-1])
        with self.assertRaises(manage.Refused):
            manage.disable("telegram")          # still the primary
        manage.primary("app")
        self.assertEqual(surfaces.primary(), "app")
        lines = manage.disable("telegram")
        self.assertEqual(self.user()["surfaces"]["enabled"], ["app"])
        self.assertTrue(any("/telegram" in line for line in lines), "says how to come back")
        with self.assertRaises(manage.Refused):
            manage.disable("app")               # the last one
        with self.assertRaises(manage.Refused):
            manage.primary("telegram")          # not enabled
        manage.enable("telegram")
        manage.primary("telegram")
        manage.disable("app")
        self.assertEqual((surfaces.enabled(), surfaces.primary()), (["telegram"], "telegram"))


class Setup(_Home):
    def fake_tailscale(self, *, cert_rc=0, cert_err=""):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            if cmd[:2] == ["tailscale", "ip"]:
                return subprocess.CompletedProcess(cmd, 0, f"{ADDRESS}\n", "")
            if cmd[:2] == ["tailscale", "status"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"Self": {"DNSName": NAME + ".",
                                                                                "HostName": "server"}}), "")
            if cmd[:2] == ["tailscale", "cert"]:
                if cert_rc == 0:
                    pathlib.Path(cmd[cmd.index("--cert-file") + 1]).write_text("cert")
                    pathlib.Path(cmd[cmd.index("--key-file") + 1]).write_text("key")
                return subprocess.CompletedProcess(cmd, cert_rc, "", cert_err)
            raise AssertionError(f"setup ran something unexpected: {cmd}")
        for p in (mock.patch.object(admin.subprocess, "run", run),
                  mock.patch.object(admin.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "tailscale" else None)):
            p.start()
            self.addCleanup(p.stop)
        return calls

    def test_setup_writes_settings_enables_the_app_beside_telegram_and_pairs(self):
        calls = self.fake_tailscale()
        real = config.secret
        token = mock.patch.object(config, "secret", lambda key, *a: "1:x" if key == "telegram.bot_token" else real(key, *a))
        token.start()
        self.addCleanup(token.stop)
        steps = admin.setup(device="phone")
        app = self.user()["surfaces"]["app"]
        self.assertEqual((app["host"], app["cert_name"]), (ADDRESS, NAME))
        self.assertEqual(self.user()["surfaces"]["enabled"], ["telegram", "app"])
        self.assertEqual(surfaces.primary(), "telegram", "Telegram stays primary until they choose")
        self.assertTrue(any(c[:2] == ["tailscale", "cert"] and c[-1] == NAME for c in calls))
        self.assertFalse(any("sudo" in c or "ufw" in c for c in calls), "no root commands are run")
        text = " ".join(line for _, line in steps)
        self.assertIn("herald root run", text, "the firewall step is explained, through herald root")
        paired = json.loads(next(line for status, line in steps if status == "pair"))
        self.assertEqual(len(paired["code"]), 8)
        self.assertEqual(paired["link"], f"herald://pair?url=https%3A%2F%2F{NAME}%3A8471&code={paired['code']}")
        self.assertEqual(pairing.pending_codes(self.data), 1)
        from herald.surfaces.app import AppSurface
        self.assertIsNone(AppSurface().ready(), "the app surface can start now")
        self.assertTrue(manage.status()["surfaces"][0]["enabled"])

    def test_setup_without_telegram_sends_everything_to_the_app(self):
        self.fake_tailscale()
        with mock.patch.object(config, "secret", lambda key, *a: None):
            admin.setup()
        self.assertEqual(self.user()["surfaces"]["enabled"], ["app"])
        self.assertEqual(surfaces.primary(), "app")

    def test_a_name_given_to_the_code_wins_over_the_apps(self):
        code = pairing.new_code(self.data, "kitchen")
        self.assertEqual(pairing.redeem(self.data, code, "a" * 64, "phone"), "kitchen")
        code = pairing.new_code(self.data)
        self.assertEqual(pairing.redeem(self.data, code, "b" * 64, "phone"), "phone")

    def test_a_refused_certificate_says_how_to_fix_it(self):
        self.fake_tailscale(cert_rc=1, cert_err="Access denied: cert access denied\n")
        steps = admin.setup()
        cert = next(line for status, line in steps if "tailscale cert" in line)
        self.assertIn("herald root run", cert)
        self.assertIn("--operator=", cert)
        self.assertTrue(any(status == "warn" for status, _ in steps))

    def test_without_tailscale(self):
        with mock.patch.object(admin.shutil, "which", lambda name: None):
            with self.assertRaises(admin.SetupError) as cm:
                admin.setup()
        self.assertIn("Tailscale", str(cm.exception))
        self.assertNotIn("surfaces", self.user().get("surfaces", {}).get("enabled", []))


if __name__ == "__main__":
    unittest.main()
