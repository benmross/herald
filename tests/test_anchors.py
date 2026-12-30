"""Five-hour window planning, on synthetic history, without calling a model."""
import datetime as dt
import pathlib
import sqlite3
import sys
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
from herald import anchors, think, claude_accounts  # noqa: E402

TZ = ZoneInfo("America/New_York")
NOW = dt.datetime(2026, 10, 30, 12, 2, tzinfo=TZ)


def run(day, hour, minute=0, engine="claude", interactive=True):
    when = dt.datetime(2026, 10, 1, hour, minute, tzinfo=TZ) + dt.timedelta(days=day)
    return {"when": when, "engine": engine, "interactive": interactive,
            "minute": hour * 60 + minute}


def month(days=14):
    rows = []
    for day in range(days):
        rows += [run(day, 11, 10), run(day, 15), run(day, 23)]
        rows.append(run(day, 6, 30, interactive=False))      # the morning digest
        rows.append(run(day, 8, 15, interactive=False))
    return rows


class Plan(unittest.TestCase):
    def test_usual_start_is_the_median_first_use_past_a_late_night(self):
        rows = month() + [run(1, 1, 30)]     # 1:30 AM belongs to the night before
        self.assertEqual(anchors.usual_start(rows), (660, 14))

    def test_too_little_history_plans_nothing(self):
        self.assertIsNone(anchors.build(month(3), ("claude", "codex"), "claude"))

    def test_the_gap_avoids_scheduled_runs_and_the_providers_are_offset(self):
        plan = anchors.build(month(), ("claude", "codex"), "claude")
        first = plan["anchors"]["claude"]
        self.assertEqual(len(first), 4)
        gap = (first[0] + 1200) % 1440
        for minute in (390, 495, 670, 900, 1380):
            self.assertFalse(anchors._in(minute, gap, 240), minute)
        self.assertEqual(sorted((a + 150) % 1440 for a in first), sorted(plan["anchors"]["codex"]))

    def test_one_provider_plans_alone(self):
        plan = anchors.build(month(), ("claude",), "claude")
        self.assertEqual(list(plan["anchors"]), ["claude"])


class Windows(unittest.TestCase):
    def test_idle_is_read_per_provider(self):
        at = 1000.0
        self.assertTrue(anchors.idle("claude", {"resets_at": None, "used_percent": 0}, at))
        self.assertFalse(anchors.idle("claude", {"resets_at": at + 17990, "used_percent": 0}, at))
        self.assertTrue(anchors.idle("codex", {"resets_at": at + 18000, "used_percent": 0}, at))
        self.assertFalse(anchors.idle("codex", {"resets_at": at + 16000, "used_percent": 0}, at))
        self.assertFalse(anchors.idle("codex", {"resets_at": at + 18000, "used_percent": 1}, at))

    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        self.con.row_factory = sqlite3.Row
        self.con.execute("CREATE TABLE runs (ts TEXT, label TEXT, engine TEXT)")
        self.con.execute("INSERT INTO runs VALUES (?,?,?)",
                         ((NOW - dt.timedelta(days=1)).isoformat(), "telegram", "claude"))
        self.con.execute("CREATE TABLE facts (source, kind, external_id, data)")
        self.plan = {"start": 660, "days": 14, "anchors": {"claude": [720], "codex": [570]}}
        self.snap = {"sampled_at": 1.0, "windows": [
            {"key": "session", "window_minutes": 300, "resets_at": None, "used_percent": 0},
            {"key": "week", "window_minutes": 10080, "resets_at": 9, "used_percent": 10}]}

    def _maintain(self, snap=None, now=NOW, ok=True):
        result = think.Result(ok=ok, error=None if ok else "no")
        with mock.patch.object(anchors, "_ping", return_value=result) as ping, \
                mock.patch.object(anchors.db, "put_fact", self._put), \
                mock.patch.object(anchors.config, "get", lambda _k, d=None: d):
            count = anchors.maintain(self.con, {"claude": snap or self.snap}, self.plan, now)
        return count, ping

    def _put(self, con, source, kind, external_id, ts, data):
        import json
        con.execute("INSERT INTO facts VALUES (?,?,?,?)", (source, kind, external_id, json.dumps(data)))

    def test_an_idle_window_opens_once_per_anchor(self):
        self.assertEqual(self._maintain()[0], 1)
        self.assertEqual(self._maintain()[0], 0)

    def test_a_running_window_or_no_anchor_spends_nothing(self):
        busy = {**self.snap, "windows": [{**self.snap["windows"][0], "resets_at": 99,
                                          "used_percent": 5}, self.snap["windows"][1]]}
        self.assertFalse(self._maintain(busy)[1].called)
        self.assertFalse(self._maintain(now=NOW + dt.timedelta(hours=3))[1].called)

    def test_a_weekly_quota_near_its_limit_is_left_alone(self):
        full = {**self.snap, "windows": [self.snap["windows"][0],
                                         {**self.snap["windows"][1], "used_percent": 95}]}
        self.assertFalse(self._maintain(full)[1].called)

    def test_nobody_using_herald_means_no_calls(self):
        self.assertFalse(self._maintain(now=NOW + dt.timedelta(days=9))[1].called)


