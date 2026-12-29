"""Real conversation lifecycle with deterministic engine boundaries and no network."""
import json
from types import SimpleNamespace as Args
from unittest import mock

import surface_harness as harness
from test_surfaces_e2e import Fixture, KEY, ADDRESS
from herald import agents, capacity, config, think
from herald.conversation import core, workers


class Managed(Fixture):
    def setUp(self):
        super().setUp()
        for patch in (mock.patch.object(workers.activity, "pending_restart", return_value=None),
                      mock.patch.object(workers.admission, "pressure", return_value=False),
                      mock.patch.object(workers.devices, "refresh_projects")):
            patch.start()
            self.addCleanup(patch.stop)
        engines = mock.patch.object(config, "enabled_engines", return_value=["claude", "kiro", "codex"])
        engines.start()
        self.addCleanup(engines.stop)
        catalog = mock.patch.object(think, "available_models", return_value=[dict(model="exact", efforts=["high"])])
        catalog.start()
        self.addCleanup(catalog.stop)
        self.ts = core.thread_state(self.state, KEY)
        self.ts.update(agent_generation="g", engine="codex", session_id="original")
        self.ctx = dict(topic=KEY, generation="g", address=ADDRESS.to_dict(), turn="t")

    def launch(self, name="review", engine="claude", write=False, ctx=None, **kw):
        args = Args(engine=engine, model="exact", effort="high", name=name, key=None, cwd=".",
                    write=write, brief="review changes", brief_file=None, **kw)
        return agents.start(ctx or self.ctx, args)

    def rows(self):
        return [dict(r) for r in self.con.execute("SELECT * FROM agent_jobs")]

    def test_followup_after_overflow_keeps_assignment_and_latest_request(self):
        first = self.launch()["id"]
        with mock.patch.object(think, "think", return_value=think.Result(
                ok=False, error="Prompt is too long", session_id="full")):
            workers.run(workers.claim(self.con, 1))
        core.db.record_run(self.con, label="agent:" + first, engine="claude",
                           session_id="full", error="Prompt is too long")
        args = Args(operation="followup", id=first, message="check the rollback", key=None)
        agents.operate(self.ctx, args)
        workers.run(workers.claim(self.con, 1))
        self.assertIsNone(self.thinks[0]["resume"])
        self.assertIn("review changes", self.thinks[0]["prompt"])
        self.assertIn("check the rollback", self.thinks[0]["prompt"])
        self.assertEqual(self.rows()[0]["session"], "full")

    def test_a_worker_has_the_main_sessions_tools_unless_it_is_read_only(self):
        full = self.launch("full")
        limited = self.launch("limited", read_only=True)
        writer = self.launch("writer", write=True)
        self.assertEqual([agents.unrestricted(r) for r in (full, limited, writer)], [True, False, True])
        self.assertFalse(agents.unrestricted(dict(writable=0, policy=None)), "a row from before this keeps its access")
        seen = {}
        def run(prompt, **kw):
            scope = think.agent_scope.get()
            seen[scope["worker"]] = (kw["permission_mode"], scope["readonly"])
            return think.Result(ok=True, text="done", session_id=scope["worker"])
        with mock.patch.object(think, "think", side_effect=run):
            for _ in range(3):
                workers.run(workers.claim(self.con, 3))
        self.assertEqual(seen, {full["id"]: (None, False), limited["id"]: ("plan", True), writer["id"]: (None, False)})

    def test_a_worker_reads_a_siblings_report_and_starts_nothing(self):
        import io, os
        first, second = self.launch("first"), self.launch("second")
        elsewhere = self.launch("elsewhere", ctx=dict(self.ctx, topic="another", generation="h"))
        self.con.execute("UPDATE agent_jobs SET report='what it found'")
        self.con.commit()
        def said(**asked):
            out = io.StringIO()
            def write(*a, **k):  # the fixture silences print
                out.write(" ".join(map(str, a)) + "\n")
            with mock.patch.dict(os.environ, HERALD_AGENT_SCOPE=json.dumps(dict(worker=second["id"], readonly=False))), \
                    mock.patch("builtins.print", write):
                code = agents.command(Args(**asked))
            return code, out.getvalue()
        code, text = said(operation="result", id=first["id"])
        self.assertEqual(code, 0, text)
        self.assertIn("what it found", text)
        self.assertEqual(said(operation="result", id=elsewhere["id"])[0], 2)
        self.assertIn("Nested delegation", said(operation="start")[1])

    def test_a_worker_pushes_only_its_named_branch(self):
        import pathlib, shutil, subprocess, tempfile
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        git = lambda *a: subprocess.run(["git", "-C", str(tmp / "work"), *a], check=True, capture_output=True, text=True).stdout  # noqa: E731
        subprocess.run(["git", "init", "-q", "-b", "trunk", str(tmp / "hub")], check=True)
        subprocess.run(["git", "-C", str(tmp / "hub"), "config", "receive.denyCurrentBranch", "ignore"], check=True)
        subprocess.run(["git", "init", "-q", "-b", "trunk", str(tmp / "work")], check=True)
        git("config", "user.email", "a@b.c"), git("config", "user.name", "a")
        git("commit", "-q", "--allow-empty", "-m", "one")
        git("remote", "add", "origin", str(tmp / "hub")), git("push", "-q", "origin", "trunk")
        git("checkout", "-q", "-b", "mine"), git("commit", "-q", "--allow-empty", "-m", "two")
        real, shown = subprocess.run, {"url": "https://github.com/Owner/repo.git"}

        def run(cmd, **kw):
            if cmd[0] == "gh" and "repos/" in cmd[2]:
                return subprocess.CompletedProcess(cmd, 0, shown.get("private", ""), "")
            answer = {"gh": "owner\n", "remote": shown["url"] + "\n"}.get(cmd[0] if cmd[0] == "gh" else cmd[1])
            return subprocess.CompletedProcess(cmd, 0, answer, "") if answer else real(cmd, **kw)
        work = str(tmp / "work")
        with mock.patch.object(agents.subprocess, "run", run):
            for branch in ("trunk", "main", "other", "mine:trunk", "--force", "+mine"):
                with self.assertRaises(ValueError, msg=branch):
                    agents.push_target(work, branch)
            git("checkout", "-q", "trunk")
            with self.assertRaisesRegex(ValueError, "default branch"):
                agents.push_target(work, "trunk")
            git("checkout", "-q", "mine")
            shown["url"] = "https://github.com/somebody/repo.git"
            with self.assertRaisesRegex(ValueError, "own GitHub"):
                agents.push_target(work, "mine")
            shown["url"] = "git@github.com:owner/repo.git"
            job = self.launch("build", write=True)
            with self.con:
                self.con.execute("UPDATE agent_jobs SET state='running',cwd=?", (work,))
            with self.assertRaisesRegex(ValueError, "not verifiably private"):
                agents.push(dict(worker=job["id"]))
            with self.assertRaisesRegex(ValueError, "running worker"):
                agents.push(self.ctx)
            shown["private"] = "true\n"
            self.assertIn("Pushed mine", agents.push(dict(worker=job["id"])))
            git("commit", "-q", "--allow-empty", "-m", "three")
            shown["private"] = "false\n"
            with self.assertRaises(ValueError):
                self.launch("reader", push="mine")
            with self.con:
                self.con.execute("""UPDATE agent_jobs SET policy=json_set(policy,'$.push','mine')""")
            self.assertIn("Pushed mine to owner/repo", agents.push(dict(worker=job["id"])))
        self.assertEqual(real(["git", "-C", str(tmp / "hub"), "rev-parse", "mine"], capture_output=True, text=True).stdout, git("rev-parse", "mine"))

    def test_worker_conversation(self):
        for engine in config.enabled_engines():
            first = self.launch(engine, engine)["id"]
            session = "saved-" + engine
            with mock.patch.object(think, "think", return_value=think.Result(
                    ok=True, text="first report", session_id=session)) as call:
                workers.run(workers.claim(self.con, 1))
                args = Args(operation="followup", id=first, message="verify it", key=None)
                second = agents.operate(self.ctx, args)[0]
                self.assertNotEqual(first, second["id"])
                self.assertEqual(agents.operate(self.ctx, args)[0]["id"], second["id"])
                args.key = "parallel"
                with self.assertRaisesRegex(ValueError, "already active"):
                    agents.operate(self.ctx, args)
                workers.run(workers.claim(self.con, 1))
                self.assertEqual(call.call_args.kwargs["resume"], session)
                for field in ("engine", "model", "effort", "cwd", "permission_mode"):
                    self.assertEqual(call.call_args.kwargs[field], call.call_args_list[0].kwargs[field])
                self.assertIn("verify it", call.call_args.args[0])
                self.assertIn("first report", agents.operate(self.ctx, Args(operation="result", id=first))[0]["report"])

    def test_worker_default_and_guidance_are_independent_of_topic_engine(self):
        settings = {"engines.delegation.default_engine": "claude",
                    "engines.delegation.guidance": "Use high for difficult reviews.",
                    "engines.claude.default_subagent_model": "exact",
                    "engines.claude.default_subagent_reasoning_effort": "high"}
        with mock.patch.object(config, "get", side_effect=settings.get), \
             mock.patch.object(config, "default_engine", return_value="codex"), \
             mock.patch.object(agents, "select_engine", return_value="kiro"):
            self.assertEqual(agents.resolve(None, None, None), ("claude", "exact", "high"))
            self.assertEqual(agents.resolve("codex", None, None)[0], "codex")
            self.assertEqual(agents.resolve("auto", None, None)[0], "kiro")
            prompt = agents.instruction()
            self.assertIn("Default worker engine is claude", prompt)
            self.assertIn(settings["engines.delegation.guidance"], prompt)
            self.assertNotIn("Prefer --engine auto", prompt)
            settings.clear()
            self.assertEqual(agents.resolve(None, None, None)[0], "codex")
            self.assertIn("Prefer --engine auto", agents.instruction())

    def test_followup_survives_prompt_delivery(self):
        job = self.launch()["id"]
        agents.operate(self.ctx, Args(operation="followup", id=job, message="new scope"))
        with mock.patch.object(think, "think", return_value=think.Result(ok=True, text="done")):
            workers.run(workers.claim(self.con, 1))
        self.assertIsNone(self.rows()[0]["steering"])
        row = self.con.execute("SELECT * FROM agent_instructions WHERE job=?", (job,)).fetchone()
        self.assertEqual(row["body"], "new scope")
        self.assertIsNotNone(row["offered"])

    def test_stop_then_explicit_resume(self):
        first = self.launch()["id"]
        args = Args(operation="followup", id=first, message="more", key=None)
        self.assertIn("more", agents.operate(self.ctx, args)[0]["steering"])
        workers.claim(self.con, 1)
        self.con.execute("UPDATE agent_jobs SET session='saved' WHERE id=?", (first,))
        self.con.commit()
        core._dispatch(harness.message("/stop", surface="fake", chat="fake", thread=5, mid=10, general=False), self.state)
        workers.finish(first, "cancelled", "partial")
        self.assertTrue(self.rows()[0]["suppressed"])
        core.handle(core.local_inbound(ADDRESS, "late report", agent_generation="g"), self.state)
        self.assertFalse(self.thinks)
        args = Args(operation="resume", id=first, message=None, key=None)
        self.assertEqual(agents.operate(self.ctx, args)[0]["session"], "saved")
        with self.assertRaisesRegex(ValueError, "Unknown"):
            agents.operate(dict(self.ctx, generation="new"), args)

    def test_a_worker_is_shown_like_a_conversation(self):
        sent = []
        surface = mock.Mock()
        surface.capabilities = mock.Mock(events=True, tool_calls=True, progress_under_reply=False)
        surface.post_agent.return_value = None
        def engine(prompt, **kw):
            self.assertTrue(kw["tool_detail"])
            say = kw["on_progress"]
            say(think.Progress("text", "Looking at the log."))
            say(think.Progress("tool", "Bash: cat log", tool="c1"))
            say(think.Progress("tool_detail", json.dumps(dict(id="c1", name="Bash", input="cat log", state="running")), tool="c1"))
            say(think.Progress("tool_done", "ok", tool="c1"))
            say(think.Progress("tool_detail", json.dumps(dict(id="c1", name="Bash", output="x" * 20000, state="ok", ms=5)), tool="c1"))
            say(think.Progress("thinking_tokens", "50"))
            say(think.Progress("reasoning", "Compare the times"))
            say(think.Progress("text", "Waiting on the build."))
            self.assertTrue(say(think.Progress("interim", "Waiting on the build.")))
            return think.Result(ok=True, text="report", session_id="child")
        from herald.conversation import working
        job = self.launch()["id"]
        with mock.patch.object(think, "think", engine), \
                mock.patch.object(working.Working, "emit", lambda view, type_, **data: sent.append((type_, data))), \
                mock.patch.object(working.Working, "shows_tool_calls", True), \
                mock.patch.object(core, "surface_of", return_value=surface):
            workers.run(workers.claim(self.con, 1))
        agent = "managed-" + job
        sent = [(t, d) for t, d in sent if t not in ("agent.started", "agent.finished")]
        self.assertEqual([t for t, _ in sent], ["text", "tool.started", "tool.finished", "agent.thinking",
                                                "agent.thinking", "text"])
        self.assertTrue(all(agent in (d.get("agent"), d.get("id")) for _, d in sent))
        self.assertEqual((sent[1][1]["summary"], sent[1][1]["input"]), ("Bash: cat log", "cat log"))
        self.assertIn("4000 more characters", sent[2][1]["output"])
        self.assertEqual(sent[4][1]["text"], "Compare the times")
        self.assertGreater(sent[5][1]["segment"], sent[0][1]["segment"])

    def test_no_silent_fresh_start(self):
        first = self.launch()["id"]
        workers.claim(self.con, 1)
        workers.finish(first, "lost", "interrupted")
        with self.assertRaisesRegex(ValueError, "No saved worker session"):
            agents.operate(self.ctx, Args(operation="resume", id=first, message=None, key=None))
        self.assertEqual(len(self.rows()), 1)

    def test_delivery_matrix(self):
        for parent in config.enabled_engines():
            for child in config.enabled_engines():
                with self.subTest(parent=parent, child=child):
                    self.ts.update(engine=parent, session_id="original")
                    calls = []
                    def engine(prompt, **kw):
                        ctx = think.agent_scope.get()
                        calls.append(kw["engine"])
                        if ctx.get("worker"):
                            self.assertEqual((kw["model"], kw["effort"]), ("exact", "high"))
                            self.assertIsNone(kw["permission_mode"])
                            kw["on_progress"](think.Progress("session", "child"))
                            return think.Result(ok=True, text="worker evidence", session_id="child")
                        if "Internal worker reports" in prompt:
                            self.assertIn("worker evidence", prompt)
                            self.assertIn("No new user message", prompt)
                            self.assertEqual(kw["resume"], "original")
                            agents.operate(ctx, Args(operation="ack", ids=[self.rows()[-1]["id"]]))
                        elif "launch now" in prompt:
                            self.launch(parent + child, child, ctx=ctx)
                            agents.operate(ctx, Args(operation="yield", checkpoint="merge evidence"))
                        return think.Result(ok=True, text="handled", session_id="original")
                    with mock.patch.object(think, "think", engine):
                        self.say("launch now")
                        job = workers.claim(self.con, 1)
                        self.say("follow up", mid=22)
                        workers.run(job)
                        workers.recover(self.con)
                        workers.deliver(self.state, [self.rows()[-1]])
                        workers.deliver(self.state, [self.rows()[-1]])
                    self.assertEqual(calls, [parent, parent, child, parent])
                    self.assertIsNotNone(self.rows()[-1]["acknowledged"])
                    self.assertEqual(self.rows()[-1]["session"], "child")

    def test_idempotence_and_conflicting_writers(self):
        job = self.launch(write=True)
        self.assertEqual(self.launch(write=True)["id"], job["id"])
        self.launch("other", write=True)
        self.assertEqual(workers.claim(self.con, 2)["id"], job["id"])
        self.assertIsNone(workers.claim(self.con, 2))
        workers.recover(self.con)
        self.assertEqual(self.rows()[0]["state"], "lost")
        self.assertNotEqual(workers.claim(self.con, 2)["id"], job["id"])

    def test_cancel_and_topic_reset(self):
        a = self.launch()
        b = self.launch("another")
        workers.claim(self.con, 2)
        agents.operate(self.ctx, Args(operation="cancel", id=b["id"]))
        self.say("/new")
        workers.finish(a["id"], "done", "late report")
        workers.deliver(self.state, self.rows())
        self.assertFalse(self.thinks)
        self.assertTrue(all(r["state"] == "cancelled" and r["suppressed"] for r in self.rows()))

    def test_report_renews_full_parent_and_keeps_work(self):
        self.ts.update(context_tokens=950000, context_window=1000000,
                       work={"request": "continue the review"})
        job = self.launch()["id"]
        workers.finish(job, "done", "findings")
        workers.deliver(self.state, self.rows())
        self.assertIsNone(self.thinks[0]["resume"])
        self.assertIn(job, self.thinks[0]["prompt"])
        self.assertEqual(self.ts["agent_generation"], "g")
        self.assertEqual(self.ts["work"]["request"], "continue the review")
        self.assertEqual(self.rows()[0]["deliveries"], 1)

    def test_report_overflow_without_usage_hands_off_on_redelivery(self):
        job = self.launch()["id"]
        workers.finish(job, "done", "findings")
        with mock.patch.object(think, "think", return_value=think.Result(
                ok=False, session_id="original", error="Prompt is too long")) as call:
            workers.deliver(self.state, self.rows())
            self.assertEqual(call.call_args.kwargs["resume"], "original")
        self.assertEqual(self.ts["handoff_from"], "original")
        workers.deliver(self.state, self.rows())
        self.assertIsNone(self.thinks[0]["resume"])
        self.assertIn(job, self.thinks[0]["prompt"])

    def test_steer_race_and_batch(self):
        for name in ("one", "two"):
            workers.finish(self.launch(name)["id"], "done", name)
        with core._lock_for(KEY), mock.patch.object(think, "steering_target", return_value=object()), \
                mock.patch.object(think, "steer", return_value=False):
            workers.deliver(self.state, self.rows())
        self.assertTrue(all(not r["offered"] for r in self.rows()))
        workers.deliver(self.state, self.rows())
        self.assertEqual(len(self.thinks), 1)
        for r in self.rows():
            self.assertIn(r["id"], self.thinks[0]["prompt"])
            self.assertIsNone(r["acknowledged"])

    def test_accepted_steer_is_not_ack(self):
        workers.finish(self.launch()["id"], "quota", "partial")
        with core._lock_for(KEY), mock.patch.object(think, "steering_target", return_value=object()), \
                mock.patch.object(think, "steer", return_value=True):
            workers.deliver(self.state, self.rows())
        self.assertEqual(self.rows()[0]["deliveries"], 1)
        self.assertIsNone(self.rows()[0]["acknowledged"])
        workers.recover(self.con)
        self.assertIsNone(self.rows()[0]["offered"])

    def test_scope_and_validation(self):
        job = self.launch()
        with self.assertRaises(ValueError):
            agents.operate(dict(self.ctx, generation="elsewhere"), Args(operation="result", id=job["id"]))
        with self.assertRaises(ValueError):
            agents.resolve("claude", "exact", "max")
        with self.assertRaises(ValueError):
            agents.resolve("codex", "missing", "high")
        core._ingress_private.add(KEY)
        workers.finish(job["id"], "done", "secret")
        workers.deliver(self.state, self.rows())
        self.assertFalse(self.thinks)

    def test_reset_pressure(self):
        self.assertGreater(capacity.urgency([(85, 300)], now=0), capacity.urgency([(20, 18000)], now=0))
        self.assertLess(capacity.urgency([(10, 300), (100, 10000)], now=0), 0)
        self.assertLess(capacity.urgency([(92, 300)], reserved=9, now=0), 0)

    def test_supervisor_steers_and_finishes_card_after_parent_exit(self):
        job = self.launch()
        agents.operate(self.ctx, Args(operation="steer", id=job["id"], message="new constraint"))
        supervisor = workers.Supervisor(self.state)
        supervisor.tick(self.con)
        supervisor.running[job["id"]].join(3)
        self.assertIn("new constraint", self.thinks[0]["prompt"])
        with self.con:
            self.con.execute("UPDATE agent_jobs SET finished=finished-1")
        supervisor.tick(self.con)
        supervisor.delivering[KEY].join(3)
        self.assertIn("agent.started", self.types())
        self.assertIn("agent.finished", self.types())
        self.assertEqual(self.rows()[0]["deliveries"], 1)
        self.assertIn("Internal worker reports", self.thinks[-1]["prompt"])

    def test_queued_device_conflict_then_release(self):
        job = self.launch(write=True)
        with self.con:
            self.con.execute("UPDATE agent_jobs SET device='machine'")
        with mock.patch.object(workers.devices, "claim", return_value=(None, ["busy"])):
            self.assertIsNone(workers.claim(self.con, 1))
        with mock.patch.object(workers.devices, "claim", return_value=({"id": "lease"}, [])), \
                mock.patch.object(workers.devices, "release") as release:
            workers.run(workers.claim(self.con, 1))
            release.assert_called_once_with("lease")
        self.assertEqual(self.rows()[0]["id"], job["id"])

    def test_quota_does_not_retry_worker_or_interrupt_parent_limit_choice(self):
        job = self.launch()
        with mock.patch.object(think, "think", return_value=think.Result(
                ok=False, rate_limited=True, error="quota", text="partial")) as launch:
            workers.run(workers.claim(self.con, 1))
        self.assertEqual(self.rows()[0]["state"], "quota")
        self.assertIn("partial", self.rows()[0]["report"])
        self.assertEqual(launch.call_count, 1)
        self.ts["limit_choice"] = {"waiting": True}
        workers.deliver(self.state, self.rows())
        self.assertFalse(self.thinks)
        self.assertIn("limit_choice", self.ts)
        self.assertEqual(self.rows()[0]["id"], job["id"])

    def test_expiring_account_beats_lower_used_later_account(self):
        import time
        from herald import codex_accounts as ca
        now = time.time()
        def row(name, pct, seconds):
            return dict(name=name, email=name, plan="plus", sampled_at=now, windows=[
                dict(used_percent=pct, resets_at=now+seconds, window_minutes=300)])
        rows = [row("later", 5, 17000), row("sooner", 80, 600), row("full", 100, 80)]
        with mock.patch.object(ca, "enabled", return_value=True), \
                mock.patch.object(ca, "configured", return_value=rows), \
                mock.patch.object(ca, "accounts", return_value=rows):
            self.assertEqual(ca.select()["name"], "sooner")
            rows[1]["sampled_at"] -= 500
            self.assertEqual(ca.select()["name"], "later")

    def test_auto_uses_fresh_verified_windows(self):
        import time
        now = time.time()
        def snapshot(con, kind, engine):
            if kind == "status":
                return {"ok": True}
            return dict(sampled_at=now, windows=[dict(used_percent=40,
                        resets_at=now+{"codex": 1400, "claude": 200, "kiro": 100}[engine])])
        with mock.patch.object(agents.usage, "_saved", snapshot):
            self.assertEqual(agents.select_engine(), "claude")
            with self.assertRaises(ValueError):
                agents.resolve("auto", "exact", None)
