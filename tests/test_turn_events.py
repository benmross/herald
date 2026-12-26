"""The turn event stream carries everything a timeline needs.

The app's timeline client (docs/app.md, "Additions for the timeline client")
renders a turn from these events alone: text segments merged by id, tool calls
with their full input and output nested under the agent that made them, the
files a turn wrote, its plan, and the answer's segment at the end. Each test
here drives a real Working (or the real stream parser) into a recording
surface; nothing reaches a network.
"""
from __future__ import annotations

import json
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

import surface_harness as harness  # noqa: E402
from herald import think  # noqa: E402
from herald.conversation import working as working_mod  # noqa: E402
from herald.surfaces import Address, Capabilities  # noqa: E402

P = think.Progress
ADDRESS = Address("fake", "fake", 7)


class _Turn(unittest.TestCase):
    def setUp(self):
        harness.guard_network(self)
        harness.reset_core(self, {"offset": 0, "threads": {}})
        from herald import surfaces
        self.fake = surfaces.register(harness.FakeSurface(
            "fake", capabilities=Capabilities(tool_calls=True, events=True, acknowledge_steer=False)))
        patch = mock.patch.object(working_mod.nativetools, "record", lambda *a, **k: None)
        patch.start()
        self.addCleanup(patch.stop)
        self.w = working_mod.Working(ADDRESS, surface=self.fake, narration="messages", turn="t1")

    def events(self, kind=None):
        return [e.data for e in self.fake.events if kind is None or e.type == kind]


class TextSegments(_Turn):
    def test_wake_commentary_precedes_tools_and_answer_even_when_messages_are_held(self):
        w = working_mod.Working(ADDRESS, surface=self.fake, narration="messages", turn="wake", hold=True)
        w.on_progress(P("commentary", "Checking."))
        w.on_progress(P("tool", "Read: status", tool="check"))
        w.on_progress(P("text", "Ready."))
        self.assertFalse(self.fake.sent)
        w.release()
        w.settle("Ready.")
        w.answer_event("Ready.")
        self.assertEqual([(e.type, e.data.get("segment"), e.data.get("markdown"))
                          for e in self.fake.events if e.type in ("text", "tool.started")],
                         [("text", 0, "Checking."), ("tool.started", None, None),
                          ("text", 1, "Ready."), ("text", 1, "Ready.")])
        self.assertEqual(w.answer_segment, 1)
        self.assertEqual([out.markdown for _, out in self.fake.sent], ["Checking."])

    def test_silent_wake_does_not_send_commentary_as_a_message(self):
        w = working_mod.Working(ADDRESS, surface=self.fake, turn="wake", hold=True)
        w.on_progress(P("commentary", "Checking."))
        w.hush()
        w.settle()
        self.assertFalse(self.fake.sent)

    def test_a_block_is_shown_at_once_and_keeps_its_id_when_it_becomes_the_answer(self):
        self.w.on_progress(P("text", "Looking."))
        self.assertEqual(self.events("text"), [{"segment": 0, "markdown": "Looking.", "interim": True}])
        self.w.on_progress(P("tool", "Read: a.py", tool="c1"))
        self.w.on_progress(P("text", "It says hello."))
        self.w.settle("It says hello.")
        seg = self.w.answer_event("It says hello.")
        texts = self.events("text")
        self.assertEqual([(t["segment"], t["interim"]) for t in texts], [(0, True), (1, True), (1, False)])
        self.assertEqual(seg, 1)
        self.assertEqual(self.w.answer_segment, 1)

    def test_an_interim_reply_reuses_the_held_block_and_is_found_again(self):
        self.w.on_progress(P("text", "Started the build."))
        self.w.on_progress(P("interim", "Started the build. I'll report when it lands."))
        texts = self.events("text")
        self.assertEqual([t["segment"] for t in texts], [0, 0])
        self.assertEqual(texts[-1]["markdown"], "Started the build. I'll report when it lands.")
        self.assertEqual(self.w.segment_for("Started the build. I'll report when it lands."), 0)

    def test_an_answer_with_nothing_held_gets_a_new_segment(self):
        self.w.on_progress(P("text", "Narration."))
        self.w.on_progress(P("tool", "Bash: ls", tool="c1"))
        self.assertEqual(self.w.answer_event("Different answer."), 1)