class AccountWindows(Windows):
    def setUp(self):
        super().setUp()
        self.schedules = {"first@example.com": "claude", "second@example.com": "codex"}
        self.rows = [self.account(email) for email in self.schedules]

    def account(self, email):
        return {"email": email, "usageStatus": "ok", "usageAgeSeconds": 1,
                "plan": {"label": "Pro", "expired": False},
                "usage": {"fiveHour": {"pct": 0, "resetsAt": None},
                          "sevenDay": {"pct": 10, "resetsAt": "2099-01-07T12:00:00Z"}}}

    def maintain_accounts(self, now=NOW, enabled=True, error=None, snapshots=None):
        def settings(key, default=None):
            return self.schedules if key == "usage.anchors.claude_accounts" else default
        with mock.patch.object(anchors.config, "get", side_effect=settings), \
             mock.patch.object(anchors.config, "enabled_engines", return_value=("claude", "codex")), \
             mock.patch.object(claude_accounts, "enabled", return_value=enabled), \
             mock.patch.object(claude_accounts, "accounts", return_value=self.rows, side_effect=error), \
             mock.patch.object(anchors, "_ping", return_value=think.Result(ok=True)) as ping, \
             mock.patch.object(anchors.db, "put_fact", self._put):
            count = anchors.maintain(self.con, snapshots if snapshots is not None else
                                     {"claude": self.snap, "codex": self.snap}, self.plan, now)
        return count, ping

    def test_account_uses_codex_schedule_and_deduplicates_independently(self):
        now = NOW.replace(hour=9, minute=32)  # Codex target 9:30 AM, Claude noon.
        count, ping = self.maintain_accounts(now)
        self.assertEqual(count, 2)
        self.assertEqual(ping.call_args_list, [mock.call("codex"),
                         mock.call("claude", account="second@example.com")])
        self.assertEqual(self.maintain_accounts(now)[0], 0)
        count, ping = self.maintain_accounts()  # Only first account is due now.
        self.assertEqual(count, 1)
        ping.assert_called_once_with("claude", account="first@example.com")

    def test_account_schedule_survives_a_failed_default_usage_probe(self):
        count, ping = self.maintain_accounts(NOW.replace(hour=9, minute=32), snapshots={})
        self.assertEqual(count, 1)
        ping.assert_called_once_with("claude", account="second@example.com")

    def test_busy_weekly_full_stale_disabled_and_ambiguous_accounts_are_skipped(self):
        cases = [
            {"usage": {"fiveHour": {"pct": 10, "resetsAt": "2099-01-01T12:00:00Z"},
                       "sevenDay": {"pct": 10, "resetsAt": "2099-01-07T12:00:00Z"}}},
            {"usage": {"fiveHour": {"pct": 0, "resetsAt": None},
                       "sevenDay": {"pct": 95, "resetsAt": "2099-01-07T12:00:00Z"}}},
            {"usageAgeSeconds": 901}, {"disabled": True},
            {"plan": {"label": "Pro", "expired": True}},
        ]
        for change in cases:
            with self.subTest(change=change):
                self.rows[0] = {**self.account("first@example.com"), **change}
                self.assertEqual(self.maintain_accounts()[0], 0)
        self.rows = []
        self.assertEqual(self.maintain_accounts()[0], 0)
        self.rows = [self.account("first@example.com")] * 2
        self.assertEqual(self.maintain_accounts()[0], 0)

    def test_account_errors_or_disabled_routing_never_ping_default(self):
        self.assertEqual(self.maintain_accounts(enabled=False)[0], 0)
        self.assertEqual(self.maintain_accounts(error=claude_accounts.AccountError("unavailable"))[0], 0)

    def test_lean_ping_targets_same_account_even_on_model_fallback(self):
        with mock.patch.object(anchors.think, "think", side_effect=[think.Result(ok=False), think.Result(ok=True)]) as call:
            self.assertTrue(anchors._ping("claude", account="second@example.com").ok)
        self.assertEqual(len(call.call_args_list), 2)
        for invocation in call.call_args_list:
            self.assertEqual(invocation.kwargs["claude_account"], "second@example.com")
            self.assertTrue(invocation.kwargs["lean"])


class Consent(unittest.TestCase):
    """Off for a new install; an install that had it by default keeps it."""

    def migrate(self, saved):
        import importlib.util
        import json
        import pathlib
        import tempfile
        root = pathlib.Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location("m0022", root / "migrations/0022_keep_usage_anchors.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "config.json"
            path.write_text(json.dumps(saved))
            with mock.patch.object(module.config, "CONFIG_PATH", path), mock.patch.object(module.config, "reload"):
                module.apply(None)
                module.apply(None)
            return json.loads(path.read_text())

    def test_a_new_install_is_not_asked_to_spend_anything(self):
        import json
        import pathlib
        shipped = json.loads((pathlib.Path(__file__).resolve().parents[1] / "config/defaults.json").read_text())
        self.assertIs(shipped["usage"]["anchors"]["enabled"], False)

    def test_an_older_install_keeps_what_it_had(self):
        self.assertIs(self.migrate({"usage": {"anchors": {"min_days": 3}}})["usage"]["anchors"]["enabled"], True)
        self.assertIs(self.migrate({"usage": {"anchors": {"enabled": False}}})["usage"]["anchors"]["enabled"], False)


if __name__ == "__main__":
    unittest.main()
