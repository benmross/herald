"""Alerts through a push relay: what is sealed, where it may be sent, and what
happens when the relay says no.

The relay's own tests are JavaScript (relay/test) and run from here when a
recent enough Node is installed, as does one round trip through the real relay
code with a fake Apple. Nothing reaches the network.
"""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import pathlib
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

from cryptography.exceptions import InvalidTag  # noqa: E402
from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402
from herald import safety  # noqa: E402
from herald.surfaces.app import apns, pairing, relay  # noqa: E402
from test_app_surface import Harness  # noqa: E402

DELIVER, POST = apns.deliver, apns.post     # the harness replaces both

KEY = relay._base64(bytes(range(32)))
HANDLE = "00112233445566778899aabbccddeeff"
ENTRY = {"url": "https://relay.example.com", "handle": HANDLE, "secret": "s" * 43, "key": KEY}
ALERT = {"title": "Work", "body": "The answer", "thread": 4, "kind": "reply", "quiet": False, "badge": 2,
         "info": {"chat_id": 0, "thread_id": 4, "message_id": 12}, "read": {"4": 9}, "resolved": [7]}


def unseal(box: str, key: str = KEY, handle: str = HANDLE) -> tuple[dict, int]:
    """What the phone does: (payload, padded size)."""
    raw = relay._unbase64(box)
    plain = AESGCM(relay._unbase64(key)).decrypt(raw[:12], raw[12:], b"herald-push-v1|" + handle.encode())
    n = struct.unpack(">I", plain[:4])[0]
    assert not plain[4 + n:].strip(b"\0")
    return json.loads(plain[4:4 + n]), len(plain)


def node() -> str | None:
    """A Node that can run the relay's tests, or None."""
    found = shutil.which("node")
    if not found:
        return None
    version = subprocess.run([found, "--version"], capture_output=True, text=True).stdout
    match = re.match(r"v(\d+)\.(\d+)", version)
    return found if match and (int(match[1]), int(match[2])) >= (22, 15) else None


class Sealing(unittest.TestCase):
    def direct(self, alert):
        with mock.patch.object(apns, "post", return_value=True) as post:
            DELIVER("a" * 64, alert)
        return post.call_args.args[1], post.call_args.kwargs["collapse"]

    def relayed(self, alert):
        with mock.patch.object(relay, "_post", return_value=(200, None)) as post, \
                mock.patch.object(apns, "post", side_effect=AssertionError("sent directly")):
            self.assertTrue(DELIVER("a" * 64, alert, relay=ENTRY))
        entry, body = post.call_args.args
        self.assertEqual(entry, ENTRY)
        return body

    def test_the_phone_opens_exactly_what_a_direct_alert_says(self):
        payload, collapse = self.direct(ALERT)
        body = self.relayed(ALERT)
        self.assertEqual(unseal(body["box"]), (payload, 512))
        self.assertEqual((body["kind"], body["quiet"], body["handle"]), ("alert", False, HANDLE))
        self.assertEqual(body["collapse"], relay.collapse_id(KEY, collapse))
        self.assertNotIn("answer", json.dumps(body))
        self.assertTrue(self.relayed(dict(ALERT, quiet=True))["quiet"])
        self.assertNotEqual(self.relayed(ALERT)["box"], body["box"])        # a new nonce each time

    def test_a_clear_is_a_background_push(self):
        clear = {"thread": 4, "clear": {"thread": 4, "through": 15, "resolved": [3]}}
        body = self.relayed(clear)
        self.assertEqual((body["kind"], body["quiet"]), ("background", False))
        self.assertEqual(unseal(body["box"])[0], self.direct(clear)[0])

    def test_another_key_or_handle_does_not_open_it(self):
        box = relay.seal(KEY, HANDLE, {"aps": {}})
        for key, handle in ((relay._base64(bytes(32)), HANDLE), (KEY, "f" * 32)):
            with self.assertRaises(InvalidTag):
                unseal(box, key, handle)

    def test_long_text_is_cut_to_fit_one_of_three_sizes(self):
        sizes = set()
        for n in (1, 60, 180):
            for char in ("a", "é", "🎈", "\x01", '"'):
                alert = dict(ALERT, title=char * 120, body=char * 180 if n == 180 else char * n,
                             read={str(10 ** 9 + i): 10 ** 9 for i in range(20)}, resolved=[10 ** 9] * 20)
                opened, size = unseal(self.relayed(alert)["box"])
                sizes.add(size)
                self.assertTrue(opened["aps"]["alert"]["body"].startswith(char))
                self.assertEqual(opened["message_id"], 12)
        self.assertLessEqual(sizes, set(relay.SIZES))
        self.assertIn(2048, sizes)
        many = {"thread": 4, "clear": {"thread": 4, "through": 1, "resolved": list(range(10 ** 6, 10 ** 6 + 900))}}
        self.assertEqual(unseal(self.relayed(many)["box"])[0]["clear"]["resolved"][-1], 10 ** 6 + 899)
        self.assertEqual(unseal(self.relayed(dict(ALERT, body="a\ud800b"))["box"])[0]["aps"]["alert"]["body"], "a?b")

    def test_the_published_vector(self):
        v = json.loads((ROOT / "relay" / "test-vector.json").read_text())
        payload = json.loads(v["plaintext"])
        self.assertEqual(relay.seal(v["key"], v["handle"], payload, nonce=relay._unbase64(v["nonce"])), v["box"])
        self.assertEqual(unseal(v["box"], v["key"], v["handle"]), (payload, v["padded"]))
        self.assertEqual(relay.collapse_id(v["key"], v["collapse_id"]), v["collapse"])


