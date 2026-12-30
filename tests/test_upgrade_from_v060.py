"""A Telegram-only install updating from v0.6.0 keeps working with no action.

v0.6.0 was the last release before surfaces: its bridge spoke the Bot API
directly, queued completed replies in `telegram_outbox` as raw Bot API calls,
logged to `telegram_log` without a surface column, and kept its topics in the
`telegram` collector_state row. This builds such a home in a temporary
directory (config without any `surfaces` key and with its own
`safety.secret_paths`, secrets with a bot, a facts.db of the v0.6.0 shape with
queued replies, a log and bridge state), runs the update's migrations, and
starts the conversation core on a Telegram surface whose Bot API is a
recorder. Nothing reaches Telegram or the network, and the live install is
never read: every path points into the temporary home.
"""
from __future__ import annotations

import contextlib
import json
import pathlib
import re
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))

import surface_harness as harness  # noqa: E402
from herald import claude_accounts, codex_accounts, config, db, migrations, outbox, safety, surfaces, think  # noqa: E402

CHAT, OWNER, UPDATES, TOPIC = -1009876543210, 4242, 9, 57
KEY = f"{CHAT}:{TOPIC}"
V060_MIGRATIONS = [f"{n:04d}" for n in range(1, 14)]


def v060_schema() -> str:
    """facts.db as v0.6.0 created it: today's schema without what came after."""
    schema = db.SCHEMA
    for table in ("outbox", "native_tools", "approval_waits"):
        schema = re.sub(rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\n\);\n", "", schema, flags=re.S)
        schema = re.sub(rf"CREATE INDEX IF NOT EXISTS \w+ ON {table} \([^)]*\);\n", "", schema)
    schema = schema.replace(",\n    surface TEXT NOT NULL DEFAULT 'telegram'\n", "\n")
    schema = schema.replace(",\n    waiter TEXT\n", "\n")
    assert "CREATE TABLE IF NOT EXISTS outbox" not in schema and "surface TEXT" not in schema
    return schema


def build_home(home: pathlib.Path) -> None:
    (home / "ledger").mkdir(parents=True)
    (home / "config.json").write_text(json.dumps({
        "name": "Test", "timezone": "America/New_York",
        "engines": {"default_engine": "claude", "enabled": ["claude"]},
        "telegram": {"narration": "messages"},
        # Their own list, which replaces the shipped one (and predates the app).
        "safety": {"secret_paths": ["~/.ssh", "$HERALD_HOME/secrets.json"]}}))
    (home / "secrets.json").write_text(json.dumps({"telegram": {
        "bot_token": "123456:not-a-real-token", "chat_id": CHAT, "user_id": OWNER,
        "updates_thread_id": UPDATES}}))
    con = sqlite3.connect(home / "ledger" / "facts.db")
    con.executescript(v060_schema())
    con.executescript(migrations.TABLE)
    for name, _ in migrations.all_migrations():
        if name[:4] in V060_MIGRATIONS:
            con.execute("INSERT INTO applied_migrations VALUES (?, ?, ?)", (name, "2026-11-30T00:00:00", ""))
    reply = {"chat_id": CHAT, "message_thread_id": TOPIC, "text": "<b>Queued</b> reply", "parse_mode": "HTML"}
    con.execute("INSERT INTO telegram_outbox (created_at, method, params, fallback, session_id, dedupe_key) "
                "VALUES (?,?,?,?,?,?)", ("2026-11-30T10:00:00", "sendMessage", json.dumps(reply),
                                         "Queued reply", "sess-old", "k1"))
    con.execute("INSERT INTO telegram_outbox (created_at, method, params, state, last_error) VALUES (?,?,?,?,?)",
                ("2026-11-30T09:00:00", "sendMessage", json.dumps({**reply, "text": "rejected"}), "failed", "400"))
    con.execute("INSERT INTO telegram_log (ts, direction, method, chat_id, thread_id, message_id, ok, text) "
                "VALUES (?,?,?,?,?,?,?,?)", ("2026-11-30T09:59:00", "out", "sendMessage", CHAT, TOPIC, 300, 1, "hi"))
    state = {"offset": 777, "provider_choices_version": 1, "threads": {KEY: {
        "session_id": "sess-old", "turns": 3, "last_ts": time.time() - 60, "model": "opus", "engine": "claude",
        "pinned": True, "topic_name": "Coursework"}}}
    con.execute("INSERT INTO collector_state (collector, last_run, last_ok, cursor) VALUES (?,?,?,?)",
                ("telegram", "2026-11-30T10:00:00", "2026-11-30T10:00:00", json.dumps(state)))
    con.commit()
    con.close()


