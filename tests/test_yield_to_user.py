"""A message sent during a long command is read at once, and what was queued
behind that command does not run without its result."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from herald import think

#: Claude Code 2.1.358 as measured on 30 December 2026: calls of one message in
#: order, a message read between them, and the next call right after a move.
CLI = r'''
import json, os, subprocess, sys, threading, time
def out(**e): print(json.dumps(e), flush=True)
def call(i, name="Bash", message="m1"): out(type="assistant", message=dict(id=message, content=[dict(type="tool_use", id=i, name=name, input=dict(command=i))]))
def done(i, text, error=False): out(type="user", message=dict(content=[dict(type="tool_result", tool_use_id=i, content=text, is_error=error)]))
inbox, moved = [], threading.Event()
def read():
    for line in sys.stdin:
        e = json.loads(line)
        if e.get("type") == "control_request":
            moved.tool = e["request"]["tool_use_id"]
            out(type="control_response", response=dict(subtype="success", request_id=e["request_id"], response=dict(backgrounded=True)))
            moved.set()
        else: inbox.append(e["text"])
threading.Thread(target=read, daemon=True).start()
while not inbox: time.sleep(.01)
inbox.pop()
def hook(i, name):
    r = subprocess.run([sys.executable, HOOK], input=json.dumps(dict(tool_use_id=i, tool_name=name)), capture_output=True, text=True)
    if r.stdout: done(i, json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"], True)
    else: done(i, "ran " + i)
def run(i, seconds):
    time.sleep(.05); out(type="system", subtype="task_started", tool_use_id=i, task_id="t")
    if moved.wait(seconds): done(i, "moved"); return
    done(i, "finished")
BODY
while inbox: out(type="user", isReplay=True, message=dict(content=inbox.pop(0)))
out(type="result", result="done")
'''


class Yield(unittest.TestCase):
    def turn(self, body, *, send_after=0.3, yield_after=0.4):
        script = CLI.replace("HOOK", repr(str(ROOT / "tools" / "hold_queued.py"))).replace("BODY", body)
        details, began = {}, time.monotonic()

        def progress(event):
            if event.kind == "tool_detail":
                d = json.loads(event.text)
                if d["state"] != "running":
                    details[d["id"]] = (d["state"], round(time.monotonic() - began, 1))

        def user():
            time.sleep(send_after)
            while not think.steer("yield", "wait, not that"):
                time.sleep(0.01)
            think.yield_to("yield", "wait, not that", after=yield_after)

        def spawn(engine, cmd, **kw):
            env = dict(os.environ, HERALD_HOLD_FILE=str(think._private.hold_file))
            self.hold = think._private.hold_file
            return subprocess.Popen(cmd, env=env, **kw)

        thread = threading.Thread(target=user)
        thread.start()
        with tempfile.TemporaryDirectory() as home, patch.object(think.config, "HOME", Path(home)), \
                patch.object(think, "_spawn", side_effect=spawn), \
                patch.object(think._private, "tool_detail", lambda x: x, create=True):
            code, payload, *_ = think._run_process(
                "claude", [sys.executable, "-u", "-c", script], "start",
                write=lambda p, t: print(json.dumps(dict(type="user", text=t)), file=p.stdin, flush=True), steerable=True,
                handler=think._handle_stream_line, finish=lambda state: (state["payload"], None),
                cwd=ROOT, timeout=20, idle_timeout=15, on_progress=progress, cancel_key="yield")
            self.assertFalse(self.hold.exists(), "the hold file outlived its turn")
        thread.join()
        self.assertEqual((code, payload["result"]), (0, "done"))
        return details, time.monotonic() - began

    def test_a_long_command_moves_and_what_waits_on_it_is_held(self):
        details, took = self.turn('call("a"); call("b"); call("c", "Read"); run("a", 8); hook("b", "Bash"); hook("c", "Read")')
        self.assertLess(took, 3, "the message waited for the command")
        self.assertEqual({k: v[0] for k, v in details.items()}, {"a": "ok", "b": "held", "c": "held"})

    def test_a_call_still_being_written_when_the_command_moves_is_held_too(self):
        details, _ = self.turn('call("a"); run("a", 8); call("b"); hook("b", "Bash")')
        self.assertEqual(details["b"][0], "held")

    def test_the_next_message_of_the_model_runs_normally(self):
        details, _ = self.turn('call("a"); call("b"); run("a", 8); hook("b", "Bash"); call("b2", message="m2"); hook("b2", "Bash")')
        self.assertEqual((details["b"][0], details["b2"][0]), ("held", "ok"))

    def test_a_short_command_finishes_and_nothing_is_held(self):
        details, _ = self.turn('call("a"); call("b"); run("a", .5); hook("b", "Bash")', yield_after=5)
        self.assertEqual({k: v[0] for k, v in details.items()}, {"a": "ok", "b": "ok"})

    def test_a_command_that_starts_after_the_message_does_not_delay_it(self):
        details, took = self.turn('time.sleep(.6); call("a"); run("a", 8)', send_after=0.1)
        self.assertLess(took, 3)

    def test_other_engines_and_finished_turns_are_left_alone(self):
        think.yield_to("nobody", "hello")
        with patch.dict(think._active, {"codex": dict(commands=None, accepting_steers=True)}):
            think.yield_to("codex", "hello")

    def test_the_hook_lets_everything_else_through(self):
        hook = [sys.executable, str(ROOT / "tools" / "hold_queued.py")]
        for env in ({}, {"HERALD_HOLD_FILE": "/nonexistent"}):
            r = subprocess.run(hook, input='{"tool_use_id":"x"}', text=True, capture_output=True,
                               env={"PATH": os.environ["PATH"], **env})
            self.assertEqual((r.returncode, r.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