class Reaching(unittest.TestCase):
    """Where a relay entry may make this server connect."""

    def setUp(self):
        relay._quiet_until.clear()

    def test_only_a_public_https_name_is_accepted(self):
        good = relay.validate(dict(ENTRY, url="https://Relay.Example.com:443/", key=KEY + "="))
        self.assertEqual(good, ENTRY)
        for url in ("http://relay.example.com", "https://localhost", "https://127.0.0.1", "https://[::1]",
                    "https://2130706433", "https://0x7f.1", "https://relay.example.com:8443",
                    "https://relay.example.com/x", "https://relay.example.com?x=1", "https://relay.example.com#x",
                    "https://me:pw@relay.example.com", "https://@relay.example.com", "https://relay.example.com.",
                    "https://relay.example.com\n.evil.com", "https://rel ay.example.com", "https://é.example.com",
                    "relay.example.com", "", "https://a.b:x"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                relay.validate(dict(ENTRY, url=url))
        for change in ({"handle": "a b"}, {"handle": None}, {"secret": "x"}, {"secret": "s" * 40 + "\r\nX: y"},
                       {"key": "short"}, {"key": KEY[:-1]}, {"key": "!" * 43}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                relay.validate(dict(ENTRY, **change))
        for raw in ("https://relay.example.com", [], {}, {"url": "https://relay.example.com"}):
            with self.assertRaises(ValueError):
                relay.validate(raw)

    def resolving(self, *addresses):
        found = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 443)) for a in addresses]
        return mock.patch.object(relay.socket, "getaddrinfo", return_value=found)

    def test_a_name_that_leads_inside_is_never_connected_to(self):
        for address in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "100.64.0.10", "0.0.0.0", "::1",
                        "fd7a:115c:a1e0::1", "fe80::1%eth0", "::ffff:127.0.0.1", "64:ff9b::7f00:1", "2002:7f00:1::",
                        "224.0.0.1"):
            with self.subTest(address=address), self.resolving("93.184.216.34", address), \
                    mock.patch.object(relay.socket, "create_connection") as connect:
                with self.assertRaises(relay.Refused):
                    relay._connect("relay.example.com")
                connect.assert_not_called()

    def test_it_connects_to_the_address_it_checked(self):
        with self.resolving("93.184.216.34") as lookup, \
                mock.patch.object(relay.socket, "create_connection") as connect, \
                mock.patch.object(relay.ssl, "create_default_context") as tls:
            relay._connect("relay.example.com")
        self.assertEqual(connect.call_args.args[0], ("93.184.216.34", 443))
        self.assertEqual(tls.return_value.wrap_socket.call_args.kwargs["server_hostname"], "relay.example.com")
        lookup.assert_called_once()

    def answering(self, *answers):
        return mock.patch.object(relay, "_post", side_effect=list(answers))

    def test_a_redirect_or_failure_is_only_a_missed_alert(self):
        for status in (301, 307, 400, 401, 413, 502):
            with self.answering((status, None)) as post:
                self.assertFalse(DELIVER("a" * 64, ALERT, relay=ENTRY))
                post.assert_called_once()
        said = io.StringIO()
        with self.answering(OSError(ENTRY["secret"])), contextlib.redirect_stderr(said):
            self.assertFalse(DELIVER("a" * 64, ALERT, relay=ENTRY))
        self.assertIn("OSError", said.getvalue())
        self.assertNotIn(ENTRY["secret"], said.getvalue())

    def test_too_many_requests_waits_as_long_as_the_relay_asks(self):
        with mock.patch.object(relay.time, "monotonic", return_value=1000.0) as now, \
                self.answering((429, "120"), (200, None), (429, "soon"), (200, None)) as post:
            deliver = lambda: DELIVER("a" * 64, ALERT, relay=ENTRY)  # noqa: E731
            self.assertFalse(deliver())
            now.return_value = 1119.0
            self.assertFalse(deliver())
            self.assertEqual(post.call_count, 1)
            now.return_value = 1121.0
            self.assertTrue(deliver())
            self.assertFalse(deliver())
            now.return_value = 1182.0
            self.assertTrue(deliver())


