"""Which login a worker takes, and going on elsewhere when one is used up."""
import copy
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace as Args
from unittest import mock

import test_managed_agents
from test_claude_accounts import account
from herald import agents, capacity, claude_accounts as ca, codex_accounts, pace, think, transcripts
from herald.conversation import workers


class Fixture(test_managed_agents.Managed):
    def setUp(self):
        super().setUp()
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # The morning of 24 December: one login half used, its window soon over; one just come back.
        self.rows_ = [account(1, 55, active=True), account(2, 0)]
        self.reset(self.rows_[0], 1800)
        self.reset(self.rows_[1], 18000)
        for p in (mock.patch.object(ca, "enabled", return_value=True),
                  mock.patch.object(ca, "accounts", side_effect=lambda **kw: copy.deepcopy(self.rows_)),
                  mock.patch.object(ca.config, "RAW", self.tmp)):
            p.start()
            self.addCleanup(p.stop)
        capacity._busy.clear()
        capacity._taken.clear()
        pace._learnt.clear()

    @staticmethod
    def reset(row, seconds):
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + seconds))
        row["usage"]["fiveHour"]["resetsAt"] = at

    def start(self, **kw):
        args = dict(engine="claude", model="exact", effort="high", name="w", key=None, cwd=str(self.tmp), write=True,
                    brief="bake the cave", brief_file=None)
        return agents.start(self.ctx, Args(**{**args, **kw}))

    def run_next(self, result):
        seen = {}

        def engine(prompt, **kw):
            seen.update(kw, prompt=prompt)
            if ca.binding("old-session") and not kw["resume"]:
                return result  # a new session, whose name does not matter here
            # think.py ties a session to its login before anything else happens.
            ca.bind(kw["resume"] or "old-session", next(r for r in self.rows_ if r["email"] == kw["claude_account_preference"]["email"]))
            kw["on_progress"](think.Progress("session", "old-session"))
            return result
        with mock.patch.object(think, "think", engine):
            workers.run(workers.claim(self.con, 1))
        return seen


for name in [n for n in dir(test_managed_agents.Managed) if n.startswith("test_")]:
    setattr(Fixture, name, None)


class Choosing(Fixture):
    def took(self, **kw):
        self.start(**kw)
        return self.run_next(think.Result(ok=True, text="ok"))["claude_account_preference"]["email"]

    def test_long_work_takes_room_and_short_work_what_expires(self):
        self.assertEqual(self.took(name="short"), self.rows_[0]["email"])
        self.assertEqual(self.took(name="long", long=True), self.rows_[1]["email"])

    def test_long_work_minds_the_week_too(self):
        self.rows_[1]["usage"]["sevenDay"]["pct"] = 97
        self.assertEqual(self.took(long=True), self.rows_[0]["email"])

    def test_two_long_ones_do_not_share_while_another_is_nearly_as_free(self):
        self.rows_[0]["usage"]["fiveHour"]["pct"] = 10
        with capacity.allocate("claude", "exact", long=True) as a, capacity.allocate("claude", "exact", long=True) as b:
            self.assertNotEqual(a, b)

    def test_main_turn_counts_once(self):
        row = self.rows_[0]
        with capacity.chat_load(row, self.ctx), capacity.chat_load(row, dict(worker="w")):
            self.assertEqual(capacity.share(row), 2)
        self.assertEqual(capacity.share(row), 1)

    def test_a_writer_does_not_go_where_it_would_stop_in_the_middle(self):
        # 26 December: the small plan's window was about to reset, so it looked like the bargain.
        big, small = self.rows_
        big["plan"] = {"label": "Max 5x", "tier": "default_claude_max_5x", "expired": False}
        small["plan"] = {"label": "Pro", "tier": "pro", "expired": False}
        big["usage"]["fiveHour"]["pct"], small["usage"]["fiveHour"]["pct"] = 60, 95
        self.reset(small, 600)
        self.reset(big, 9000)
        builder = pace.Demand(130_000, 5_000_000)
        self.assertLess(capacity.left(small, builder), capacity.wanted(small, builder))
        self.assertEqual(self.took(name="builder"), big["email"])
        # With enough left for the minutes until its reset it is the bargain it looks like.
        small["usage"]["fiveHour"]["pct"] = 70
        self.assertEqual(self.took(name="second"), small["email"])
        small["usage"]["fiveHour"]["pct"] = 10
        self.reset(small, 17000)
        with capacity.allocate("claude", "exact", login="2", need=builder), capacity.allocate("claude", "exact", login="2", need=builder):
            self.assertEqual(self.took(name="third"), big["email"])
        self.assertEqual(round(capacity.left(small)), 90 * pace.PER_PERCENT["claude"])

    def test_a_limit_puts_the_way_on_first(self):
        self.start(name="long report")
        self.run_next(think.Result(ok=False, rate_limited=True, error="limit", text="word " * 3000, session_id="old-session"))
        self.assertIn("herald agent move", workers.reports(self.rows()))

    def test_a_named_login(self):
        self.assertEqual(self.took(name="a", login="1", long=True), self.rows_[0]["email"])
        for bad in (dict(login="nobody"), dict(login="1", engine="kiro"), dict(login="1", engine="auto", model=None, effort=None)):
            with self.assertRaises((ValueError, RuntimeError)):
                self.start(name="b", **bad)

    def test_codex_too(self):
        now = time.time()
        rows = [dict(name=n, home=n, email=n, number=i, plan="plus", sampled_at=now, windows=[
            dict(used_percent=p, resets_at=now + s, window_minutes=300)]) for i, (n, p, s) in
            enumerate([("soon", 55, 600), ("fresh", 0, 18000)], 1)]
        with mock.patch.object(codex_accounts, "enabled", return_value=True), \
                mock.patch.object(codex_accounts, "configured", return_value=rows), \
                mock.patch.object(codex_accounts, "accounts", return_value=rows):
            self.assertEqual(codex_accounts.select()["name"], "soon")
            self.assertEqual(codex_accounts.select(long=True)["name"], "fresh")
            with capacity.allocate("codex", None, login="soon", long=True) as options:
                self.assertEqual(options["codex_account_preference"]["name"], "soon")