class ToolsAndAgents(_Turn):
    def detail(self, **info):
        self.w.on_progress(P("tool_detail", json.dumps(info), tool=info["id"], agent=info.get("agent")))

    def test_a_subagent_call_has_its_real_id_full_input_and_output_and_its_parent(self):
        self.w.on_progress(P("agent_start", "probe", agent="A"))
        self.w.on_progress(P("agent_tool", "Bash: echo hi", agent="A", tool="toolu_B"))
        self.detail(id="toolu_B", name="Bash", state="running", input="echo hi", agent="A")
        self.w.on_progress(P("agent_tool_done", "ok", agent="A", tool="toolu_B"))
        self.detail(id="toolu_B", name="Bash", state="ok", output="hi", ms=12, agent="A")
        started = self.events("tool.started")
        finished = self.events("tool.finished")
        self.assertEqual({e["id"] for e in started + finished}, {"toolu_B"})
        self.assertTrue(all(e["agent"] == e["parent"] == "A" for e in started + finished))
        self.assertEqual(started[-1]["input"], "echo hi")
        self.assertEqual(finished[-1]["output"], "hi")

    def test_the_parser_reports_subagent_results_with_details(self):
        seen, state = [], {}
        with mock.patch.object(think._private, "tool_detail", lambda v: v, create=True):
            for line in (
                {"type": "assistant", "parent_tool_use_id": "A", "message": {"content": [
                    {"type": "tool_use", "id": "toolu_B", "name": "Bash", "input": {"command": "echo hi"}}]}},
                {"type": "user", "parent_tool_use_id": "A", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "toolu_B", "content": "hi"}]}}):
                think._handle_stream_line(json.dumps(line), state, seen.append)
        kinds = [(e.kind, e.agent, e.tool) for e in seen]
        self.assertIn(("agent_tool", "A", "toolu_B"), kinds)
        self.assertIn(("agent_tool_done", "A", "toolu_B"), kinds)
        details = [json.loads(e.text) for e in seen if e.kind == "tool_detail"]
        self.assertEqual([(d["state"], d["agent"]) for d in details], [("running", "A"), ("ok", "A")])
        self.assertEqual(details[0]["input"], "echo hi")
        self.assertEqual(details[1]["output"], "hi")

    def test_files_written_by_claude_and_codex(self):
        self.detail(id="c1", name="Write", state="running", input=json.dumps({"file_path": "/w/new.md"}))
        self.detail(id="c2", name="Edit", state="running", input=json.dumps({"file_path": "/w/old.py"}))
        self.detail(id="c3", name="Edit", state="running", input="add /w/a.txt\n+x\nupdate /w/b.txt\n@@\n-y")
        self.assertEqual(self.events("files"), [
            {"path": "/w/new.md", "action": "created"}, {"path": "/w/old.py", "action": "edited"},
            {"path": "/w/a.txt", "action": "created"}, {"path": "/w/b.txt", "action": "edited"}])


class Plans(_Turn):
    def test_claude_todos(self):
        self.w.on_progress(P("tool_detail", json.dumps({
            "id": "c1", "name": "TodoWrite", "state": "running",
            "input": json.dumps({"todos": [{"content": "Read", "status": "completed"},
                                           {"content": "Write", "status": "in_progress"}]})}), tool="c1"))
        self.assertEqual(self.events("todos")[-1]["items"],
                         [{"text": "Read", "state": "completed"}, {"text": "Write", "state": "in_progress"}])
        self.assertEqual(self.w.todos[1]["state"], "in_progress")

    def test_codex_plan_updates(self):
        self.w.on_progress(P("plan", json.dumps([{"text": "Look", "state": "inProgress"},
                                                 {"text": "Fix", "state": "pending"}])))
        self.assertEqual(self.events("todos")[-1]["items"],
                         [{"text": "Look", "state": "in_progress"}, {"text": "Fix", "state": "pending"}])

    def test_the_codex_parsers_report_plans(self):
        seen = []
        think._handle_codex_line(json.dumps({"type": "item.completed", "item": {
            "id": "p", "type": "todo_list", "items": [{"text": "One", "completed": True},
                                                      {"text": "Two", "completed": False}]}}), {}, seen.append)
        self.assertEqual([(e.kind, json.loads(e.text)) for e in seen],
                         [("plan", [{"text": "One", "state": "completed"}, {"text": "Two", "state": "pending"}])])


if __name__ == "__main__":
    unittest.main()