class Entries(Harness):
    def setUp(self):
        super().setUp()
        relay._quiet_until.clear()
        p = mock.patch.object(apns, "deliver", DELIVER)
        p.start()
        self.addCleanup(p.stop)

    def register(self, **more):
        return self.app("POST", "/v1/push-token", {"token": "ab" * 32, "device": "phone", **more})

    def test_an_entry_is_kept_with_the_pins_and_nowhere_else(self):
        self.assertEqual(self.register(relay=ENTRY), (200, {"ok": True}))
        self.assertEqual(pairing.relay(self.dir, "phone"), ENTRY)
        self.assertEqual(stat.S_IMODE((self.dir / "chat.db").stat().st_mode), 0o600)
        for path in self.dir.rglob("*"):
            if path.is_file() and not path.name.startswith("chat.db"):
                self.assertNotIn(ENTRY["secret"].encode(), path.read_bytes(), path.name)
        self.assertNotIn(ENTRY["handle"], json.dumps(self.app("GET", "/v1/bootstrap")[1]))
        secret = safety.surface_secret_paths("/x", "/x", {"surfaces": {"app": {"data_dir": str(self.dir)}}})
        for name in ("chat.db", "chat.db-journal"):
            self.assertTrue(safety.under(str(self.dir / name), secret), name)

    def test_a_bad_entry_changes_nothing_and_an_older_body_means_direct(self):
        self.register(relay=ENTRY)
        status, said = self.register(relay=dict(ENTRY, url="http://10.0.0.1", secret="t" * 43))
        self.assertEqual((status, said), (400, {"error": "relay url"}))
        self.assertEqual(self.app("POST", "/v1/push-token", {"token": "no", "relay": ENTRY})[0], 400)
        self.assertEqual(pairing.relay(self.dir, "phone"), ENTRY)
        self.register()
        self.assertIsNone(pairing.relay(self.dir, "phone"))
        self.assertEqual(self.store.push_token("phone"), "ab" * 32)

    def test_forgetting_a_device_forgets_its_entry(self):
        self.register(relay=ENTRY)
        pairing.forget(self.dir, "phone")
        self.assertIsNone(pairing.relay(self.dir, "phone"))
        self.assertIsNone(self.store.push_token("phone"))

    def test_each_device_is_alerted_its_own_way(self):
        self.register(relay=ENTRY)
        self.store.save_push_token("tablet", "cd" * 32)
        with mock.patch.object(apns, "post", return_value=True) as direct, \
                mock.patch.object(relay, "_post", side_effect=OSError("down")) as relayed, \
                contextlib.redirect_stderr(io.StringIO()):
            self.surface._push(ALERT)
        self.assertEqual([c.args[0] for c in direct.call_args_list], ["cd" * 32])
        relayed.assert_called_once()

    def test_a_dead_registration_is_forgotten_unless_it_was_replaced(self):
        self.register(relay=ENTRY)
        with mock.patch.object(relay, "_post", return_value=(410, None)) as post, \
                contextlib.redirect_stderr(io.StringIO()) as said:
            self.surface._push(ALERT)
            self.assertIsNone(pairing.relay(self.dir, "phone"))
            self.assertIsNone(self.store.push_token("phone"))
            self.surface._push(ALERT)
            post.assert_called_once()

            self.register(relay=ENTRY)
            newer = dict(ENTRY, handle="e" * 32)

            def replaced(*_):
                self.register(relay=newer)
                return 410, None
            post.side_effect = replaced
            self.surface._push(ALERT)
        self.assertEqual(pairing.relay(self.dir, "phone"), newer)
        self.assertEqual(self.store.push_token("phone"), "ab" * 32)
        self.assertNotIn(HANDLE, said.getvalue())


