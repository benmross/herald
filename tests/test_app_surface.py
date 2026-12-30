"""The app surface: the App API, the store, notifications, privacy and keys.

Ported from the Native gateway's tests (projects/herald-companion-ios/Server),
minus the Telegram Bot API emulation the gateway needed and the surface does
not. Everything runs in temporary directories on 127.0.0.1 without TLS, with
APNs replaced and the Telegram transport made to fail loudly, so nothing here
can reach the network or the live install.
"""
from __future__ import annotations

import base64
import http.client
import json
import pathlib
import queue
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from herald import tgapi  # noqa: E402
from herald.surfaces import Address, Button, MessageRef, Outbound, Progress, TurnEvent  # noqa: E402
from herald.surfaces import app as appmod  # noqa: E402
from herald.surfaces.app import apns, importer, viewed, store as storemod  # noqa: E402
from herald.surfaces.app.store import Store, should_notify  # noqa: E402

CHAT, USER, UPDATES = -1001234567890, 4242, 5
DEVICE_TOKEN = "a" * 64


def _no_network(*args, **kwargs):
    raise AssertionError("a test reached for the network")


class ReplyFormatting(unittest.TestCase):
    def test_math_guidance_follows_the_surface(self):
        from herald.conversation import prompts
        from herald.surfaces.telegram import TelegramSurface

        for options in ({}, {"private": True}, {"document": True}):
            app = prompts.preamble(appmod.AppSurface(), **options)
            self.assertIn(r"\(x^2\)", app)
            self.assertIn(r"\[\frac{a}{b}\]", app)
            self.assertNotIn("LaTeX", prompts.preamble(TelegramSurface(), **options))

    def test_equations_survive_delivery(self):
        source = r"Given \(x^2\), compute \[\int_0^1 x^2\,dx\]"
        self.assertEqual(appmod.render(Outbound(markdown=source))[2], source)


