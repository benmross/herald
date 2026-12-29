"""The App API additions for the timeline client (docs/app.md, last section).

Pairing by one-time code, the context panel, usage, models, session controls
that change a conversation without chat messages, the inbox, and queued
sends. Everything runs on 127.0.0.1 without TLS in temporary directories, with
APNs, Telegram and urllib made to fail loudly (test_app_surface.Harness), and
the engine replaced, so nothing reaches a network, a phone or the live install.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import sqlite3
import sys
import time
import types
import unittest
from datetime import datetime
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

from test_app_surface import DEVICE_TOKEN, Harness  # noqa: E402
from herald.surfaces.app import pairing  # noqa: E402


def wait(pred, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


class Pairing(Harness):
    def setUp(self):
        super().setUp()
        self.settings["devices"] = {}      # any tailnet (here, loopback) address may pair

    def pair(self, code, token="b" * 64, name="phone"):
        return self.app("POST", "/v1/pair", {"code": code, "token": token, "name": name}, token="")

    def test_a_code_pins_a_new_device_once(self):
        status, _ = self.app("GET", "/v1/bootstrap")
        self.assertEqual(status, 403, "an unpaired token gets nothing")
        code = pairing.new_code(self.dir, "phone")
        stored = sqlite3.connect(self.dir / "chat.db").execute("SELECT digest FROM pair_codes").fetchone()[0]
        self.assertNotIn(code, stored, "codes are stored hashed")
        status, body = self.pair(code.lower()[:4] + "-" + code[4:].lower())
        self.assertEqual(status, 200, body)
        self.assertEqual(body["device"], "phone")
        self.assertIn("topics", body["bootstrap"])
        status, _ = self.app("GET", "/v1/bootstrap", token="b" * 64)
        self.assertEqual(status, 200, "the paired token now works")
        self.assertEqual(self.pair(code, token="c" * 64)[0], 403, "single use")
        # A second device with the same requested name gets its own.
        self.assertEqual(self.pair(pairing.new_code(self.dir), token="d" * 64)[1]["device"], "phone-2")
        names = [d["name"] for d in pairing.devices(self.dir)]
        self.assertEqual(names, ["phone", "phone-2"])
        self.assertTrue(pairing.forget(self.dir, "phone"))
        self.assertEqual(self.app("GET", "/v1/bootstrap", token="b" * 64)[0], 403, "forgotten")

    def test_expired_codes_fail_and_five_failures_lock_pairing(self):
        old = pairing.new_code(self.dir, ttl=-1)
        self.assertEqual(self.pair(old)[0], 403)
        for _ in range(4):
            self.assertEqual(self.pair("WRONG123")[0], 403)
        status, body = self.pair(pairing.new_code(self.dir))
        self.assertEqual(status, 429, "locked even for a good code")
        self.assertGreater(body["retry_after"], 0)

    def test_a_browser_cannot_pair(self):
        code = pairing.new_code(self.dir)
        status, _ = self.app("POST", "/v1/pair", {"code": code, "token": "b" * 64}, token="",
                             headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)

    def test_listed_addresses_keep_first_token_pinning(self):
        self.settings["devices"] = {"127.0.0.1": "mac"}
        self.assertEqual(self.app("GET", "/v1/bootstrap", token="e" * 64)[0], 200)
        self.assertEqual(self.app("GET", "/v1/bootstrap", token="f" * 64)[0], 403)
        # A code-paired token is accepted from a listed address too.
        self.assertEqual(self.pair(pairing.new_code(self.dir), token="f" * 64)[0], 200)
        self.assertEqual(self.app("GET", "/v1/bootstrap", token="f" * 64)[0], 200)

    def test_only_tailnet_addresses_are_admitted_without_a_device_list(self):
        self.assertTrue(self.surface.admits("100.101.102.103"))
        self.assertTrue(self.surface.admits("fd7a:115c:a1e0::1"))
        self.assertFalse(self.surface.admits("192.168.1.20"))
        self.assertFalse(self.surface.admits("8.8.8.8"))
        self.settings["devices"] = {"100.64.0.5": "phone"}
        self.assertFalse(self.surface.admits("100.101.102.103"), "a device list narrows it")


class WithCore(Harness):
    """The app surface with the real conversation core behind it."""

    def setUp(self):
        super().setUp()
        from herald import claude_accounts, codex_accounts, db, surfaces, think
        from herald.conversation import control, core
        import surface_harness as harness
        self.core, self.control = core, control
        self.state = {"offset": 0, "threads": {}}
        harness.reset_core(self, self.state)
        surfaces.reset()
        surfaces.register(self.surface)
        self.addCleanup(surfaces.reset)
        self.surface.private = core.is_private
        self.surface.core = core.Core(self.state)
        self.con = sqlite3.connect(":memory:", check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(db.SCHEMA)
        self.addCleanup(self.con.close)

        @contextlib.contextmanager
        def session():
            with self.con:
                yield self.con

        values = {"surfaces.enabled": ["app"], "surfaces.primary": "app", "surfaces.fallback": [],
                  "engines.claude.model": "opus", "engines.claude.effort": "medium"}
        real_get = core.config.get
        self.catalog = [{"engine": "claude", "model": "sonnet", "name": "Sonnet", "efforts": ["low", "high"],
                         "default_effort": "high"},
                        {"engine": "claude", "model": "opus", "name": "Opus", "efforts": ["low", "high", "max"]}]

        def think_(prompt, **kw):
            return types.SimpleNamespace(ok=True, cancelled=False, rate_limited=False, text="Done.",
                                         session_id="sess-1", cost_usd=0.0, error=None, model="opus",
                                         context_tokens=10, context_window=100)
        for p in (mock.patch.object(core.config, "get", lambda p, d=None: values.get(p, real_get(p, d))),
                  mock.patch.object(core.config, "default_engine", return_value="claude"),
                  mock.patch.object(core.config, "enabled_engines", return_value=["claude"]),
                  mock.patch.object(core.config, "reload", lambda: None),
                  mock.patch.object(db, "session", session),
                  mock.patch.object(think, "think", think_),
                  mock.patch.object(core.routing, "enabled", return_value=False),
                  mock.patch.object(claude_accounts, "enabled", return_value=False),
                  mock.patch.object(codex_accounts, "enabled", return_value=False),
                  mock.patch.object(core, "delta_for", return_value=""),
                  mock.patch.object(core, "orientation_for", return_value="card"),
                  mock.patch.object(core.activity, "Turn", lambda *a, **k: contextlib.nullcontext()),
                  mock.patch.object(core.handoff, "begin", lambda *a, **k: None),
                  mock.patch.object(control, "catalog", lambda refresh=False: (list(self.catalog), [])),
                  mock.patch("builtins.print")):
            p.start()
            self.addCleanup(p.stop)

    def bot_messages(self, thread):
        messages = self.app("GET", f"/v1/messages?thread={thread}&limit=50")[1]["messages"]
        return [m for m in messages if m["from"] == "bot"]

    def notices(self, thread):
        return [e["data"] for e in self.app("GET", f"/v1/events?thread={thread}")[1]["events"]
                if e["event"] == "notice"]


class TopicDirectory(WithCore):
    def test_topic_rpc_sees_unused_threads_and_never_private_ones(self):
        from herald import peers
        from herald.surfaces import SurfaceError
        source, idle, hidden = self.topic("Source"), self.topic("Unused"), self.topic("Hidden")
        address = self.address(source)
        self.store.set_private(hidden, True)
        ts = self.core.thread_state(self.state, address.key)
        ts.update(agent_generation="g")
        self.core._live_turns[address.key] = types.SimpleNamespace(address=address)
        ctx = dict(topic=address.key, generation="g", address=address.to_dict())
        with peers.online(ctx):
            args = dict(token=ctx["peer_token"], action="list", target="", body="")
            rows = self.surface._serve_rpc("topic", args)
            self.assertIn("Unused", [row["name"] for row in rows])
            self.assertNotIn("Hidden", [row["name"] for row in rows])
            with self.assertRaises(SurfaceError):
                self.surface._serve_rpc("topic", dict(args, action="run", target=str(idle), body="go"))
            detail = self.surface._serve_rpc("topic", dict(args, action="show", target=str(idle)))
            self.assertEqual(detail["recent"], [])
        with self.assertRaises(SurfaceError):
            self.surface._serve_rpc("topic", args)


class Context(WithCore):
    def test_context_describes_the_session_and_what_the_turns_left(self):
        thread = self.topic()
        self.app("POST", "/v1/send", {"thread": thread, "text": "write it"})
        self.core.handle(self.inbound[-1], self.state)
        address = self.address(thread)
        turn = "t-x"
        self.surface.event(address, self.core.TurnEvent("files", address.key, turn,
                                                        {"path": "/w/a.md", "action": "created"}, 1.0))
        self.surface.event(address, self.core.TurnEvent("todos", address.key, turn,
                                                        {"items": [{"text": "a", "state": "pending"}]}, 2.0))
        self.surface.event(address, self.core.TurnEvent("agent.started", address.key, turn,
                                                        {"id": "A", "description": "look"}, 3.0))
        status, ctx = self.app("GET", f"/v1/context?thread={thread}")
        self.assertEqual(status, 200, ctx)
        self.assertEqual((ctx["engine"], ctx["model"], ctx["effort"]), ("claude", "opus", "medium"))
        self.assertEqual(ctx["session"]["id"], "sess-1")
        self.assertEqual(ctx["context"], {"tokens": 10, "window": 100})
        self.assertIsNone(ctx["running"])
        self.assertFalse(ctx["private"])
        self.assertEqual(ctx["outputs"], [{"path": "/w/a.md", "action": "created", "turn": turn, "at": 1.0}])
        self.assertEqual(ctx["todos"], [{"text": "a", "state": "pending"}])
        self.assertEqual(ctx["agents"], [{"id": "A", "description": "look", "state": "running"}])
        self.assertEqual(ctx["queued"], [])
        for key in ("cwd", "machine", "branch", "requests", "account"):
            self.assertIn(key, ctx)

    def test_a_new_session_shows_what_it_was_handed(self):
        thread = self.topic()
        key = self.address(thread).key
        self.state["threads"][key] = {"session_id": "old", "turns": 9, "last_ts": time.time(), "model": None,
                                      "context_tokens": 80, "context_window": 100}

        def oriented(ts, fresh):
            if fresh:
                ts["handoff_shown"] = self.core.handoff.shown(self.con, ts, "What was said")
            return "card"
        with mock.patch.object(self.core, "orientation_for", oriented):
            for text in ("one", "two"):
                self.app("POST", "/v1/send", {"thread": thread, "text": text})
                self.core.handle(self.inbound[-1], self.state)
        events = self.app("GET", f"/v1/events?thread={thread}")[1]["events"]
        shown = [e for e in events if e["event"] == "handoff"]
        self.assertEqual(len(shown), 1, "only the first turn of the new session")
        self.assertEqual(shown[0]["data"]["reason"], "The last session had used 80% of its context.")
        self.assertEqual(shown[0]["data"]["last"]["turns"], 9)
        self.assertEqual(shown[0]["data"]["text"], "What was said")
        self.assertNotIn("handoff_shown", self.state["threads"][key])
        self.assertFalse([e for e in events if e["data"].get("renews")])

    def test_a_full_session_says_the_next_message_renews_it(self):
        thread = self.topic()
        with mock.patch.object(self.core.handoff, "at_capacity", return_value=True):
            self.app("POST", "/v1/send", {"thread": thread, "text": "one"})
            self.core.handle(self.inbound[-1], self.state)
        ended = [e for e in self.app("GET", f"/v1/events?thread={thread}")[1]["events"] if e["event"] == "turn.ended"]
        self.assertTrue(ended[-1]["data"]["renews"])

    def test_context_moves_while_a_turn_runs(self):
        thread = self.topic()
        address = self.address(thread)
        live = self.core.Working(address, surface=self.surface, turn="t-live")
        live.window = 1000
        self.core._live_turns[address.key] = live
        self.addCleanup(self.core._live_turns.pop, address.key, None)
        seq = self.store.seq
        live.on_progress(self.core.think.Progress("context", '{"tokens": 250, "window": null}'))
        sent = [e for _, e in self.store.events_since(seq, 0) if e["type"] == "context"]
        self.assertEqual(sent, [{"type": "context", "thread": thread, "tokens": 250, "window": 1000}])
        self.assertEqual(live._steps, 0)
        ctx = self.app("GET", f"/v1/context?thread={thread}")[1]["context"]
        self.assertEqual((ctx["tokens"], ctx["window"]), (250, 1000))
        self.assertEqual(self.app("GET", f"/v1/events?thread={thread}")[1]["events"], [], "not kept as history")

    def test_a_pending_approval_is_a_request_until_answered(self):
        from herald import notify
        thread = self.topic()
        self.assertTrue(notify.ask_approval(7, "Send the email?", to=self.address(thread)))
        ctx = self.app("GET", f"/v1/context?thread={thread}")[1]
        self.assertEqual([r["kind"] for r in ctx["requests"]], ["approval"])
        mid = ctx["requests"][0]["message"]
        self.surface.edit(self.core.MessageRef(self.address(thread), mid),
                          self.core.Outbound(markdown="Send the email? Approved.", buttons=[]))
        self.assertEqual(self.app("GET", f"/v1/context?thread={thread}")[1]["requests"], [])


class Controls(WithCore):
    def test_background_only_live_call(self):
        thread = self.topic()
        key = self.address(thread).key
        body = dict(thread=thread, turn="now", tool="shell")
        with mock.patch.dict(self.core._live_turns, {key: types.SimpleNamespace(turn="now")}), \
                mock.patch.object(self.core.think, "can_background", return_value=True), \
                mock.patch.object(self.core.think, "background_command", return_value=True) as send:
            for turn in ("old", "now"):
                status, result = self.app("POST", "/v1/background", dict(body, turn=turn))
                self.assertEqual(status, 200, result)
                self.assertEqual(result["backgrounded"], turn == "now")
            send.assert_called_once_with(key, "shell")

    def test_models_lists_each_engine(self):
        status, body = self.app("GET", "/v1/models")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["engines"][0]["engine"], "claude")
        self.assertEqual(body["engines"][0]["models"][0],
                         {"id": "sonnet", "label": "Sonnet", "efforts": ["low", "high"], "default_effort": "high"})

    def test_session_changes_are_notices_not_messages(self):
        thread = self.topic()
        status, body = self.app("POST", "/v1/session", {"thread": thread, "model": "sonnet", "effort": "high"})
        self.assertEqual(status, 200, body)
        self.assertEqual((body["context"]["model"], body["context"]["effort"]), ("sonnet", "high"))
        self.assertNotIn("pending", body)
        self.assertEqual(self.bot_messages(thread), [], "no chat message, no picker")
        kinds = [n["kind"] for n in self.notices(thread)]
        self.assertEqual(kinds, ["model", "model"])
        ts = self.state["threads"][self.address(thread).key]
        self.assertEqual(ts["effort_caps"]["model"], "sonnet", "the /models path recorded its levels")

    def test_new_session(self):
        thread = self.topic()
        key = self.address(thread).key
        self.state["threads"][key] = {"session_id": "old", "turns": 3, "last_ts": time.time(), "model": None}
        body = self.app("POST", "/v1/session", {"thread": thread, "new": True})[1]
        self.assertIsNone(body["context"]["session"]["id"])
        self.assertEqual([n["kind"] for n in self.notices(thread)], ["session"])
        self.assertEqual(self.bot_messages(thread), [])

    def test_bad_requests(self):
        thread = self.topic()
        self.assertEqual(self.app("POST", "/v1/session", {"thread": thread})[0], 400)
        self.assertEqual(self.app("POST", "/v1/session", {"thread": thread, "engine": "gpt"})[0], 400)
        self.assertEqual(self.app("POST", "/v1/session", {"thread": thread, "resume": "nope"})[0], 400)
        self.assertEqual(self.app("POST", "/v1/session", {"thread": 999999, "new": True})[0], 404)

    def test_a_change_during_a_turn_applies_when_it_ends(self):
        thread = self.topic()
        lock = self.core._lock_for(self.address(thread).key)
        lock.acquire()
        try:
            body = self.app("POST", "/v1/session", {"thread": thread, "effort": "high"})[1]
            self.assertTrue(body["pending"])
            self.assertEqual(self.notices(thread), [])
        finally:
            lock.release()
        self.assertTrue(wait(lambda: self.notices(thread)))
        self.assertEqual(self.app("GET", f"/v1/context?thread={thread}")[1]["effort"], "high")

    def test_telegram_typed_commands_still_send_messages(self):
        thread = self.topic()
        self.app("POST", "/v1/send", {"thread": thread, "text": "/high"})
        self.core.handle(self.inbound[-1], self.state)
        self.assertEqual(len(self.bot_messages(thread)), 1, "a typed command is answered as before")


class Usage(WithCore):
    def test_usage_is_structured_from_the_saved_reading(self):
        from herald import usage
        future = time.time() + 3600
        usage._save(self.con, "snapshot", "claude", {"engine": "claude", "sampled_at": time.time(), "windows": [
            {"key": "session", "label": "Current session", "used_percent": 12.0, "window_minutes": 300,
             "resets_at": future}]})
        usage._save(self.con, "status", "claude", {"ok": True, "checked_at": time.time()})
        status, body = self.app("GET", "/v1/usage?cached=1")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["engines"][0]["engine"], "claude")
        self.assertEqual(body["engines"][0]["windows"],
                         [{"name": "Current session", "used_pct": 12.0, "resets_at": future, "starts_at": future - 300 * 60}])
        months = [usage.window_start(datetime(2027, m, d, tzinfo=usage.config.tz()).timestamp()) for m, d in ((1, 1), (3, 31))]
        self.assertEqual(months, [datetime(y, m, d, tzinfo=usage.config.tz()).timestamp() for y, m, d in ((2026, 12, 1), (2027, 2, 28))],
                         "a monthly allowance starts a month before its reset")
        self.assertFalse(body["engines"][0]["stale"])


class Inbox(WithCore):
    def setUp(self):
        super().setUp()
        # What `herald cycle` sets for a scheduled run.
        patcher = mock.patch.dict(os.environ, {"HERALD_CYCLE": "dawn"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_whatever_reaches_the_updates_conversation_is_in_the_inbox(self):
        """Clients hide that conversation, so an alert left out of the inbox
        could be opened only from its notification (21 Dec 2026)."""
        from herald import notify
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HERALD_CYCLE", None)
            self.assertEqual(notify.tell("Usage check failed", "The layout changed."), "app")
            self.assertTrue(notify.ask_approval(7, "Post it?"))
        items = self.app("GET", "/v1/inbox")[1]["items"]
        self.assertEqual([(i["kind"], i["title"]) for i in items],
                         [("request", "Post it?"), ("notice", "Usage check failed")])

    def test_an_alert_is_titled_by_its_item_and_the_badge_counts_the_inbox_once(self):
        alerts = []
        self.store.on_alert = alerts.append
        from herald import notify
        notify.tell("Disk is full", "The server has 1 GB left.")
        self.assertEqual((alerts[-1]["title"], alerts[-1]["body"], alerts[-1]["badge"]),
                         ("Disk is full", "The server has 1 GB left.", 1))
        item = self.app("GET", "/v1/inbox")[1]["items"][0]
        self.app("PATCH", f"/v1/inbox/{item['id']}", {"state": "seen"})
        unread = self.store.db.execute("SELECT unread FROM topics WHERE thread=?", (self.store.updates_thread,))
        self.assertEqual(unread.fetchone()[0], 0, "seen in the inbox is read behind it")

    def test_backfill_files_what_was_left_out_in_order(self):
        thread = self.store.updates_thread
        def add(text, **kw):
            with mock.patch.object(self.store, "_belongs_in_inbox", return_value=False):
                return self.store.bot_send(thread, text_html=text, plain=text, markdown=text, **{"kind": "notice", **kw})
        add("old alert")
        self.store.bot_send(thread, text_html="digest", plain="digest", markdown="digest", kind="notice")
        add("Still real?", kind="request", buttons=[[{"text": "Yes", "callback_data": "x:1"}]])
        add("answered", kind="request")
        add("a turn's reply", kind="reply", turn="t1")
        self.assertEqual(self.store.inbox_backfill(), 3)
        self.assertEqual(self.store.inbox_backfill(), 0, "safe to repeat")
        items = self.app("GET", "/v1/inbox")[1]["items"]
        self.assertEqual([(i["title"], i["state"]) for i in items],
                         [("answered", "done"), ("Still real?", "new"), ("digest", "new"), ("old alert", "new")])
        page = self.app("GET", f"/v1/inbox?before={items[1]['id']}")[1]["items"]
        self.assertEqual([i["title"] for i in page], ["digest", "old alert"], "paged by date, not by id")

    def test_a_deleted_message_leaves_nothing_to_do(self):
        m = self.store.bot_send(self.store.updates_thread, text_html="x", plain="x", markdown="x", kind="notice")
        self.store.bot_delete(m["id"])
        self.assertEqual(self.app("GET", "/v1/inbox")[1]["items"][0]["state"], "done")

    def test_a_scheduled_runs_messages_form_the_inbox(self):
        from herald import notify
        q = self.stream(0)
        self.assertEqual(notify.tell("Morning digest", "Two things today."), "app")
        item = self.wait_for(q, "inbox")["item"]
        self.assertEqual((item["kind"], item["title"], item["state"]), ("notice", "Morning digest", "new"))
        self.assertIn("Two things today.", item["markdown"])
        # Still a message in the Updates topic for older clients.
        self.assertEqual(item["thread"], self.store.updates_thread)
        self.assertTrue(self.app("GET", f"/v1/messages?thread={item['thread']}")[1]["messages"])
        notify.tell("Scout", "One new opening.")
        status, body = self.app("GET", "/v1/inbox")
        self.assertEqual(status, 200)
        items = body["items"]
        self.assertEqual([i["title"] for i in items], ["Scout", "Morning digest"], "newest first")
        status, body = self.app("PATCH", f"/v1/inbox/{items[1]['id']}", {"state": "seen"})
        self.assertEqual((status, body["item"]["state"]), (200, "seen"))
        self.assertEqual(self.app("PATCH", f"/v1/inbox/{items[1]['id']}", {"state": "gone"})[0], 400)
        self.assertEqual(len(self.app("GET", f"/v1/inbox?before={items[0]['id']}")[1]["items"]), 1)

    def test_a_conversations_own_messages_and_pickers_stay_out(self):
        thread = self.topic()
        self.surface.send(self.address(thread), self.core.Outbound(markdown="a reply", kind="reply"))
        self.core.send_buttons(self.address(thread), "Choose your model:", [[("Opus", "model:x:0")]])
        self.assertEqual(self.app("GET", "/v1/inbox")[1]["items"], [])

    def test_unprompted_files(self):
        from herald import notify
        f = self.dir / "report.pdf"
        f.write_bytes(b"%PDF-1.4 x")
        self.assertTrue(notify.send_file(f, caption="Weekly report", live=False))
        item = self.app("GET", "/v1/inbox")[1]["items"][0]
        self.assertEqual((item["kind"], item["title"]), ("file", "report.pdf"))
        self.assertEqual(item["files"][0]["name"], "report.pdf")
        events = self.app("GET", f"/v1/events?thread={item['thread']}")[1]["events"]
        self.assertEqual([(e["event"], e["data"]["action"]) for e in events if e["event"] == "files"],
                         [("files", "sent")])

    def test_written_while_the_daemon_was_down(self):
        from herald.surfaces import Address, Outbound
        from herald.surfaces.app import AppSurface
        other = AppSurface(root=self.dir)
        # No control socket: the daemon is "down" for this sender.
        (self.dir / "control.sock").unlink()
        other.send(Address("app", self.store.chat_id, self.store.updates_thread),
                   Outbound(markdown="**Alert**\n\nDisk is full", kind="notice", extra={"inbox": "updates"}))
        self.store.announce_pending()
        items = self.app("GET", "/v1/inbox")[1]["items"]
        self.assertEqual([i["title"] for i in items], ["Alert"])


class Queue(WithCore):
    def test_queued_sends_wait_for_the_turn_and_can_be_removed(self):
        thread = self.topic()
        status, body = self.app("POST", "/v1/send", {"thread": thread, "text": "now", "queue": True})
        self.assertEqual(status, 200)
        self.assertIn("message", body, "nothing running: sent at once")
        handed = len(self.inbound)
        key = self.address(thread).key
        lock = self.core._lock_for(key)
        lock.acquire()
        try:
            first = self.app("POST", "/v1/send", {"thread": thread, "text": "later", "queue": True})[1]["queued"]
            second = self.app("POST", "/v1/send", {"thread": thread, "text": "drop me", "queue": True})[1]["queued"]
            ctx = self.app("GET", f"/v1/context?thread={thread}")[1]
            self.assertEqual([i["text"] for i in ctx["queued"]], ["later", "drop me"])
            self.assertEqual(self.app("DELETE", f"/v1/queue/{second['id']}")[0], 200)
            self.assertEqual(self.app("DELETE", f"/v1/queue/{second['id']}")[0], 404)
            time.sleep(1.2)
            self.assertEqual(len(self.inbound), handed, "held while the turn runs")
        finally:
            lock.release()
        self.assertTrue(wait(lambda: len(self.inbound) > handed))
        self.assertEqual(self.inbound[-1].text, "later")
        self.assertEqual(self.store.queued(thread), [])
        self.assertTrue(first["id"])


if __name__ == "__main__":
    unittest.main()
