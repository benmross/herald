"""A usage limit is seen when it happens and called what it is, replayed from the
event streams of the two workers that were reported as "failed" on 24 December
2026 (paths and ids removed, everything read by Herald kept)."""
import json
import pathlib
import subprocess
import sys
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from herald import think  # noqa: E402

LIMIT = "You've hit your 5-hour limit · resets 7:40am (America/New_York)"
NOTICE = "Account-1 (someone@example.com) is already the active default login — launching claude directly.\n"
SESSION = {"session_id": "e609cbb4"}


def tasks(*items):
    return dict(SESSION, type="system", subtype="background_tasks_changed", tasks=[
        {"task_id": "bs0w1pkrw", "task_type": "local_bash", "description": d} for d in items])


REJECTED = dict(SESSION, type="rate_limit_event", rate_limit_info={
    "status": "rejected", "resetsAt": 1798116000, "rateLimitType": "five_hour", "overageStatus": "rejected",
    "overageDisabledReason": "org_level_disabled", "isUsingOverage": False})
SYNTHETIC = dict(SESSION, type="assistant", error="rate_limit", api_error_status=429, is_api_error_message=True,
                 message={"model": "<synthetic>", "role": "assistant", "usage": {"input_tokens": 0},
                          "content": [{"type": "text", "text": LIMIT}]})
LIMITED = dict(SESSION, type="result", subtype="success", is_error=True, api_error_status=429, result=LIMIT,
               terminal_reason="api_error", num_turns=42, stop_reason="stop_sequence", total_cost_usd=14.76)
EMPTY = dict(SESSION, type="result", subtype="success", is_error=False, result="", num_turns=0, stop_reason=None,
             total_cost_usd=14.76, origin={"kind": "task-notification", "producer": "session-task"})


def cli(before, wait, after):
    """The CLI as it behaved: it says `before`, stays up for its background
    command, then says `after` and exits 1."""
    return [sys.executable, "-u", "-c", f"""
import sys, time
sys.stderr.write({NOTICE!r})
sys.stdin.readline()
for line in {[json.dumps(e) for e in before]!r}: print(line)
time.sleep({wait})
for line in {[json.dumps(e) for e in after]!r}: print(line)
sys.exit(1)
"""]


class LimitAtOnce(unittest.TestCase):
    def run_cli(self, argv, **kw):
        said = []

        def claude(prompt, **k):
            return think._run_process(
                "claude", argv, prompt, write=lambda p, t: print(t, file=p.stdin, flush=True), steerable=True,
                handler=think._handle_stream_line, finish=lambda state: (state["payload"], None), cwd=ROOT,
                timeout=60, idle_timeout=50, on_progress=k["on_progress"], cancel_key=k["cancel_key"], timing=k["timing"])
        real = think.config.get
        with mock.patch.object(think, "_run_claude", claude), mock.patch.object(think, "_record"), \
                mock.patch.object(think.config, "get", lambda p, d=None: False if p == "debug.capture" else real(p, d)), \
                mock.patch.object(think, "_spawn", lambda engine, cmd, **k: subprocess.Popen(cmd, **k)):
            began = time.monotonic()
            result = think.think("go", label="agent:x", engine="claude", model="opus", cancel_key="agent-x",
                                 on_progress=lambda e: said.append(e) or e.kind == "interim", **kw)
        return result, time.monotonic() - began, said

    def test_a_limit_does_not_wait_for_a_background_command(self):
        result, took, said = self.run_cli(cli([tasks("rsync -a out/ box:run/; ssh box turn.sh"), REJECTED, SYNTHETIC, LIMITED],
                                              40, [tasks(), EMPTY]))
        self.assertLess(took, 10)
        self.assertTrue(result.rate_limited, result.error)
        self.assertFalse(result.cancelled)
        self.assertEqual(result.session_id, "e609cbb4")
        self.assertIn(LIMIT, result.error)
        self.assertNotIn("Account-1", result.error)
        self.assertIn("rsync -a out/", result.error)
        self.assertEqual([e.text for e in said if e.kind == "interim"], [], "a limit is not a reply")

    def test_the_words_alone_are_enough(self):
        result, took, _ = self.run_cli(cli([tasks("sleep"), LIMITED], 40, [EMPTY]))
        self.assertLess(took, 10)
        self.assertTrue(result.rate_limited)

    def test_work_that_an_ordinary_answer_waits_for_is_still_waited_for(self):
        pause = dict(LIMITED, is_error=False, api_error_status=None, result="Waiting for the copy.")
        busy = dict(LIMITED, result="API Error: 529 overloaded", api_error_status=529)
        for held in (pause, busy):
            final = dict(pause, result="All copied.")
            result, took, _ = self.run_cli(cli([tasks("rsync"), held], 1, [tasks(), final]))
            self.assertGreaterEqual(took, 1)
            self.assertNotIn("limit", (result.error or "").lower())


if __name__ == "__main__":
    unittest.main()