class Harness(unittest.TestCase):
    chat = CHAT

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = pathlib.Path(d.name)
        self.settings = {"data_dir": str(self.dir), "devices": {"127.0.0.1": "phone"},
                         "import_history": False, "host": "127.0.0.1", "tls": False}
        secrets = {"telegram.chat_id": self.chat, "telegram.user_id": USER,
                   "telegram.updates_thread_id": UPDATES}
        for patcher in (mock.patch.object(appmod, "setting", lambda name, default=None: self.settings.get(name, default)),
                        mock.patch.object(appmod.config, "secret", lambda path, default=None: secrets.get(path, default)),
                        mock.patch.object(apns, "post", _no_network),
                        mock.patch.object(tgapi.Client, "call", _no_network),
                        mock.patch("urllib.request.urlopen", _no_network)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.alerts = []
        p = mock.patch.object(apns, "deliver", lambda token, alert: self.alerts.append(alert) or True)
        p.start()
        self.addCleanup(p.stop)
        self.inbound = []
        self.surface = appmod.AppSurface(root=self.dir)
        self.surface.ingest = lambda i: self.inbound.append(i) or True
        self.store = self.surface.open()
        self.surface.start_background(history=False)
        self.addCleanup(self.surface.stop)
        self.http = self.surface.make_server("127.0.0.1", 0, tls=False)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.port = self.http.server_address[1]

    def app(self, verb, path, body=None, *, raw=None, headers=None, token=DEVICE_TOKEN):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = {"Authorization": "Bearer " + token, **(headers or {})}
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        if data is not None and "Content-Type" not in h:
            h["Content-Type"] = "application/json"
        conn.request(verb, path, body=data, headers=h)
        r = conn.getresponse()
        payload = r.read()
        conn.close()
        try:
            return r.status, json.loads(payload)
        except ValueError:
            return r.status, payload

    def stream(self, since):
        q = queue.Queue()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("GET", f"/v1/stream?since={since}", headers={"Authorization": "Bearer " + DEVICE_TOKEN})
        r = conn.getresponse()
        self.assertEqual(r.status, 200)

        def read():
            try:
                for line in r:
                    line = line.decode().strip()
                    if line.startswith("data: "):
                        q.put(json.loads(line[6:]))
            except Exception:  # noqa: BLE001
                pass
        threading.Thread(target=read, daemon=True).start()
        self.addCleanup(conn.close)
        return q

    def wait_for(self, q, kind, timeout=5, pred=lambda e: True):
        end = time.time() + timeout
        while time.time() < end:
            try:
                e = q.get(timeout=max(0.01, end - time.time()))
            except queue.Empty:
                break
            if e["type"] == kind and pred(e):
                return e
        self.fail(f"no {kind} event")

    def topic(self, name="Work"):
        status, body = self.app("POST", "/v1/topics", {"name": name})
        self.assertEqual(status, 200, body)
        return body["topic"]["thread"]

    def wait_alerts(self, n, timeout=3):
        end = time.time() + timeout
        while time.time() < end and len(self.alerts) < n:
            time.sleep(0.01)
        time.sleep(0.1)

    def address(self, thread):
        return Address("app", self.store.chat_id, thread or None)


class Api(Harness):
    def test_agent_messages_scope_and_privacy(self):
        from herald import db
        thread, other = self.topic(), self.topic("Other")
        topic, outside = self.address(thread).key, self.address(other).key
        con = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(con.close)
        con.row_factory = sqlite3.Row
        con.executescript(db.SCHEMA)
        con.execute("""INSERT INTO agent_jobs(id,topic,parent_turn,generation,assignment,name,brief,cwd,
            engine,effort,created,task_id,writable,state) VALUES('job',?,'t','g','a','Worker','b','.','e','high',1,'task',1,'running')""", (topic,))
        con.execute("INSERT INTO agent_instructions(job,body,created) VALUES('job','new scope',2)")
        con.executemany("INSERT INTO agent_peers(id,topic,generation,name) VALUES(?,?,'g',?)",
                        [('work-task',topic,'Worker'),('main',outside,'Other')])
        con.execute("INSERT INTO agent_messages VALUES(1,'work-task','main','reply',3,4,5)")
        path = f"/v1/agent-messages?thread={thread}&agent=managed-job"
        with mock.patch("herald.db.query", side_effect=lambda sql, args: con.execute(sql, args).fetchall()):
            rows = self.app("GET", path)[1]
            self.assertEqual([(r["body"], r["status"]) for r in rows], [('new scope','pending'),('reply','offered')])
            self.assertEqual([r["outgoing"] for r in rows], [False, True])
            self.assertEqual(self.app("GET", path.replace("managed-job","managed-other"))[1], [])
            self.assertEqual(len(self.app("GET", f"/v1/agent-messages?thread={other}")[1]), 1)
            self.store.set_private(other, True)
            self.assertEqual(len(self.app("GET", path)[1]), 1)
            self.store.set_private(thread, True)
            self.assertEqual(self.app("GET", path)[1], [])

    def test_managed_prompt_is_scoped_to_its_conversation_and_turn(self):
        thread = self.topic()
        other = self.topic("Other")
        con = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(con.close)
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE agent_jobs(id, topic, parent_turn, brief, generation, engine, session, created, started, state)")
        con.execute("INSERT INTO agent_jobs VALUES('job', ?, 'start', 'Original brief', 'g', 'e', 's', 5, NULL, 'running')", (f"{self.store.chat_id}:{thread}",))
        con.execute("ALTER TABLE agent_jobs ADD COLUMN task_id")
        def fetch(t, turn="start"):
            return self.app("GET", f"/v1/agent-prompt?thread={t}&turn={turn}&agent=managed-job")
        with mock.patch("herald.db.query", side_effect=lambda sql, args: con.execute(sql, args).fetchall()):
            self.assertEqual(fetch(thread), (200, {"prompt": "Original brief"}))
            con.executemany("""INSERT INTO agent_jobs VALUES(?, ?, 'first', 'Prior brief', ?, ?, ?, ?, NULL, 'failed', NULL)""",
                            [(str(i), f"{self.store.chat_id}:{t}", g, e, sid, i) for i, (t, g, e, sid) in enumerate([
                                (other, "g", "e", "s"), (thread, "old", "e", "s"), (thread, "g", "x", "s"),
                                (thread, "g", "e", "different"), (thread, "g", "e", "s"),
                                (thread, "g", "e", "s"), (thread, "g", "e", "s")])])
            self.assertEqual(fetch(thread)[1]["earlier"], [
                {"agent": "managed-4", "turn": "first", "started": 4, "state": "failed", "prompt": "Prior brief"}])
            con.execute("UPDATE agent_jobs SET session=''")
            self.assertEqual(fetch(thread), (200, {"prompt": "Original brief"}))
            con.execute("UPDATE agent_jobs SET task_id='same' WHERE id IN ('job','3')")
            self.assertEqual(fetch(thread)[1]["earlier"][0]["agent"], "managed-3")
            self.assertEqual(fetch(other), (200, {"prompt": None}))
            self.assertEqual(fetch(thread, "later"), (200, {"prompt": None}))
            self.store.set_private(thread, True)
            self.assertEqual(fetch(thread), (200, {"prompt": None}))

    def test_topic_files_are_linked_from_the_app(self):
        thread = self.topic()
        self.surface.core = mock.Mock()
        self.surface.core.topic_files.return_value = {"files": [], "too_large": "too long"}
        status, answer = self.app("POST", "/v1/topic-files", {"thread": thread, "action": "link", "path": "state/areas/A.md"})
        self.assertEqual((status, answer["too_large"]), (200, "too long"))
        self.surface.core.topic_files.assert_called_once_with(self.address(thread), "link", "state/areas/A.md", False)
        self.surface.core.topic_files.side_effect = ValueError("no such note")
        self.assertEqual(self.app("POST", "/v1/topic-files", {"thread": thread, "action": "link", "path": "x"})[0], 400)
        with mock.patch("herald.topicfiles.available", return_value=[{"path": "state/areas/A.md"}]):
            self.assertEqual(self.app("GET", "/v1/topic-files")[1]["available"][0]["path"], "state/areas/A.md")

    def test_context_groups_only_started_runs_of_the_same_worker_session(self):
        thread = self.topic()
        topic = self.address(thread).key
        self.surface.core = mock.Mock()
        self.surface.core.context.return_value = {}
        self.surface.core.topic_files.return_value = {"files": []}
        con = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(con.close)
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE agent_jobs(id, topic, generation, engine, session, created, started)")
        con.executemany("INSERT INTO agent_jobs VALUES(?,?,?,?,?,?,?)", [
            ("new", topic, "g", "e", "s", 3, 3), ("old", topic, "g", "e", "s", 1, 1),
            ("other", "elsewhere", "g", "e", "s", 2, 2), ("reset", topic, "h", "e", "s", 2, 2),
            ("engine", topic, "g", "x", "s", 2, 2), ("queued", topic, "g", "e", "s", 4, None),
            ("a", topic, "g", "e", "", 1, 1), ("b", topic, "g", "e", "", 2, 2)])
        con.execute("ALTER TABLE agent_jobs ADD COLUMN task_id")
        with mock.patch("herald.db.query", side_effect=lambda sql, args: con.execute(sql, args).fetchall()):
            path = f"/v1/context?thread={thread}"
            self.assertEqual(self.app("GET", path)[1]["worker_sessions"], [["managed-old", "managed-new"]])
            con.execute("UPDATE agent_jobs SET task_id='work' WHERE id IN ('new','old','b')")
            self.assertEqual(self.app("GET", path)[1]["worker_sessions"], [["managed-old", "managed-b", "managed-new"]])
            self.store.set_private(thread, True)
            self.assertEqual(self.app("GET", path)[1]["worker_sessions"], [])

    def test_identity_and_auth(self):
        self.assertEqual(self.app("GET", "/v1/settings")[0], 200)  # pins this device's token
        self.assertEqual(self.app("GET", "/v1/bootstrap", token="b" * 64)[0], 403)
        self.assertEqual(self.app("GET", "/v1/bootstrap", headers={"Origin": "https://x"})[0], 403)
        status, boot = self.app("GET", "/v1/bootstrap")
        self.assertEqual(status, 200)
        self.assertEqual(boot["chat_id"], CHAT)
        self.assertEqual(boot["updates_thread"], UPDATES)
        self.assertEqual(boot["me"]["device"], "phone")
        self.assertTrue(boot["bot"]["is_bot"])
        self.assertEqual({t["thread"] for t in boot["topics"]}, {0, UPDATES})
        # An address that is not a paired device is never served.
        self.settings["devices"] = {"127.0.0.2": "phone"}
        with self.assertRaises(Exception):
            self.app("GET", "/v1/bootstrap")

    def test_an_install_without_an_updates_topic_does_not_name_general_as_one(self):
        # 0 is General. The app lists the Updates thread as its inbox and leaves
        # it out of the conversations, so 0 hid General on an app-only install.
        self.store.updates_thread = None
        self.app("GET", "/v1/settings")
        self.assertIsNone(self.app("GET", "/v1/bootstrap")[1]["updates_thread"])

    def test_send_becomes_inbound(self):
        thread = self.topic()
        status, sent = self.app("POST", "/v1/send", {"thread": thread, "text": "hello there"})
        self.assertEqual(status, 200, sent)
        got = self.inbound[-1]
        self.assertEqual((got.kind, got.text, got.owner), ("message", "hello there", True))
        self.assertEqual(got.key, f"{CHAT}:{thread}")
        self.assertEqual(got.ref.id, sent["message"]["id"])
        self.assertEqual(got.topic_name, "Work")
        self.assertFalse(got.general)
        self.assertEqual(got.uid, f"app:{CHAT}:{sent['message']['id']}")
        # A reply carries what it answers; a command keeps its text.
        self.app("POST", "/v1/send", {"thread": thread, "text": "/new", "reply_to": sent["message"]["id"]})
        cmd = self.inbound[-1]
        self.assertEqual(cmd.text, "/new")
        self.assertEqual((cmd.reply_to.id, cmd.reply_to.text, cmd.reply_to.by),
                         (sent["message"]["id"], "hello there", "user"))
        self.app("POST", "/v1/send", {"thread": 0, "text": "general"})
        gen = self.inbound[-1]
        self.assertTrue(gen.general)
        self.assertIsNone(gen.address.thread)
        self.assertEqual(gen.key, f"{CHAT}:main")

    def test_refused_message_is_reported(self):
        self.surface.ingest = mock.Mock(side_effect=RuntimeError("db locked"))
        status, body = self.app("POST", "/v1/send", {"thread": 0, "text": "x"})
        self.assertEqual(status, 503)

    def test_buttons_tap_and_toast(self):
        thread = self.topic()
        boot = self.app("GET", "/v1/bootstrap")[1]
        events = self.stream(boot["seq"])
        refs = self.surface.send(self.address(thread), Outbound(
            markdown="**Approve?**", kind="request",
            buttons=[[Button("Yes", "approve:7"), Button("Docs", url="https://example.com")]]))
        mid = refs[0].id
        e = self.wait_for(events, "message")
        self.assertEqual(e["message"]["buttons"], [[{"text": "Yes", "data": "approve:7"},
                                                     {"text": "Docs", "url": "https://example.com"}]])
        self.assertEqual(e["message"]["markdown"], "**Approve?**")
        self.assertEqual(e["message"]["text_html"], "<b>Approve?</b>")
        self.assertEqual(e["message"]["kind"], "request")
        self.assertEqual(self.app("POST", "/v1/tap", {"message_id": mid, "data": "forged"})[0], 400)
        self.assertEqual(self.app("POST", "/v1/tap", {"message_id": mid, "data": "approve:7"}), (200, {"ok": True}))
        cb = self.inbound[-1]
        self.assertEqual((cb.kind, cb.callback.data, cb.callback.ref.id, cb.callback.text),
                         ("callback", "approve:7", mid, "Approve?"))
        self.surface.answer(cb.callback, "Approved")
        toast = self.wait_for(events, "toast")
        self.assertEqual((toast["text"], toast["alert"], toast["thread"]), ("Approved", False, thread))
        # The core writes the outcome under the text it read back; the Markdown survives.
        self.surface.edit(cb.callback.ref, Outbound(markdown="Approve?\n\n-- approved", plain=True, kind="request"))
        e = self.wait_for(events, "edit")
        self.assertEqual(e["message"]["markdown"], "**Approve?**\n\n-- approved")
        self.assertNotIn("buttons", e["message"])

    def test_ten_photos_arrive_in_one_ordered_request(self):
        thread = self.topic()
        ids = [self.app("POST", "/v1/upload", raw=b"image" + bytes([i]),
                        headers={"X-Filename": f"{i}.jpg", "Content-Type": "image/jpeg"})[1]["file_id"]
               for i in range(10)]
        before = len(self.inbound)
        status, sent = self.app("POST", "/v1/send", {"thread": thread, "text": "all", "files": ids})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.inbound), before + 1)
        self.assertEqual([a.file_id for a in self.inbound[-1].attachments], ids)
        self.assertEqual(len(sent["messages"]), 10)

    def test_upload_file_and_fetch(self):
        thread = self.topic()
        status, up = self.app("POST", "/v1/upload", raw=b"syllabus bytes",
                              headers={"X-Filename": "Syllabus%20v2.pdf", "Content-Type": "application/pdf"})
        self.assertEqual((status, up["kind"]), (200, "document"))
        self.app("POST", "/v1/send", {"thread": thread, "text": "read this", "files": [up["file_id"]]})
        got = self.inbound[-1]
        self.assertEqual(got.text, "read this")
        self.assertEqual([(a.name, a.kind) for a in got.attachments], [("Syllabus v2.pdf", "document")])
        path = self.surface.fetch(got.attachments[0], self.dir / "inbox")
        self.assertEqual(path.read_bytes(), b"syllabus bytes")
        # Several files are one Inbound with every attachment.
        ids = [self.app("POST", "/v1/upload", raw=b"\xff\xd8\xff" + bytes([i]) * 20,
                        headers={"X-Filename": "same.jpg", "Content-Type": "image/jpeg"})[1]["file_id"]
               for i in range(2)]
        status, sent = self.app("POST", "/v1/send", {"thread": thread, "text": "two", "files": ids})
        self.assertEqual(len(sent["messages"]), 2)
        both = self.inbound[-1]
        self.assertEqual([a.kind for a in both.attachments], ["photo", "photo"])
        self.assertEqual(both.message_ids, [m["id"] for m in sent["messages"]])
        paths = [self.surface.fetch(a, self.dir / "inbox") for a in both.attachments]
        self.assertNotEqual(*paths)
        self.assertEqual([p.read_bytes() for p in paths], [b"\xff\xd8\xff" + bytes([i]) * 20 for i in range(2)])
        # Herald sends a file; the app downloads it, in ranges too.
        report = self.dir / "r.txt"
        report.write_bytes(b"report body")
        ref = self.surface.send_file(self.address(thread), report, caption="report")[0]
        fid = self.store.message(ref.id)["files"][0]
        self.assertEqual(self.app("GET", f"/v1/file/{fid}"), (200, b"report body"))
        self.assertEqual(self.app("GET", f"/v1/file/{fid}", headers={"Range": "bytes=0-5"}), (206, b"report"))
        page = self.app("GET", f"/v1/messages?thread={thread}&limit=1")[1]["messages"]
        self.assertEqual(page[0]["files"][0]["name"], "r.txt")

    def test_location(self):
        self.app("POST", "/v1/location", {"thread": 0, "latitude": 38.98, "longitude": -76.94, "accuracy": 12})
        loc = self.inbound[-1].location
        self.assertEqual((loc.latitude, loc.longitude, loc.accuracy, loc.live), (38.98, -76.94, 12.0, False))

    def test_topics_commands_rename_and_turn_done(self):
        boot = self.app("GET", "/v1/bootstrap")[1]
        events = self.stream(boot["seq"])
        thread = self.topic("Plans")
        self.assertTrue(self.surface.rename(self.address(thread), "Plans 🟠"))
        self.assertTrue(self.surface.rename(self.address(thread), "Plans 🟠"))  # unchanged is fine
        self.wait_for(events, "topic", pred=lambda e: e["topic"]["name"] == "Plans 🟠")
        self.surface.set_commands([{"command": "new", "description": "Fresh"}])
        self.assertEqual(self.wait_for(events, "commands")["commands"], [{"command": "new", "description": "Fresh"}])
        status, body = self.app("PATCH", f"/v1/topics/{thread}", {"name": "Mine", "pinned": True, "notify": "all"})
        self.assertEqual((body["topic"]["name"], body["topic"]["pinned"], body["topic"]["notify"]),
                         ("Mine", True, "all"))
        self.assertEqual(self.app("PATCH", f"/v1/topics/{thread}", {"notify": "loud"})[0], 400)
        self.surface.turn_done(self.address(thread), "t1", "ok")
        self.assertEqual(self.wait_for(events, "turn")["state"], "ok")

    def test_progress_and_agent_cards(self):
        thread = self.topic()
        address = self.address(thread)
        ref = self.surface.progress(address, "t1", Progress(header="working · 7s", lines=["‣ ls"]))
        m = self.store.message(ref.id)
        self.assertEqual((m["kind"], m["turn"]), ("progress", "t1"))
        self.assertIn("<pre>‣ ls</pre>", m["text_html"])
        again = self.surface.progress(address, "t1", Progress(header="done · 9s", lines=["✓ ls"], done=True), ref)
        self.assertEqual(again, ref)
        self.assertIn("done · 9s", self.store.message(ref.id)["plain"])
        from herald.surfaces import AgentProgress
        card = self.surface.agent(address, "t1", AgentProgress("Check", "working", 3, 1, ["‣ grep"]), None, ref)
        self.assertEqual(self.store.message(card.id)["reply_to"], ref.id)

    def test_search_and_speed(self):
        thread = self.topic()
        with self.store.lock:
            self.store.bulk = True
            self.store.db.execute("BEGIN")
            for i in range(6000):
                self.store._insert(dict(id=self.store._new_id(), thread=thread, date=time.time(), from_bot=i % 2,
                                        plain=f"message number {i} about lanterns" if i == 4321 else f"message {i}",
                                        text_html=f"message {i}", kind="reply"), private=False)
            self.store.db.execute("COMMIT")
            self.store.bulk = False
            self.store._refresh_last(thread)
        self.app("GET", "/v1/bootstrap")
        for path in (f"/v1/messages?thread={thread}&limit=50", "/v1/bootstrap",
                     f"/v1/messages?thread={thread}&before={self.store.next_id - 3000}&limit=100"):
            t = time.perf_counter()
            status, body = self.app("GET", path)
            self.assertEqual(status, 200)
            self.assertLess(time.perf_counter() - t, 0.1, path)
        page = self.app("GET", f"/v1/messages?thread={thread}&limit=50")[1]["messages"]
        self.assertEqual(len(page), 50)
        older = self.app("GET", f"/v1/messages?thread={thread}&before={page[-1]['id']}&limit=10")[1]["messages"]
        self.assertEqual(older[0]["id"], page[-1]["id"] - 1)
        self.assertEqual(len(self.app("GET", "/v1/search?q=lantern")[1]["messages"]), 1)

    def test_tools(self):
        with mock.patch("herald.db.query", side_effect=sqlite3.OperationalError("no such table")):
            self.assertEqual(self.app("GET", "/v1/tools?thread=0&turn=abc"), (200, {"tools": []}))
        rows = [{"tool_id": "1", "name": "Bash", "input": "ls", "output": "x", "state": "ok", "started": 1.0, "ms": 20}]
        with mock.patch("herald.db.query", return_value=rows):
            self.assertEqual(self.app("GET", "/v1/tools?thread=0&turn=abc")[1]["tools"][0]["name"], "Bash")

    def test_push_token(self):
        self.assertEqual(self.app("POST", "/v1/push-token", {"token": "ab" * 32, "device": "phone"})[0], 200)
        self.assertEqual(self.app("POST", "/v1/push-token", {"token": "nope"})[0], 400)
        self.assertEqual(self.store.push_token("phone"), "ab" * 32)


