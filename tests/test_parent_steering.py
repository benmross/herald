"""A silent child cannot hold up a reply from the parent."""
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from herald import think


class ParentSteering(unittest.TestCase):
    def test_only_chat_changes_agent_scheduling_without_granting_permission(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(think.config, "HOME", Path(tmp)), \
                patch.object(think.config, "get", return_value=None):
            def settings(where):
                args = think.herald_profile_args(where)
                return Path(args[args.index("--settings") + 1])
            chat = settings("telegram")
            self.assertNotIn("hooks", json.loads(settings("background").read_text()))
            hook = json.loads(chat.read_text())["hooks"]["PreToolUse"][0]
            cmd = shlex.split(hook["hooks"][0]["command"])
            def run(name, **args):
                data = json.dumps({"tool_name": name, "tool_input": args})
                return subprocess.check_output(cmd, text=True, input=data)
            self.assertEqual(json.loads(run("Agent", prompt="check", run_in_background=False)),
                             {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                              "updatedInput": {"prompt": "check", "run_in_background": True}}})
            self.assertEqual(run("Agent", run_in_background=True), "")
            self.assertEqual(run("Bash", command="true"), "")

    def run_script(self, script, on_interim, key):
        def progress(event):
            if event.kind == "interim":
                return on_interim(event.text)
        with patch.object(think, "_spawn", side_effect=lambda engine, cmd, **kw: subprocess.Popen(cmd, **kw)):
            return think._run_process(
                "claude", [sys.executable, "-u", "-c", script], "start",
                write=lambda p, t: print(t, file=p.stdin, flush=True), steerable=True,
                handler=think._handle_stream_line, finish=lambda state: (state["payload"], None),
                cwd=ROOT, timeout=8, idle_timeout=3, on_progress=progress, cancel_key=key)

    # Two messages sent while a reply is being written, then what the CLI does
    # with them. It stays up afterwards, as the real one does until stdin closes.
    TWO_NOTES = r'''
import json, sys
def out(**event): print(json.dumps(event), flush=True)
input()
out(type="assistant", message=dict(content=[dict(type="text", text="working")]))
one, two = input(), input()
out(type="result", result="First answer")
%s
out(type="result", result="Second answer")
sys.stdin.read()
'''

    def notes_during_a_reply(self, replay):
        import threading
        import time
        def steer():
            while not think.steer("notes", "note one"):
                time.sleep(0.02)
            think.steer("notes", "note two")
        thread = threading.Thread(target=steer)
        thread.start()
        began = time.monotonic()
        code, payload, *_ = self.run_script(self.TWO_NOTES % replay, lambda text: True, "notes")
        thread.join()
        self.assertEqual((code, payload["result"]), (0, "Second answer"))
        self.assertLess(time.monotonic() - began, 2.5, "it waited for the idle deadline")

    def test_messages_the_cli_reads_together_end_the_turn(self):
        self.notes_during_a_reply('out(type="user", isReplay=True, message=dict(content=['
            'dict(type="text", text=one + "\\n"), dict(type="text", text=two)]))')

    def test_a_replay_that_cannot_be_recognised_does_not_hold_the_turn_open(self):
        self.notes_during_a_reply('out(type="user", isReplay=True, message=dict(content="reworded"))')

    def test_a_turn_held_for_an_unread_message_still_takes_another(self):
        script = r'''
import json, sys
def out(**event): print(json.dumps(event), flush=True)
input()
out(type="assistant", message=dict(content=[dict(type="text", text="working")]))
one = input()
out(type="result", result="First answer")
two = input()
for text in (one, two):
    out(type="user", isReplay=True, message=dict(content=text))
out(type="result", result="Second answer")
sys.stdin.read()
'''
        import threading
        import time
        def first():
            while not think.steer("held", "note one"):
                time.sleep(0.02)
        thread = threading.Thread(target=first)
        thread.start()
        took = []
        def on_interim(text):
            threading.Timer(0.3, lambda: took.append(think.steer("held", "stuck?"))).start()
            return True
        code, payload, *_ = self.run_script(script, on_interim, "held")
        thread.join()
        self.assertEqual(took, [True])
        self.assertEqual((code, payload["result"]), (0, "Second answer"))

    def test_parent_answers_during_background_task_and_collects_final_report(self):
        # Each pair of events arrives in one pipe write. The simulated child
        # cannot finish until the parent has delivered the follow-up answer.
        script = r'''
import json, sys
def pair(a, b):
    print(json.dumps(a) + "\n" + json.dumps(b), flush=True)
def tasks(items):
    return dict(type="system", subtype="background_tasks_changed", tasks=items)
def result(text):
    return dict(type="result", result=text)
input()
pair(tasks([dict(task_id="one", task_type="local_agent")]), result("Started"))
text = input()
pair(dict(type="user", isReplay=True, message=dict(content=text)), result("Answer to " + text))
assert input() == "received"
print(json.dumps(dict(type="user", isReplay=True, message=dict(content="received"))), flush=True)
pair(tasks([]), result("Collected report"))
'''
        seen = []
        def progress(event):
            if event.kind == "interim":
                seen.append(event.text)
                return think.steer("parent-test", "question" if len(seen) == 1 else "received")
        with patch.object(think, "_spawn", side_effect=lambda engine, cmd, **kw: subprocess.Popen(cmd, **kw)):
            code, payload, *_ = think._run_process(
                "claude", [sys.executable, "-u", "-c", script], "start",
                write=lambda p, t: print(t, file=p.stdin, flush=True), steerable=True,
                handler=think._handle_stream_line, finish=lambda state: (state["payload"], None),
                cwd=ROOT, timeout=5, idle_timeout=4, on_progress=progress, cancel_key="parent-test")
        self.assertEqual(seen, ["Started", "Answer to question"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["result"], "Collected report")