class Upgrade(unittest.TestCase):
    def setUp(self):
        harness.guard_network(self)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home = pathlib.Path(d.name)
        build_home(self.home)
        ledger = self.home / "ledger"
        paths = {"HOME": self.home, "CONFIG_PATH": self.home / "config.json",
                 "SECRETS_PATH": self.home / "secrets.json", "LEDGER": ledger,
                 "IDENTITY": ledger / "identity", "STATE": ledger / "state", "JOURNAL": ledger / "journal",
                 "RAW": ledger / "raw", "DB_PATH": ledger / "facts.db", "EXTENSIONS": self.home / "extensions"}
        for name, value in paths.items():
            p = mock.patch.object(config, name, value)
            p.start()
            self.addCleanup(p.stop)
        for name in ("_cache", "_secrets"):
            p = mock.patch.object(config, name, None)
            p.start()
            self.addCleanup(p.stop)

    def migrate(self):
        return dict(migrations.run_pending())

    def test_defaults_keep_telegram_the_only_and_primary_surface(self):
        config.reload()
        self.assertEqual(surfaces.enabled(), ["telegram"])
        self.assertEqual(surfaces.primary(), "telegram")
        self.assertIsNone(surfaces.resolves("telegram"), "herald check: the surface loads")
        self.assertIsNone(surfaces.get("telegram").ready())
        from herald.surfaces import lifeline
        self.assertFalse(lifeline.wanted(surfaces.enabled()), "no lifeline while Telegram runs")
        from herald.surfaces import manage
        rows = {r["name"]: r for r in manage.status()["surfaces"]}
        self.assertTrue(rows["telegram"]["enabled"] and rows["telegram"]["primary"])
        self.assertFalse(rows["app"]["enabled"])

    def test_migrations_move_queued_replies_and_label_the_log(self):
        notes = self.migrate()
        self.assertEqual(sorted(n[:4] for n in notes), ["0014", "0015", "0016", "0017", "0018", "0019", "0020", "0021", "0022"])
        self.assertIn("0020_run_context_window", notes)
        self.assertIn("2 queued Telegram replies moved", notes["0015_surface_outbox_and_log"])
        with db.session() as con:
            self.assertIn("context_window", {r[1] for r in con.execute("PRAGMA table_info(runs)")})
            self.assertEqual(con.execute("SELECT count(*) FROM agent_jobs").fetchone()[0], 0)
            jobs = con.execute("SELECT surface, op, topic, state, payload FROM outbox ORDER BY id").fetchall()
            old = [r[0] for r in con.execute("SELECT state FROM telegram_outbox ORDER BY id")]
            log = con.execute("SELECT surface FROM telegram_log").fetchall()
        self.assertEqual([(j[0], j[1], j[2], j[3]) for j in jobs],
                         [("telegram", "bot", KEY, "pending"), ("telegram", "bot", KEY, "failed")])
        self.assertEqual(old, ["migrated", "migrated"], "the originals are kept")
        self.assertEqual([r[0] for r in log], ["telegram"])
        self.assertEqual(self.migrate(), {}, "nothing left to run")
        self.assertEqual(migrations.pending(), [])

    def test_the_daemon_applies_the_outbox_migration_itself(self):
        from herald.conversation import daemon
        done = daemon.adopt_migrations()
        self.assertEqual([d.split(":")[0] for d in done], ["0015_surface_outbox_and_log", "0016_agent_jobs", "0017_agent_peers", "0018_worker_admission", "0019_agent_instructions", "0020_run_context_window", "0021_priority"])
        self.assertEqual([n for n, _ in migrations.pending()], ["0014_durable_approval_answers", "0022_keep_usage_anchors"],
                         "only the migrations it needs; herald update runs the rest")

    def test_their_own_secret_paths_still_protect_the_app_surface(self):
        settings = safety.load(str(config.ROOT), str(self.home))
        home = pathlib.Path.home()
        self.assertIn(str(home / ".local/share/herald/apple-chat/chat.db"), settings.secret_paths)
        self.assertIn(str(self.home / "run/apple-chat"), settings.secret_paths)
        self.assertIn(str(self.home / "secrets.json"), settings.secret_paths, "their own entries stay")

    def test_tgoutbox_still_imports_and_delivers(self):
        self.migrate()
        surface = surfaces.register(harness.RecordingTelegram())
        from herald import tgoutbox
        job = tgoutbox.enqueue("sendMessage", {"chat_id": CHAT, "text": "from an extension"})
        with self.assertRaises(ValueError):
            tgoutbox.enqueue("sendPhoto", {"chat_id": CHAT})
        # The migrated reply goes first: order within a conversation is kept.
        tgoutbox.retry()
        self.assertEqual(tgoutbox.deliver(job), None, "already delivered by retry")
        self.assertEqual([p["text"] for p in surface.bot.of("sendMessage")],
                         ["<b>Queued</b> reply", "from an extension"])

    def test_services_still_want_the_daemon(self):
        from setup import services
        if services.platform_name() != "systemd":
            self.skipTest("systemd units only")
        config.reload()
        self.assertIn("herald-telegram.service", services.wanted_units(True))
        self.assertNotIn("herald-telegram.service", services.wanted_units(False))
        config.set_users({"surfaces.enabled": ["app"]})
        self.assertIn("herald-telegram.service", services.wanted_units(False),
                      "an app-only install still needs the surfaces daemon")

    def test_the_core_delivers_the_queued_reply_and_continues_the_topic(self):
        self.migrate()
        config.reload()
        surface = surfaces.register(harness.RecordingTelegram())
        from herald.conversation import core
        state = core.load_state()
        self.assertEqual(state["offset"], 777)
        self.assertEqual(state["threads"][KEY]["session_id"], "sess-old")
        harness.reset_core(self, state)
        core._running[:] = [surface]

        # The daemon's retry loop: the reply queued by v0.6.0 goes out as it was.
        outbox.retry(names=["telegram"])
        sent = surface.bot.of("sendMessage")
        self.assertEqual(sent, [{"chat_id": CHAT, "message_thread_id": TOPIC, "text": "<b>Queued</b> reply",
                                 "parse_mode": "HTML"}])
        with db.session() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM outbox WHERE state='pending'").fetchone()[0], 0)
            mid = con.execute("SELECT session_id FROM telegram_messages WHERE chat_id=?", (CHAT,)).fetchone()
        self.assertEqual(mid[0], "sess-old", "the delivered reply still resumes its session")

        calls = []

        def think_(prompt, **kw):
            calls.append(kw)
            kw["on_progress"](think.Progress("tool", "Read: notes.md", tool="c1"))
            kw["on_progress"](think.Progress("tool_done", "ok", tool="c1"))
            return types.SimpleNamespace(ok=True, cancelled=False, rate_limited=False, text="All set.",
                                         session_id="sess-old", cost_usd=0.01, error=None, model="opus",
                                         context_tokens=1000, context_window=200000)
        for p in (mock.patch.object(think, "think", think_),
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
        surface.bot.clear()
        update = {"update_id": 778, "message": {
            "message_id": 310, "message_thread_id": TOPIC, "is_topic_message": True, "date": int(time.time()),
            "from": {"id": OWNER, "is_bot": False, "first_name": "T"},
            "chat": {"id": CHAT, "type": "supergroup", "is_forum": True}, "text": "anything due?"}}
        inbound = surface.to_inbound(update)
        self.assertEqual(inbound.key, KEY, "the same key as before surfaces")
        self.assertTrue(core._journal_receive(inbound))
        core.handle(inbound, state)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["resume"], "sess-old", "the topic's session continues")
        self.assertEqual(calls[0]["model"], "opus")
        replies = [p for p in surface.bot.of("sendMessage") if "All set." in p.get("text", "")]
        self.assertEqual(len(replies), 1)
        self.assertEqual((replies[0]["chat_id"], replies[0]["message_thread_id"]), (CHAT, TOPIC))
        self.assertNotIn("app", surfaces._instances, "the app surface was never involved")
        self.assertEqual(state["threads"][KEY]["turns"], 4)


if __name__ == "__main__":
    unittest.main()