class TurnEvents(Harness):
    def test_events_stream_and_list(self):
        thread = self.topic()
        boot = self.app("GET", "/v1/bootstrap")[1]
        events = self.stream(boot["seq"])
        address = self.address(thread)
        self.surface.event(address, TurnEvent("turn.started", address.key, "t1", {"model": "opus"}, 1.0))
        self.surface.event(address, TurnEvent("tool.started", address.key, "t1",
                                              {"id": "c1", "agent": None, "name": "Bash", "summary": "ls"}, 2.0))
        e = self.wait_for(events, "turn_event", pred=lambda e: e["event"] == "tool.started")
        self.assertEqual((e["thread"], e["turn"], e["data"]["name"]), (thread, "t1", "Bash"))
        listed = self.app("GET", f"/v1/events?thread={thread}&turn=t1")[1]["events"]
        self.assertEqual([x["event"] for x in listed], ["turn.started", "tool.started"])
        self.assertEqual(self.app("GET", f"/v1/events?thread={thread}&since={listed[0]['seq']}")[1]["events"][0]["event"],
                         "tool.started")


class Privacy(Harness):
    def test_private_conversation_never_reaches_disk(self):
        thread = self.topic("Secret")
        key = f"{CHAT}:{thread}"
        private = set()
        self.surface.private = lambda k: k in private
        boot = self.app("GET", "/v1/bootstrap")[1]
        events = self.stream(boot["seq"])
        self.app("POST", "/v1/send", {"thread": thread, "text": "/private"})
        private.add(key)  # the core's ingress marks it as it journals the command
        self.assertTrue(self.wait_for(events, "topic", pred=lambda e: e["topic"]["thread"] == thread)["topic"]["private"])
        status, up = self.app("POST", "/v1/upload", raw=b"ZZPRIVATEFILEZZ",
                              headers={"X-Filename": "p.txt", "Content-Type": "text/plain", "X-Thread": str(thread)})
        self.app("POST", "/v1/send", {"thread": thread, "text": "zebra quartz whisper", "files": [up["file_id"]]})
        got = self.inbound[-1]
        self.assertEqual(got.text, "zebra quartz whisper")
        with tempfile.TemporaryDirectory() as scratch:   # a private session's scratch, elsewhere
            fetched = self.surface.fetch(got.attachments[0], pathlib.Path(scratch))
            self.assertEqual(fetched.read_bytes(), b"ZZPRIVATEFILEZZ")
        ref = self.surface.send(self.address(thread), Outbound(markdown="falcon marmalade answer", kind="reply",
                                                               buttons=[[Button("Go", "x:1")]]))[0]
        self.surface.event(self.address(thread), TurnEvent("text", key, "t1", {"markdown": "heron lattice"}, 1.0,
                                                           private=True))
        self.app("POST", "/v1/tap", {"message_id": ref.id, "data": "x:1"})
        self.assertEqual(self.inbound[-1].callback.text, "falcon marmalade answer")
        page = self.app("GET", f"/v1/messages?thread={thread}")[1]["messages"]
        self.assertEqual(page[0]["text_html"], "falcon marmalade answer")
        self.assertEqual(self.app("GET", "/v1/search?q=falcon")[1]["messages"], [])
        self.wait_alerts(1)
        self.assertEqual([a["body"] for a in self.alerts], ["New message"])
        self.store.db.execute("PRAGMA wal_checkpoint(FULL)")
        for f in self.dir.rglob("*"):
            if f.is_file() and f.suffix != ".sock":
                blob = f.read_bytes()
                for word in (b"zebra quartz", b"falcon marmalade", b"ZZPRIVATEFILEZZ", b"heron lattice"):
                    self.assertNotIn(word, blob, f.name)
        # Ending privacy drops what was held in memory.
        self.app("POST", "/v1/send", {"thread": thread, "text": "/private off"})
        private.discard(key)
        self.wait_for(events, "delete")
        page = self.app("GET", f"/v1/messages?thread={thread}")[1]["messages"]
        self.assertNotIn("falcon marmalade answer", [m["text_html"] for m in page])
        self.assertFalse(self.store.topic(thread)["private"])
        self.assertEqual(self.store.turn_events(thread), [])

    def test_core_restart_ends_private_and_forces_resync(self):
        thread = self.topic("Secret")
        self.app("POST", "/v1/send", {"thread": thread, "text": "/private"})
        seq = self.store.seq
        again = Store(self.dir / "native.db")
        self.assertTrue(again.topic(thread)["private"])
        self.assertIsNone(again.events_since(seq, 0))
        self.assertEqual(again.events_since(again.seq, 0), [])
        again.end_all_private()
        self.assertFalse(again.topic(thread)["private"])