class Moving(Fixture):
    def setUp(self):
        super().setUp()
        self.git("init", "-q", "-b", "cave")
        (self.tmp / "cave.txt").write_text("walls\n")
        self.git("add", "cave.txt")
        self.git("commit", "-qm", "Before anyone came", "--date=2020-01-01", GIT_COMMITTER_DATE="2020-01-01T00:00:00")
        (self.tmp / "roof.txt").write_text("half\n")
        self.transcript = self.tmp / "old-session.jsonl"
        self.transcript.write_text("\n".join(json.dumps(d) for d in (
            {"type": "user", "message": {"content": "bake"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "The walls are in. Next the roof."},
             {"type": "tool_use", "name": "Write", "input": {"file_path": "/x/roof.txt", "content": "PRIVATE BODY"}}]}})))
        find = mock.patch.object(transcripts, "find", lambda s: self.transcript if s == "old-session" else None)
        find.start()
        self.addCleanup(find.stop)

    def git(self, *words, **env):
        subprocess.run(["git", "-C", str(self.tmp), "-c", "user.name=t", "-c", "user.email=t@t", *words],
                       check=True, capture_output=True, env={**os.environ, **env})

    def stopped(self):
        """A long worker on login 2 that a follow-up reached and a limit stopped."""
        self.start(login="2")
        self.run_next(think.Result(ok=True, text="walls done", session_id="old-session"))
        self.git("commit", "-q", "--allow-empty", "-m", "Dig the walls")
        agents.operate(self.ctx, Args(operation="followup", id=self.rows()[0]["id"], message="make the roof round", key=None))
        self.run_next(think.Result(ok=False, rate_limited=True, error="You've hit your 5-hour limit", session_id="old-session"))
        return self.rows()[-1]

    def test_full_owner_is_detected_before_launch(self):
        old = self.stopped()
        self.rows_[1]["usage"]["fiveHour"]["pct"] = 100
        agents.operate(self.ctx, Args(operation="resume", id=old["id"], message=None, key=None))
        self.assertFalse(self.run_next(think.Result(ok=True)))
        self.assertEqual(self.rows()[-1]["state"], "quota")
        self.assertIn("agent move", self.rows()[-1]["report"])

    def test_the_report_names_the_step_and_the_step_goes_on(self):
        old = self.stopped()
        self.assertEqual(old["state"], "quota")
        self.assertIn(f"herald agent move {old['id']}", old["report"])
        new = agents.move(self.ctx, Args(id=old["id"], login=None))
        self.assertEqual(new["task_id"], self.rows()[0]["id"])
        self.assertEqual((new["login"], new["session"], new["state"]), (self.rows_[0]["email"], None, "queued"))
        for field in ("engine", "model", "effort", "cwd", "writable", "device"):
            self.assertEqual(new[field], old[field])
        brief = new["brief"]
        for part in ("bake the cave", "make the roof round", "walls done", "Next the roof", "/x/roof.txt",
                     "Branch cave", "Dig the walls", "?? roof.txt", "do not carry over"):
            self.assertIn(part, brief)
        self.assertNotIn("PRIVATE BODY", brief)
        self.assertNotIn("Before anyone came", brief)
        self.assertEqual(agents.move(self.ctx, Args(id=old["id"], login=None))["id"], new["id"], "one step, once")
        seen = self.run_next(think.Result(ok=True, text="roofed"))
        self.assertEqual((seen["resume"], seen["claude_account_preference"]["email"]), (None, self.rows_[0]["email"]))

    def test_with_no_other_room_it_says_so_and_stays(self):
        self.rows_[0]["usage"]["fiveHour"]["pct"] = 100
        old = self.stopped()
        self.assertNotIn("herald agent move", old["report"])
        self.assertIn("No other claude login", old["report"])
        with self.assertRaisesRegex(ValueError, "No other"):
            agents.move(self.ctx, Args(id=old["id"], login=None))
        self.assertEqual(len(self.rows()), 2)

    def test_what_cannot_move(self):
        old = self.stopped()
        with self.assertRaisesRegex(ValueError, "it stopped on"):
            agents.move(self.ctx, Args(id=old["id"], login="2"))
        first = self.rows()[0]
        with self.assertRaisesRegex(ValueError, "unfinished"):
            agents.move(self.ctx, Args(id=first["id"], login=None))
        with self.assertRaisesRegex(ValueError, "Unknown"):
            agents.move(dict(self.ctx, generation="new"), Args(id=old["id"], login=None))


if __name__ == "__main__":
    unittest.main()