@unittest.skipUnless(node(), "needs Node 22.15 or later")
class WithTheRealRelay(Harness):
    def test_the_relays_own_tests(self):
        r = subprocess.run([node(), "--test", "test/relay.test.js"], cwd=ROOT / "relay",
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout[-3000:] + r.stderr[-1000:])

    def test_an_alert_from_this_server_to_apple_and_back_open(self):
        relay._quiet_until.clear()
        served = subprocess.Popen([node(), "test/serve.js"], cwd=ROOT / "relay", stdout=subprocess.PIPE, text=True)
        self.addCleanup(served.stdout.close)
        self.addCleanup(served.wait)
        self.addCleanup(served.kill)
        port = int(served.stdout.readline())

        def register(token):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("POST", "/v1/register", json.dumps({"token": token, "env": "production"}))
            made = json.loads(conn.getresponse().read())
            conn.close()
            entry = {"url": "https://relay.example.com", "key": KEY, **made}
            self.assertEqual(self.app("POST", "/v1/push-token", {"token": token, "relay": entry})[0], 200)
            return made["handle"]

        local = lambda host: http.client.HTTPConnection("127.0.0.1", port, timeout=10)  # noqa: E731
        with mock.patch.object(relay, "_connect", local), mock.patch.object(apns, "deliver", DELIVER), \
                contextlib.redirect_stderr(io.StringIO()):
            handle = register("ab" * 32)
            self.surface._push(ALERT)
            push = json.loads(served.stdout.readline())
            self.assertEqual(push["payload"]["aps"]["alert"], {"title": "Herald", "body": "New message"})
            self.assertEqual(push["headers"]["apns-collapse-id"], relay.collapse_id(KEY, "topic-4"))
            opened = unseal(push["payload"]["box"], KEY, handle)[0]
            self.assertEqual(opened["aps"]["alert"], {"title": "Work", "body": "The answer"})

            handle = register("e" * 64)
            self.surface._push(ALERT)
            self.assertIn(handle, relay._quiet_until)

            register("d" * 64)
            self.surface._push(ALERT)
            self.assertIsNone(pairing.relay(self.dir, "phone"))


if __name__ == "__main__":
    unittest.main()