class ViewedImages(Harness):
    PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (40).to_bytes(4, "big") + (30).to_bytes(4, "big")

    def setUp(self):
        super().setUp()
        self.logs = self.dir / "logs" / "sessions"
        self.logs.mkdir(parents=True)
        for name, value in (("roots", lambda: [str(self.dir / "logs" / "**" / "*.jsonl")]),
                            ("refresh", lambda root, wait=None: viewed.scan(root))):
            p = mock.patch.object(viewed, name, value)
            p.start()
            self.addCleanup(p.stop)

    def step(self, thread, tool, name, path, private=False):
        self.store.turn_event(thread, {"type": "tool.started", "turn": "t1", "data": {
            "id": tool, "name": name, "input": json.dumps({"file_path": path}) if path else ""}}, private=private)

    def write(self, name, *lines, end="\n"):
        with open(self.logs / name, "a") as f:
            f.write("\n".join(json.dumps(x) for x in lines) + end)

    def claude(self, tool, data):
        return {"message": {"content": [{"type": "tool_result", "tool_use_id": tool, "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(data).decode()}}]}]}}

    def view(self, tool, path):
        return {"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "ImageView", "id": tool, "path": "file://" + path}}}

    def output(self, *images):
        return {"type": "response_item", "payload": {"type": "custom_tool_call_output", "output": [
            {"type": "input_image", "image_url": "data:image/png;base64," + base64.b64encode(i).decode()} for i in images]}}

    def viewed(self, thread, tool):
        return self.app("GET", f"/v1/viewed?thread={thread}&turn=t1&tool={tool}")[1]["files"]

    def body(self, file):
        return self.app("GET", "/v1/file/" + file["file_id"])[1]

    def test_claude_image_is_read_from_the_transcript(self):
        thread, other = self.topic(), self.topic()
        self.step(thread, "toolu_a", "Read", "/tmp/shot.png")
        self.step(thread, "toolu_s", "Read", "/home/x/.ssh/key.png")
        self.step(thread, "toolu_t", "Read", "/tmp/notes.txt")
        self.write("../a.jsonl", {"x": 1}, self.claude("toolu_a", self.PNG + b"a"), self.claude("toolu_s", self.PNG + b"s"),
                   self.claude("toolu_t", self.PNG + b"t"), self.claude("toolu_unknown", self.PNG + b"u"))
        files = self.viewed(thread, "toolu_a")
        self.assertEqual([(f["name"], f["width"], f["height"]) for f in files], [("shot.png", 40, 30)])
        self.assertEqual(self.body(files[0]), self.PNG + b"a")
        self.assertEqual(self.viewed(other, "toolu_a"), [])
        for tool in ("toolu_s", "toolu_t", "toolu_unknown"):
            self.assertEqual(self.viewed(thread, tool), [])
            self.assertEqual(self.app("GET", f"/v1/file/view.0.{tool}")[0], 404)

    def test_a_line_still_being_written_is_read_later(self):
        thread = self.topic()
        self.step(thread, "toolu_b", "Read", "/tmp/b.png")
        line = json.dumps(self.claude("toolu_b", self.PNG + b"b"))
        (self.logs.parent / "b.jsonl").write_text(line[:60])
        self.assertEqual(self.viewed(thread, "toolu_b"), [])
        (self.logs.parent / "b.jsonl").write_text(line + "\n")
        self.assertEqual(self.body(self.viewed(thread, "toolu_b")[0]), self.PNG + b"b")

    def test_codex_images_are_matched_or_shown_together(self):
        thread = self.topic()
        real = self.dir / "one.png"
        real.write_bytes(self.PNG + b"1")
        for tool in ("exec-1", "exec-2", "exec-3", "exec-4", "exec-5", "exec-6"):
            self.step(thread, tool, "imageView", "")
        script = {"type": "response_item", "payload": {"type": "custom_tool_call", "input": "view('/t/first.png'); view('/t/second.png')"}}
        self.write("c.jsonl", script, self.view("exec-2", "/t/second.png"), self.view("exec-1", "/t/first.png"), self.output(self.PNG + b"F", self.PNG + b"S"))
        self.assertEqual(self.body(self.viewed(thread, "exec-1")[0]), self.PNG + b"F")
        self.assertEqual(self.viewed(thread, "exec-2")[0]["name"], "second.png")
        # Told apart by the file itself; a step can span two scans.
        self.write("c.jsonl", dict(script, payload={"type": "custom_tool_call", "input": "loop()"}), self.view("exec-3", "/gone.png"), self.view("exec-4", str(real)))
        self.assertEqual(self.viewed(thread, "exec-4"), [])
        self.write("c.jsonl", self.output(self.PNG + b"1", self.PNG + b"2"))
        self.assertEqual(self.body(self.viewed(thread, "exec-4")[0]), self.PNG + b"1")
        self.assertEqual(self.body(self.viewed(thread, "exec-3")[0]), self.PNG + b"2")
        self.write("c.jsonl", self.view("exec-5", "/gone5.png"), self.view("exec-6", "/gone6.png"), self.output(self.PNG + b"5", self.PNG + b"6"))
        self.assertEqual(len(self.viewed(thread, "exec-5")), 2)

    def test_private_images_are_never_indexed(self):
        thread = self.topic()
        self.store.set_private(thread, True)
        self.step(thread, "toolu_p", "Read", "/tmp/p.png", private=True)
        self.write("p.jsonl", self.claude("toolu_p", self.PNG))
        self.assertEqual(self.viewed(thread, "toolu_p"), [])
        self.assertNotIn(b"toolu_p", (self.dir / "viewed.db").read_bytes())


class BriefEvents(Harness):
    def test_long_tool_text_is_fetched_on_demand(self):
        thread = self.topic()
        long, code = "x" * 9000, "y" * 4000
        self.store.turn_event(thread, {"type": "tool.started", "turn": "t1", "data": {"id": "a", "name": "Write", "input": {"file_path": "/f", "content": code}}}, private=False)
        self.store.turn_event(thread, {"type": "tool.finished", "turn": "t1", "data": {"id": "a", "state": "ok", "output": long}}, private=False)
        self.store.turn_event(thread, {"type": "tool.finished", "turn": "t1", "data": {"id": "b", "state": "ok", "output": "short"}}, private=False)
        whole = self.app("GET", f"/v1/events?thread={thread}")[1]["events"]
        self.assertEqual(whole[1]["data"]["output"], long)
        cut = self.app("GET", f"/v1/events?thread={thread}&brief=1")[1]["events"]
        self.assertEqual(len(cut[0]["data"]["input"]["content"]), 1500)
        self.assertEqual(cut[0]["data"]["input"]["file_path"], "/f")
        self.assertEqual((len(cut[1]["data"]["output"]), cut[1]["data"]["more"]), (1500, True))
        self.assertNotIn("more", cut[2]["data"])
        self.assertEqual(self.app("GET", f"/v1/tool?thread={thread}&turn=t1&tool=a")[1], {"input": {"file_path": "/f", "content": code}, "output": long})
        self.assertEqual(self.app("GET", f"/v1/tool?thread={thread}&turn=t1&tool=zz")[0], 404)


class WhileAtTheMac(Harness):
    def setUp(self):
        super().setUp()
        self.now = 1000.0
        self.surface.attention._clock = lambda: self.now
        self.store.save_push_token("phone", "a" * 64)

    def say(self, thread, kind="reply", turn="t"):
        self.surface.send(self.address(thread), Outbound(markdown=kind, kind=kind, turn=turn))

    def settle(self):
        time.sleep(1.3)     # the worker looks at held alerts every second

    def test_front_holds_everything_and_leaving_sends_what_is_unread(self):
        seen, missed = self.topic(), self.topic()
        self.surface.attention.report("mac", front=True, thread=seen)
        self.say(seen)
        self.say(missed)
        self.settle()
        self.assertEqual(self.alerts, [])
        self.store.mark_read(seen, self.store.topic(seen)["last"]["message_id"], device="mac")
        self.surface.attention.report("mac", front=False, thread=None)
        self.now += 30
        self.settle()
        self.assertFalse([a for a in self.alerts if "clear" not in a])
        self.now += 31
        self.settle()
        sent = [a for a in self.alerts if "clear" not in a]
        self.assertEqual([a["thread"] for a in sent], [missed])
        self.assertIn(str(seen), sent[0]["read"])

    def test_a_visible_conversation_holds_only_itself(self):
        shown, other = self.topic(), self.topic()
        self.surface.attention.report("mac", front=False, thread=shown)
        self.say(shown)
        self.say(other)
        self.wait_alerts(1)
        self.settle()
        self.assertEqual([a["thread"] for a in self.alerts], [other])

    def test_a_closed_lid_stops_holding(self):
        thread = self.topic()
        self.surface.attention.report("mac", front=True, thread=thread)
        self.say(thread)
        self.now += 76
        self.wait_alerts(1)
        self.assertEqual(self.alerts[0]["thread"], thread)

    def test_nothing_to_clear_costs_no_push(self):
        a = self.surface.attention
        clear = {"thread": 4, "through": 9, "resolved": []}
        self.assertTrue(a.clearing(clear))      # after a restart: unknown, so ask
        self.assertFalse(a.clearing(clear))
        a.sent(4)
        self.assertTrue(a.clearing(clear))

    def test_the_phone_cannot_hold_its_own_alerts(self):
        self.assertEqual(self.app("POST", "/v1/active", {"front": True, "thread": 0})[0], 200)
        self.assertFalse(self.surface.attention._leases)
        with self.store.lock:
            self.store.db.execute("DELETE FROM push_tokens")
        self.app("POST", "/v1/active", {"front": True, "thread": None})
        self.assertEqual(len(self.surface.attention._leases), 1)


class PushPayloads(unittest.TestCase):
    def test_replacement_and_sound(self):
        def push(kind, mid, quiet=False, thread=4):
            with mock.patch.object(apns, "post") as post:
                apns.deliver("test", {"thread": thread, "kind": kind, "quiet": quiet,
                                      "info": {"thread_id": thread, "message_id": mid}})
                return post.call_args.kwargs["collapse"], post.call_args.args[1]

        first, start = push("interim", 10)
        update, later = push("interim", 11, True)
        final, answer = push("reply", 12)
        self.assertEqual(first, update)
        self.assertEqual(first, final)
        self.assertEqual(start["aps"]["sound"], "default")
        self.assertEqual(later["aps"]["interruption-level"], "passive")
        self.assertNotIn("sound", later["aps"])
        self.assertEqual(answer["aps"]["sound"], "default")
        self.assertEqual(answer["message_id"], 12)
        self.assertEqual(len({first, push("request", 13)[0], push("request", 14)[0],
                              push("notice", 15)[0], push("reply", 16, thread=5)[0]}), 5)

    def test_clear_is_a_background_push(self):
        with mock.patch.object(apns, "settings", return_value={"bundle": "test", "team": "", "host": "test"}), \
                mock.patch.object(apns, "_bearer", return_value="test"), mock.patch("httpx.Client") as client:
            apns.deliver("a" * 64, {"thread": 4, "clear": {"thread": 4, "through": 15, "resolved": []}})
            sent = client.return_value.__enter__.return_value.post.call_args.kwargs
            self.assertEqual(sent["headers"]["apns-push-type"], "background")
            self.assertEqual(sent["headers"]["apns-priority"], "5")
            self.assertEqual(sent["headers"]["apns-collapse-id"], "read-4")
            self.assertEqual(sent["json"]["aps"], {"content-available": 1})


class Notifications(Harness):
    def test_phone_updates_and_read_receipts(self):
        self.store.phone_interim = True
        thread = self.topic()
        a = self.address(thread)
        for kind, turn in [("interim", "t1"), ("interim", "t1"), ("request", "t1"),
                           ("reply", "t1"), ("interim", "t2")]:
            self.surface.send(a, Outbound(markdown=kind, kind=kind, turn=turn))
        self.wait_alerts(5)
        self.assertEqual([x["quiet"] for x in self.alerts], [False, True, False, False, False])
        self.assertFalse(self.store.settings()["notify"]["interim"])
        ids = [x["info"]["message_id"] for x in self.alerts]
        self.store.save_push_token("phone", "a" * 64)
        self.store.mark_read(thread, ids[0], device="phone")
        self.assertFalse(self.store._clears)
        self.store.mark_read(thread, ids[1], device="desktop")
        self.store.mark_read(thread, ids[3], device="desktop")
        self.store.turn_event(thread, {"type": "request.resolved", "data": {"message": ids[2]}}, private=False)
        self.store._clears[thread]["due"] = 0
        self.store.flush_clears()
        self.wait_alerts(6)
        self.assertEqual(self.alerts[-1]["clear"], {"thread": thread, "through": ids[3], "resolved": [ids[2]]})


    def test_notifications(self):
        thread = self.topic()
        a = self.address(thread)

        def send(text, kind, turn=None):
            return self.surface.send(a, Outbound(markdown=text, kind=kind, turn=turn))[0]
        send("final", "reply", "t9")
        send("thinking", "interim", "t9")
        card = self.surface.progress(a, "t9", Progress(header="working"))
        send("plain notify", "notice")
        send("menu", "system")
        self.wait_alerts(2)
        self.assertEqual([x["body"] for x in self.alerts], ["final", "plain notify"])
        self.assertEqual((self.alerts[0]["title"], self.alerts[0]["info"]["thread_id"]), ("Work", thread))
        self.alerts.clear()
        self.surface.edit(card, Outbound(markdown="need you", kind="request"))
        self.wait_alerts(1)
        self.assertEqual([x["body"] for x in self.alerts], ["need you"])
        self.alerts.clear()
        # A turn whose answer went out as narration notifies at its end.
        send("the answer as narration", "interim", "t10")
        self.surface.turn_done(a, "t10", "ok")
        self.wait_alerts(1)
        self.assertEqual([x["body"] for x in self.alerts], ["the answer as narration"])
        self.alerts.clear()
        self.app("PATCH", f"/v1/topics/{thread}", {"notify": "none"})
        send("quiet", "reply")
        self.app("PATCH", "/v1/settings", {"notify": {"interim": True}})
        self.app("PATCH", f"/v1/topics/{thread}", {"notify": "default"})
        send("loud interim", "interim")
        self.wait_alerts(1)
        self.assertEqual([x["body"] for x in self.alerts], ["loud interim"])
        topic = self.store.topic(thread)
        self.assertGreater(topic["unread"], 0)
        self.app("POST", "/v1/read", {"thread": thread, "message_id": topic["last"]["message_id"]})
        self.assertEqual(self.store.topic(thread)["unread"], 0)

    def test_rules(self):
        d = storemod.DEFAULTS
        self.assertTrue(should_notify("reply", "default", d))
        self.assertTrue(should_notify("request", "default", d))
        self.assertTrue(should_notify("notice", "default", d))
        for kind in ("interim", "progress", "system"):
            self.assertFalse(should_notify(kind, "default", d))
        self.assertTrue(should_notify("progress", "all", d))
        self.assertTrue(should_notify("request", "replies", d))
        self.assertFalse(should_notify("notice", "replies", d))
        self.assertFalse(should_notify("reply", "requests", d))
        self.assertFalse(should_notify("request", "none", d))
        self.assertFalse(should_notify("reply", "default", d, edit=True, old_kind="reply"))
        self.assertTrue(should_notify("request", "default", d, edit=True, old_kind="progress"))


class OtherProcesses(Harness):
    def test_send_from_another_process_goes_through_the_daemon(self):
        boot = self.app("GET", "/v1/bootstrap")[1]
        events = self.stream(boot["seq"])
        other = appmod.AppSurface(root=self.dir)          # a cycle or `herald notify`
        address = other.unprompted_address()
        self.assertEqual(address, Address("app", CHAT, UPDATES))
        refs = other.send(address, Outbound(markdown="**Digest**", kind="notice",
                                            buttons=[[Button("Open", "x:1")]]))
        self.assertFalse(other.serving)
        self.assertEqual(self.store.message(refs[0].id)["markdown"], "**Digest**")
        self.wait_for(events, "message", pred=lambda e: e["message"]["id"] == refs[0].id)
        self.wait_alerts(1)
        self.assertEqual(self.alerts[0]["body"], "Digest")
        self.assertTrue(other.clear_buttons(refs[0]))
        self.assertIsNone(self.store.message(refs[0].id)["buttons"])
        note = self.dir / "n.txt"
        note.write_text("file body")
        fref = other.send_file(address, note, caption="here")[0]
        self.assertEqual(self.store.message(fref.id)["plain"], "here")

    def test_send_while_the_daemon_is_down_is_announced_later(self):
        # The daemon is supposed to be down. Its one-second sweep can
        # otherwise announce the message before the test opens the stream.
        announce = self.store.announce_pending
        self.enterContext(mock.patch.object(self.store, "announce_pending", return_value=0))
        self.surface._control.shutdown()
        self.surface._control.server_close()
        (self.dir / appmod.SOCKET).unlink()
        other = appmod.AppSurface(root=self.dir)
        ref = other.send(other.unprompted_address(), Outbound(markdown="while down", kind="notice"))[0]
        self.assertEqual(self.store.message(ref.id)["plain"], "while down")
        boot = self.app("GET", "/v1/bootstrap")[1]
        events = self.stream(boot["seq"])
        self.assertEqual(announce(), 1)
        self.wait_for(events, "message", pred=lambda e: e["message"]["id"] == ref.id)
        self.wait_alerts(1)
        self.assertEqual(self.alerts[0]["body"], "while down")
        self.assertEqual(announce(), 0)
        # Ids from both writers never collide.
        mine = self.surface.send(other.unprompted_address(), Outbound(markdown="mine"))[0]
        self.assertGreater(mine.id, ref.id)


class Keys(Harness):
    def test_adopted_telegram_keys(self):
        s = self.surface
        self.assertEqual(s.address_for(f"{CHAT}:57"), Address("app", CHAT, 57))
        self.assertEqual(s.address_for(f"{CHAT}:57").key, f"{CHAT}:57")
        self.assertEqual(s.address_for(f"{CHAT}:main"), Address("app", CHAT, None))
        self.assertIsNone(s.address_for("app:57"))
        self.assertIsNone(s.address_for("-100999:57"))
        self.assertTrue(s.owns(f"{CHAT}:57"))
        self.assertEqual(s.unprompted_address("general"), Address("app", CHAT, None))
        self.assertEqual(s.scope(Address("app", CHAT, 57)), CHAT)

    def test_chat_is_kept_by_the_store(self):
        # Later runs do not depend on the Telegram setting.
        again = appmod.AppSurface(root=self.dir)
        with mock.patch.object(appmod.config, "secret", lambda path, default=None: default):
            self.assertEqual(again.chat(), CHAT)


class FreshInstall(Harness):
    chat = None

    def test_without_telegram_keys_are_the_surfaces_own(self):
        s = self.surface
        self.assertEqual(self.store.chat_id, "app")
        self.assertEqual(s.address_for("app:57").key, "app:57")
        self.assertEqual(s.address_for("app:main"), Address("app", "app", None))
        self.assertFalse(s.owns("app:57"))
        self.assertEqual(self.app("GET", "/v1/bootstrap")[1]["chat_id"], 0)


class OldGatewayStore(unittest.TestCase):
    def test_a_gateway_native_db_keeps_its_ids_and_topics(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "native.db"
            old = storemod.SCHEMA.split("CREATE TABLE IF NOT EXISTS turn_events")[0]
            c = sqlite3.connect(path)
            c.executescript(old)
            c.execute("INSERT INTO meta VALUES('next_message_id', 9000), ('id_base', 8000), ('seq', 40)")
            c.execute("INSERT INTO topics(thread,name,created,icon_color,updated) VALUES(57,'Coursework',1,1,1)")
            c.execute("INSERT INTO messages(id,thread,date,from_bot,plain,text_html,kind) "
                      "VALUES(8500,57,2,1,'old answer','old answer','reply')")
            c.commit()
            c.close()
            store = Store(path, chat_id=CHAT, user_id=USER)
            self.assertEqual(store.chat_id, CHAT)
            self.assertEqual(store.page(57)[0]["id"], 8500)
            self.assertEqual(store.topic(57)["name"], "Coursework")
            self.assertEqual(store.seq, 40)
            self.assertEqual(store._new_id(), 9000)
            store.close()


class TurnEventPages(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.store = Store(pathlib.Path(d.name) / "native.db", chat_id=CHAT, user_id=USER)

    def turn(self, name, output="ok"):
        for kind, data in (("turn.started", {}), ("tool.finished", {"id": "t", "output": output}), ("turn.ended", {})):
            self.store.turn_event(5, {"type": kind, "turn": name, "data": data}, private=False)

    def test_newest_whole_turns_first_then_older_pages(self):
        for i in range(5):
            self.turn(f"turn{i}")
        page = self.store.turn_events_page(5, turns=2)
        self.assertEqual([e["turn"] for e in page["events"]], ["turn3"] * 3 + ["turn4"] * 3)
        self.assertTrue(page["older"])
        older = self.store.turn_events_page(5, before=page["events"][0]["seq"], turns=10)
        self.assertEqual({e["turn"] for e in older["events"]}, {"turn0", "turn1", "turn2"})
        self.assertFalse(older["older"])

    def test_long_tool_output_is_cut_for_clients_but_kept(self):
        self.turn("big", output="x" * 300_000)
        sent = [e for e in self.store.turn_events(5) if e["event"] == "tool.finished"][0]["data"]["output"]
        self.assertLess(len(sent), 17_000)
        self.assertIn("more characters not shown", sent)
        streamed = [d for _, d in self.store.recent if d.get("event") == "tool.finished"][0]["data"]["output"]
        self.assertEqual(streamed, sent)
        kept = self.store.db.execute("SELECT data FROM turn_events WHERE type='tool.finished'").fetchone()["data"]
        self.assertGreater(len(kept), 300_000)


class DevBuilds(unittest.TestCase):
    def test_lists_published_builds_with_install_links(self):
        import plistlib
        from herald.surfaces.app import server as srv
        with tempfile.TemporaryDirectory() as d:
            folder = pathlib.Path(d)
            meta = {"bundle-identifier": "com.example.app", "bundle-version": "1.2", "title": "Example"}
            (folder / "Example.plist").write_bytes(plistlib.dumps({"items": [{"metadata": meta}]}))
            (folder / "Example.ipa").write_bytes(b"x" * 10)
            (folder / "Orphan.plist").write_bytes(plistlib.dumps({"items": [{"metadata": meta}]}))
            values = {"ios.ota_url": "https://ota.example:8460/", "ios.ota_dir": d}
            with mock.patch("herald.config.get", lambda key, default=None: values.get(key, default)):
                builds = srv.dev_builds()
        self.assertEqual([b["name"] for b in builds], ["Example"])
        self.assertEqual(builds[0]["install"],
                         "itms-services://?action=download-manifest&url=https://ota.example:8460/Example.plist")
        self.assertEqual(builds[0]["size"], 10)


class Import(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = pathlib.Path(d.name)
        self.store = Store(self.dir / "native.db", chat_id=CHAT, user_id=USER, updates_thread=UPDATES, id_floor=200)

    def sources(self):
        t = "2026-11-24T10:00:00-05:00"
        log = [
            dict(id=1, ts=t, direction="in", method="message", chat_id=CHAT, thread_id=50, message_id=100, ok=None,
                 text="hi there", extra=json.dumps({"from": USER, "reply_to_message_id": 50}), private=0),
            dict(id=2, ts=t, direction="out", method="sendMessage", chat_id=CHAT, thread_id=50, message_id=101,
                 ok=1, text="<i>working · 3s</i>", extra=json.dumps({"parse_mode": "HTML"}), private=0),
            dict(id=3, ts=t, direction="out", method="editMessageText", chat_id=CHAT, thread_id=50, message_id=101,
                 ok=1, text="<i>done · 9s</i>", extra=json.dumps({"parse_mode": "HTML"}), private=0),
            dict(id=4, ts=t, direction="out", method="sendMessage", chat_id=CHAT, thread_id=50, message_id=102,
                 ok=1, text="answer <b>bold</b>", extra=json.dumps({"parse_mode": "HTML"}), private=0),
            dict(id=5, ts=t, direction="out", method="sendMessage", chat_id=CHAT, thread_id=60, message_id=103,
                 ok=1, text="course reply", extra=None, private=0),
            dict(id=6, ts=t, direction="in", method="message", chat_id=CHAT, thread_id=50, message_id=104,
                 ok=None, text=None, extra=json.dumps({"from": USER}), private=1),
            dict(id=7, ts=t, direction="out", method="editForumTopic", chat_id=CHAT, thread_id=50, message_id=None,
                 ok=1, text=None, extra=json.dumps({"name": "Plans 🟠"}), private=0),
        ]
        a, b = self.dir / "a.jsonl", self.dir / "b.jsonl"
        a.write_text("x")
        b.write_text("x")
        found = [dict(sid="s-ok", engine="claude", path=a, topic=f"{CHAT}:50"),
                 dict(sid="s-course", engine="claude", path=b, topic=f"{CHAT}:60"),
                 dict(sid="s-old", engine="codex", path=a, topic="")]
        owners = {(CHAT, 103): "s-course"}
        return log, {f"{CHAT}:{UPDATES}": "Daily"}, found, owners

    def run_import(self):
        turns = [{"ts": "2026-11-01T10:00:00Z", "user": "earlier question", "reply": "earlier **answer**",
                  "reply_ts": "2026-11-01T10:01:00Z"},
                 {"ts": "2026-11-25T10:00:00Z", "user": "after the log began", "reply": "dup",
                  "reply_ts": "2026-11-25T10:01:00Z"}]
        return importer.run(self.store, sources=self.sources(), course=lambda p: p.name == "b.jsonl",
                            parse=lambda p: turns, safe=lambda s: s)

    def test_import(self):
        counts = self.run_import()
        self.assertEqual(counts["telegram_messages"], 3)
        self.assertEqual(counts["telegram_skipped_course"], 1)
        self.assertEqual(counts["sessions_skipped_course"], 1)
        self.assertEqual(counts["telegram_skipped_private"], 1)
        self.assertEqual(counts["transcript_messages"], 4)
        db = self.store.db
        self.assertIsNone(db.execute("SELECT 1 FROM messages WHERE id=103").fetchone())
        self.assertEqual(db.execute("SELECT kind, text_html FROM messages WHERE id=101").fetchone()[:],
                         ("progress", "<i>done · 9s</i>"))
        self.assertEqual(db.execute("SELECT name FROM topics WHERE thread=50").fetchone()[0], "Plans")
        self.assertEqual(db.execute("SELECT name FROM topics WHERE thread=?", (UPDATES,)).fetchone()[0], "Daily")
        tx = db.execute("SELECT id, thread, markdown FROM messages WHERE src LIKE 'tx:s-ok:%' ORDER BY id").fetchall()
        self.assertEqual([r[1] for r in tx], [50, 50])
        self.assertTrue(all(r[0] < 0 for r in tx))
        self.assertEqual(tx[1][2], "earlier **answer**")
        self.assertEqual(self.store.topic(50)["unread"], 0)
        again = self.run_import()
        self.assertEqual((again["telegram_messages"], again["transcript_messages"]), (0, 0))
        self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 7)

    def test_course_messages_in_log_are_excluded(self):
        log, names, found, owners = self.sources()
        owners[(CHAT, 102)] = "s-course"
        counts = importer.run(self.store, sources=(log, names, found, owners), course=lambda p: p.name == "b.jsonl",
                              parse=lambda p: [], safe=lambda s: s)
        self.assertEqual(counts["telegram_skipped_course"], 2)
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM messages WHERE id=102").fetchone())

    def test_a_pairing_database_does_not_undo_the_import(self):
        # `herald app setup` creates chat.db with the device tables only.
        from herald.surfaces.app import pairing
        root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        pairing.new_code(root)
        counts = importer.run(self.store, chat_db=root / "chat.db", sources=self.sources(),
                              course=lambda p: False, parse=lambda p: [], safe=lambda s: s)
        self.assertGreater(counts["telegram_messages"], 0)
        self.assertGreater(self.store.db.execute("SELECT count(*) FROM messages").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()


class CoreTurn(Harness):
    """A whole turn of the conversation core through this surface: what the
    app shows is the core's own reply, progress and event stream, with no
    Telegram-era acknowledgement of a steered message."""

    def setUp(self):
        super().setUp()
        import contextlib
        import types
        from herald import claude_accounts, codex_accounts, db, surfaces, think
        from herald.conversation import core
        sys.path.insert(0, str(ROOT / "tests"))
        import surface_harness as harness
        self.core, self.think = core, think
        state = {"offset": 0, "threads": {}}
        harness.reset_core(self, state)
        self.state = state
        surfaces.reset()
        surfaces.register(self.surface)
        self.addCleanup(surfaces.reset)
        self.surface.private = core.is_private
        con = sqlite3.connect(":memory:", check_same_thread=False)
        con.row_factory = sqlite3.Row
        con.executescript(db.SCHEMA)
        self.addCleanup(con.close)

        @contextlib.contextmanager
        def session():
            with con:
                yield con

        real_get = core.config.get
        values = {"surfaces.enabled": ["app"], "surfaces.primary": "app", "surfaces.fallback": []}

        def think_(prompt, **kw):
            kw["on_progress"](think.Progress("text", "Checking the calendar."))
            kw["on_progress"](think.Progress("tool", "Bash: herald db", tool="c1"))
            kw["on_progress"](think.Progress("tool_done", "ok", tool="c1"))
            return types.SimpleNamespace(ok=True, cancelled=False, rate_limited=False, text="Nothing today.",
                                         session_id="sess-1", cost_usd=0.0, error=None, model="opus",
                                         context_tokens=10, context_window=100)
        for p in (mock.patch.object(core.config, "get", lambda p, d=None: values.get(p, real_get(p, d))),
                  mock.patch.object(core.config, "default_engine", return_value="claude"),
                  mock.patch.object(db, "session", session),
                  mock.patch.object(think, "think", think_),
                  mock.patch.object(core.routing, "enabled", return_value=False),
                  mock.patch.object(claude_accounts, "enabled", return_value=False),
                  mock.patch.object(codex_accounts, "enabled", return_value=False),
                  mock.patch.object(core, "delta_for", return_value=""),
                  mock.patch.object(core, "orientation_for", return_value="card"),
                  mock.patch.object(core.activity, "Turn", lambda *a, **k: contextlib.nullcontext()),
                  mock.patch.object(core.handoff, "begin", lambda *a, **k: None),
                  mock.patch("builtins.print")):
            p.start()
            self.addCleanup(p.stop)

    def test_a_message_from_the_app_gets_a_turn_and_its_reply(self):
        thread = self.topic()
        status, body = self.app("POST", "/v1/send", {"thread": thread, "text": "anything today?"})
        self.assertEqual(status, 200, body)
        inbound = self.inbound[-1]
        self.assertEqual(inbound.key, f"{CHAT}:{thread}", "the app keeps the Telegram key shape")
        self.core.handle(inbound, self.state)
        messages = self.app("GET", f"/v1/messages?thread={thread}&limit=20")[1]["messages"]
        by_kind = {}
        for m in messages:
            by_kind.setdefault(m["kind"], []).append(m)
        self.assertEqual([m["markdown"] for m in by_kind["reply"]], ["Nothing today."])
        self.assertEqual([m["markdown"] for m in by_kind["interim"]], ["Checking the calendar."])
        turn = by_kind["reply"][0]["turn"]
        events = self.app("GET", f"/v1/events?thread={thread}&turn={turn}")[1]["events"]
        kinds = [e["event"] for e in events]
        self.assertEqual(kinds[0], "turn.started")
        self.assertEqual(kinds[-1], "turn.ended")
        self.assertIn("tool.finished", kinds)
        self.assertEqual(events[-1]["data"]["answer"], [by_kind["reply"][0]["id"]])

    def test_a_steered_message_is_marked_not_answered(self):
        thread = self.topic()
        self.app("POST", "/v1/send", {"thread": thread, "text": "and tomorrow?"})
        inbound = self.inbound[-1]
        live = self.core.Working(self.address(thread), surface=self.surface, turn="t-live")
        self.core._live_turns[inbound.key] = live
        with mock.patch.object(self.think, "steer", return_value=True), \
             mock.patch.object(self.think, "current_progress", return_value=""):
            self.assertTrue(self.core._try_steer(inbound, inbound.key, self.state))
        messages = self.app("GET", f"/v1/messages?thread={thread}&limit=20")[1]["messages"]
        self.assertFalse([m for m in messages if m["from"] == "bot"], "no acknowledgement message")
        events = self.app("GET", f"/v1/events?thread={thread}&turn=t-live")[1]["events"]
        self.assertEqual([e["event"] for e in events], ["input.steered"])
