"""Nothing the model says while it works may be dropped on the way to a chat.

The live transcript exists because watching a turn in a terminal is pleasant
and watching a list of file paths is not. Two versions of this code lost text
without saying so -- a 400-character truncation of each narration block, and a
24-line cap on the transcript -- and neither would have shown up as an error.
These tests are the guard.
"""

from __future__ import annotations

import json
import pathlib
import sys
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from herald import think  # noqa: E402
from herald.conversation import working as working_mod  # noqa: E402
from herald.surfaces import Address  # noqa: E402

sys.path.insert(0, str(ROOT / "tests"))
import surface_harness as harness  # noqa: E402


def _events(*messages) -> list:
    """Feed assistant messages through the real stream parser."""
    seen = []
    state: dict = {}
    for content in messages:
        line = json.dumps({"type": "assistant", "message": {"content": content}})
        think._handle_stream_line(line, state, seen.append)
    return seen


class NothingIsDropped(unittest.TestCase):
    def test_stop_hook_feedback_retracts_the_draft(self):
        seen: list = []
        state: dict = {}
        think._handle_stream_line(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Draft."}]}}), state, seen.append)
        think._handle_stream_line(json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "Stop hook feedback:\n[x]: rewrite"}]}}), state, seen.append)
        self.assertEqual([e.kind for e in seen], ["text", "retract"])

    def test_narration_and_tools_arrive_in_order(self):
        seen = _events(
            [{"type": "text", "text": "Reading the collector first."}],
            [{"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}],
            [{"type": "text", "text": "Found it."}],
        )
        self.assertEqual([e.kind for e in seen], ["text", "tool", "text"])
        self.assertEqual(seen[0].text, "Reading the collector first.")
        self.assertIn("a.py", seen[1].text)

    def test_several_blocks_in_one_message_all_arrive(self):
        """An assistant message can carry narration and a call together."""
        seen = _events([
            {"type": "text", "text": "First."},
            {"type": "text", "text": "Second."},
            {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}},
        ])
        self.assertEqual([e.kind for e in seen], ["text", "text", "tool"])

    def test_a_long_thought_is_not_truncated(self):
        """It used to be cut at 400 characters, which is mid-sentence for
        anything worth reading."""
        long = "word " * 800
        seen = _events([{"type": "text", "text": long}])
        self.assertEqual(seen[0].text, long.strip())
        self.assertGreater(len(seen[0].text), 3000)

    def test_line_breaks_survive(self):
        seen = _events([{"type": "text", "text": "one\n\ntwo\nthree"}])
        self.assertEqual(seen[0].text, "one\n\ntwo\nthree")

    def test_empty_text_is_not_an_event(self):
        self.assertEqual(_events([{"type": "text", "text": "   "}]), [])

    def test_thinking_blocks_carry_nothing_to_show(self):
        """`claude -p` emits a thinking block with an empty body and a
        signature -- the reasoning itself is not in the stream, so there is
        nothing here to display and this must not produce a blank line."""
        seen = _events([{"type": "thinking", "thinking": "", "signature": "abc"}])
        self.assertEqual(seen, [])

    def test_a_thinking_block_with_words_is_passed_on(self):
        """On 23 Nov 2026 the answer to a question sent mid-turn arrived as a
        thinking block with text, and was dropped here, so nobody saw it."""
        seen = _events([{"type": "thinking", "thinking": "I'm measuring the model.\n\n", "signature": "abc"},
                        {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}])
        self.assertEqual([(e.kind, e.text) for e in seen], [("thinking", "I'm measuring the model."), ("tool", "Bash: ls")])


class _Bridge(unittest.TestCase):
    """A turn's progress on the Telegram surface, with its Bot API recorded."""

    NARRATION = "transcript"

    def setUp(self):
        self.mod = working_mod
        self.surface = harness.telegram(self)
        self.sent = self.surface.bot.calls
        def api(method, **kw):
            self.sent.append((method, kw))
            mid = (sum(m == "sendMessage" for m, _ in self.sent)
                   if method == "sendMessage" else kw.get("message_id", 7))
            return {"ok": True, "result": {"message_id": mid}}
        self.set_api(api)
        self.w = self.mod.Working(Address("telegram", 1), narration=self.NARRATION)

    def set_api(self, api):
        self.surface.api = api


class TheTranscript(_Bridge):
    def test_every_line_appears(self):
        for i in range(40):
            self.w.on_progress(think.Progress("text", f"thought number {i}"))
        body = self.w._render()
        for i in range(40):
            self.assertIn(f"thought number {i}", body)

    def test_an_overlong_transcript_trims_the_front_and_says_so(self):
        self.w.on_progress(think.Progress("text", "x" * 6000))
        body = self.w._render()
        self.assertIn("earlier steps trimmed to fit", body)
        self.assertLess(len(body), 4096)

    def test_the_newest_text_is_always_present(self):
        self.w.on_progress(think.Progress("text", "y" * 6000))
        self.w.on_progress(think.Progress("text", "the last thing it said"))
        self.assertIn("the last thing it said", self.w._render())

    def test_settle_trims_the_duplicated_final_answer(self):
        self.w.on_progress(think.Progress("text", "Looking at the collector."))
        self.w.on_progress(think.Progress("tool", "Read: a.py"))
        self.w.on_progress(think.Progress("text", "The cursor is never read back."))
        self.w.settle("The cursor is never read back, so every pass re-reads "
                      "the whole window.")
        self.assertNotIn("The cursor is never read back", self.w._sent_text)
        self.assertIn("Looking at the collector", self.w._sent_text)

    def test_settle_trims_the_answer_even_when_it_is_the_only_prose(self):
        """The reply is sent right below; repeating it wastes the screen."""
        self.w.on_progress(think.Progress("tool", "Read: a.py"))
        self.w.on_progress(think.Progress("text", "Both words are **alpha** and beta."))
        self.w.settle("Both words are alpha and beta.")
        self.assertNotIn("alpha and beta", self.w._sent_text)
        self.assertIn("Read: a.py", self.w._sent_text)

    def test_settle_trims_a_reply_split_across_blocks(self):
        self.w.on_progress(think.Progress("tool", "Read: a.py"))
        self.w.on_progress(think.Progress("text", "First paragraph of the answer."))
        self.w.on_progress(think.Progress("text", "Second paragraph of it."))
        self.w.settle("First paragraph of the answer.\n\nSecond paragraph of it.")
        self.assertNotIn("paragraph", self.w._sent_text)

    def test_a_settled_turn_with_only_prose_shows_just_the_header(self):
        self.w.on_progress(think.Progress("text", "The answer is four."))
        self.w._publish()
        self.w.settle("The answer is four.")
        self.assertNotIn("four", self.w._sent_text)
        self.assertNotIn("thinking", self.w._sent_text)
        self.assertIn("done", self.w._sent_text)

    def test_the_header_says_done_when_settled(self):
        self.w.on_progress(think.Progress("tool", "Read: a.py"))
        self.w.settle("done")
        self.assertIn("done", self.w._sent_text)

    def test_steps_show_running_done_and_failed(self):
        with mock.patch.object(self.mod.time, "monotonic", return_value=1000.0):
            self.w.on_progress(think.Progress("tool", "Bash: Fetch the repo", tool="a"))
            self.w.on_progress(think.Progress("tool", "Bash: Run the tests", tool="b"))
            self.w.on_progress(think.Progress("tool", "Bash: Wait on the build", tool="c"))
        with mock.patch.object(self.mod.time, "monotonic", return_value=1001.0):
            self.w.on_progress(think.Progress("tool_done", "ok", tool="a"))
        with mock.patch.object(self.mod.time, "monotonic", return_value=1005.0):
            self.w.on_progress(think.Progress("tool_done", "error", tool="b"))
        with mock.patch.object(self.mod.time, "monotonic", return_value=1161.0):
            body = self.w._render()
        self.assertIn("\u2713 Bash: Fetch the repo\n", body)
        self.assertIn("\u2717 Bash: Run the tests \u00b7 5s", body)
        self.assertIn("Bash: Wait on the build \u00b7 running 2m 41s", body)
        self.assertIn("a step has run for 2m 41s", body)

    def test_a_settled_turn_does_not_call_an_open_step_running(self):
        self.w.on_progress(think.Progress("tool", "Bash: Wait on the build", tool="c"))
        self.w.settle("done")
        self.assertNotIn("running", self.w._sent_text)

    def test_a_turn_with_no_events_sends_nothing(self):
        """A two-second answer should not get a progress message at all."""
        self.w._finish()
        self.assertEqual(self.sent, [])


class AReplyHeldForBackgroundWork(unittest.TestCase):
    """A turn that answers, waits on a background task, and answers again has
    given two replies. think returns only the last `result`, so the first has
    to leave by another door or it survives only as transcript."""

    def test_a_surface_that_takes_it_gets_it_once(self):
        seen = []
        state = {"payload": {"result": "First half."}}
        think._offer_interim(state, lambda e: seen.append(e) or True)
        self.assertEqual([(e.kind, e.text) for e in seen], [("interim", "First half.")])
        state["payload"] = {"result": "Second half."}
        think._fold_interim(state)
        self.assertEqual(state["payload"]["result"], "Second half.")

    def test_a_caller_that_ignores_it_still_gets_the_words(self):
        for callback in (None, lambda e: None, lambda e: 1 / 0):
            state = {"payload": {"result": "First half."}}
            think._offer_interim(state, callback)
            state["payload"] = {"result": "Second half."}
            think._fold_interim(state)
            self.assertEqual(state["payload"]["result"], "First half.\n\nSecond half.")

    def test_the_held_reply_returned_on_timeout_is_not_doubled(self):
        state = {"payload": {"result": "Only answer."}}
        think._offer_interim(state, None)
        think._fold_interim(state)
        self.assertEqual(state["payload"]["result"], "Only answer.")

    def test_an_empty_held_result_is_nothing(self):
        seen = []
        state = {"payload": {"result": "  "}}
        think._offer_interim(state, seen.append)
        self.assertEqual(seen, [])
        self.assertFalse(state.get("held_texts"))


class TheBridgeSendsAnInterimReply(TheTranscript):
    def test_codex_commentary_stays_out_of_step_edits(self):
        for text in ("Checking now.", "Found it."):
            self.assertTrue(self.w.on_progress(think.Progress("commentary", text)))
            self.w.on_progress(think.Progress("tool", "Read files", tool=text))
            self.w._publish()
            self.w.on_progress(think.Progress("tool_done", "ok", tool=text))
        self.w.settle("Done.")
        bodies = [kw["text"] for _, kw in self.sent]
        for text in ("Checking now.", "Found it."):
            self.assertEqual(sum(text in body for body in bodies), 1)
        self.assertIn("✓ Read files", bodies[-1])

    def test_it_goes_out_as_a_reply_and_leaves_the_transcript(self):
        w = self.w
        w.on_progress(think.Progress("tool", "Agent: check postings"))
        w.on_progress(think.Progress("text", "**Here** is the first half."))
        self.assertIs(w.on_progress(think.Progress("interim", "**Here** is the first half.")), True)
        sends = [kw["text"] for m, kw in self.sent if m == "sendMessage"]
        self.assertTrue(any("<b>Here</b> is the first half." in t for t in sends))
        closed = [kw["text"] for m, kw in self.sent
                  if "Agent: check postings" in kw.get("text", "")][-1]
        self.assertNotIn("first half", closed)
        self.assertEqual(w._lines, [])
        self.assertIsNotNone(w._msg_id)
        w.on_progress(think.Progress("tool", "Bash: later"))
        self.assertNotIn("check postings", w._render())
        w._publish()
        self.assertEqual(len([m for m, _ in self.sent if m == "sendMessage"]), 2)
        self.assertIn("first half", self.sent[-1][1]["text"])
        self.assertIn("Bash: later", self.sent[-1][1]["text"])

    def test_the_same_reply_is_not_sent_twice(self):
        self.w.on_progress(think.Progress("interim", "The answer, held."))
        self.assertTrue(self.w.already_sent("The answer, held.\n"))
        self.assertFalse(self.w.already_sent("A different final answer."))
        self.assertFalse(self.w.already_sent(""))

    def test_no_empty_block_is_posted_before_it(self):
        self.w.on_progress(think.Progress("interim", "Straight to the point."))
        self.assertEqual(len([m for m, _ in self.sent if m == "sendMessage"]), 1)


class NarrationAsMessages(_Bridge):
    """What the model says between tool calls is sent as messages of its own."""

    NARRATION = "messages"

    def texts(self):
        return [kw["text"] for m, kw in self.sent if m == "sendMessage"]

    def test_text_followed_by_a_tool_call_is_sent_as_a_message(self):
        w = self.w
        w.on_progress(think.Progress("text", "Checking the collector first."))
        self.assertEqual(self.texts(), [])                       # held: it might be the answer
        w.on_progress(think.Progress("tool", "Read: a.py"))
        self.assertTrue(any("Checking the collector first." in t for t in self.texts()))
        w._publish()
        self.assertEqual(len(self.texts()), 1)
        self.assertEqual(w._render().count("Checking the collector"), 1)
        self.assertEqual(self.sent[-1][0], "editMessageText")
        self.assertEqual(self.sent[-1][1]["message_id"], w.message_ids[-1])
        self.assertIn("Read: a.py", w._render())

    def test_each_message_carries_its_following_tool_updates(self):
        w = self.w
        w.on_progress(think.Progress("text", "One."))
        w.on_progress(think.Progress("tool", "Bash: a"))
        w.on_progress(think.Progress("text", "Two."))
        w.on_progress(think.Progress("tool", "Bash: b"))
        w._publish()
        sends = [kw["text"] for m, kw in self.sent if m == "sendMessage"]
        self.assertEqual(len(sends), 2)
        self.assertTrue("One." in sends[0])
        self.assertTrue("Two." in sends[1])
        edits = {kw["message_id"]: kw["text"] for m, kw in self.sent
                 if m == "editMessageText"}
        self.assertIn("Bash: a", edits[1])
        self.assertNotIn("Bash: b", edits[1])
        self.assertIn("Two.", edits[2])
        self.assertIn("Bash: b", edits[2])
        self.assertNotIn("Bash: a", edits[2])

    def test_long_progress_keeps_formatted_narration_and_fits_utf16_limit(self):
        import html
        import re
        w = self.w
        prose = "**Checking** " + "x" * 3650
        w.on_progress(think.Progress("text", prose))
        w.on_progress(think.Progress("tool", "<command> " + "😀" * 2000))
        w._publish()
        rendered = self.sent[-1][1]["text"]
        self.assertIn("<b>Checking</b>", rendered)
        self.assertIn("x" * 3650, rendered)
        self.assertIn("earlier steps trimmed", rendered)
        plain = html.unescape(re.sub(r"<[^>]*>", "", rendered))
        self.assertLessEqual(len(plain.encode("utf-16-le")) // 2, 4096)
        self.assertEqual(len(self.texts()), 1)

    def test_multichunk_narration_edits_only_its_last_message(self):
        w = self.w
        w.on_progress(think.Progress("text", "😀" * 3900))
        w.on_progress(think.Progress("tool", "Read: last.py"))
        initial = len(self.texts())
        self.assertGreater(initial, 1)
        w._publish()
        self.assertEqual(len(self.texts()), initial)
        self.assertEqual(self.sent[-1][1]["message_id"], w.message_ids[-1])
        self.assertIn("last.py", self.sent[-1][1]["text"])

    def test_rendered_markdown_expansion_is_included_in_length_budget(self):
        w = self.w
        # Horizontal rules grow from three source characters to six displayed.
        w.on_progress(think.Progress("text", "---\n\n" * 750))
        w.on_progress(think.Progress("tool", "Read: " + "x" * 5000))
        w._publish()
        for method, params in self.sent:
            if method in ("sendMessage", "editMessageText"):
                self.assertLessEqual(w._display_units(params["text"]), 4096)

    def test_failed_interim_send_is_not_marked_as_delivered(self):
        self.set_api(lambda *args, **kw: {"ok": False})
        self.assertFalse(self.w.on_progress(think.Progress("interim", "Keep this reply.")))
        self.assertFalse(self.w.already_sent("Keep this reply."))

    def test_the_final_answer_is_not_sent_by_the_transcript(self):
        w = self.w
        w.on_progress(think.Progress("tool", "Read: a.py"))
        w.on_progress(think.Progress("text", "The answer is four."))
        w.settle("The answer is four.")
        self.assertFalse(any("answer is four" in t.lower() for t in self.texts()))
        self.assertIsNone(w._pending)

    def test_a_failed_turn_does_not_lose_what_it_last_said(self):
        w = self.w
        w.on_progress(think.Progress("text", "I was about to try the second approach."))
        w.settle("", stopped=True)
        self.assertTrue(any("second approach" in t for t in self.texts()))

    def test_a_block_that_is_not_the_answer_is_still_sent_at_the_end(self):
        w = self.w
        w.on_progress(think.Progress("text", "Let me look into that."))
        w.settle("Here is something quite different.")
        self.assertTrue(any("Let me look into that." in t for t in self.texts()))

    def test_two_blocks_in_a_row_send_the_first(self):
        w = self.w
        w.on_progress(think.Progress("text", "First thing."))
        w.on_progress(think.Progress("text", "Second thing."))
        self.assertTrue(any("First thing." in t for t in self.texts()))
        self.assertFalse(any("Second thing." in t for t in self.texts()))

    def test_a_draft_sent_back_by_the_stop_hook_is_never_sent(self):
        # 13 Nov 2026: the prose hook refused a reply, the rewrite followed,
        # and the bridge sent both because the rewrite looked like a second block.
        w = self.w
        w.on_progress(think.Progress("text", "You're right about the draft."))
        w.on_progress(think.Progress("retract", "Stop hook feedback: ..."))
        w.on_progress(think.Progress("text", "The rewritten answer."))
        w.settle("The rewritten answer.")
        self.assertFalse(any("right about the draft" in t for t in self.texts()))

    def test_reasoning_stays_in_the_block(self):
        w = self.w
        w.on_progress(think.Progress("reasoning", "Weighing two options."))
        self.assertEqual(self.texts(), [])
        self.assertIn("Weighing two options.", w._render())

    def test_thinking_with_words_is_sent_at_once_after_what_came_before(self):
        w = self.w
        w.on_progress(think.Progress("text", "Looking at the file."))
        w.on_progress(think.Progress("thinking", "It is the web export, not the CAD."))
        self.assertEqual([t for t in self.texts()], ["Looking at the file.", "It is the web export, not the CAD."])

    def test_thinking_can_stay_in_the_block_or_be_dropped(self):
        w = self.w
        with mock.patch.object(self.mod.config, "get", lambda key, default=None: "transcript" if key == "telegram.thinking" else default):
            w.on_progress(think.Progress("thinking", "Kept in the block."))
        self.assertEqual(self.texts(), [])
        self.assertIn("Kept in the block.", w._render())
        with mock.patch.object(self.mod.config, "get", lambda key, default=None: "off" if key == "telegram.thinking" else default):
            w.on_progress(think.Progress("thinking", "Dropped."))
        self.assertNotIn("Dropped.", w._render())

    def test_an_interim_reply_is_not_sent_twice(self):
        w = self.w
        w.on_progress(think.Progress("tool", "Agent: x"))
        w.on_progress(think.Progress("text", "First half, held."))
        w.on_progress(think.Progress("interim", "First half, held."))
        self.assertEqual(len([t for t in self.texts() if "First half, held." in t]), 1)

    def test_the_setting_chooses_the_mode(self):
        self.assertEqual(self.mod.Working(Address("telegram", 1)).narration, "messages")


class TypingIndicator(unittest.TestCase):
    """The General topic carries no thread id, but its indicator needs one."""

    def _typing(self, chat_id, thread_id=None, responses=()):
        surface = harness.telegram(self)
        calls, replies = [], list(responses)

        def api(method, **params):
            calls.append((method, params.get("message_thread_id")))
            return replies.pop(0) if replies else {"ok": True}

        surface.api = api
        return working_mod.Working(Address("telegram", chat_id, thread_id)), calls

    def test_general_topic_is_addressed_explicitly(self):
        w, calls = self._typing(-100)
        w._send_typing()
        self.assertEqual(calls, [("sendChatAction", 1)])

    def test_a_named_topic_keeps_its_own_id(self):
        w, calls = self._typing(-100, thread_id=9)
        w._send_typing()
        self.assertEqual(calls, [("sendChatAction", 9)])

    def test_a_direct_chat_sends_no_id(self):
        w, calls = self._typing(42)
        w._send_typing()
        self.assertEqual(calls, [("sendChatAction", None)])

    def test_a_group_without_general_falls_back_and_stops_trying(self):
        w, calls = self._typing(-100, responses=[{"ok": False, "error_code": 400}])
        w._send_typing()
        w._send_typing()
        self.assertEqual(calls, [("sendChatAction", 1), ("sendChatAction", None),
                                 ("sendChatAction", None)])


class CodexReasoningIsNotAMessage(unittest.TestCase):
    def test_reasoning_items_have_their_own_kind(self):
        seen = []
        state: dict = {}
        for item in ({"type": "reasoning", "text": "Thinking about it."}, {"type": "agent_message", "text": "Done."}):
            think._handle_codex_line(json.dumps({"type": "item.completed", "item": {"id": "i", **item}}), state, seen.append)
        self.assertEqual([(e.kind, e.text) for e in seen], [("reasoning", "Thinking about it."), ("text", "Done.")])


class StaleNotificationResult(unittest.TestCase):
    """A resumed session answers a notification the last process left before
    it reads the new prompt. That result is not this run's answer."""

    def _feed(self, state, **result):
        think._handle_stream_line(json.dumps({"type": "result", **result}),
                                  state, None)

    def test_a_drained_notification_does_not_end_the_turn(self):
        state: dict = {"held_payload": None}
        self._feed(state, origin={"kind": "task-notification"}, result="", num_turns=0)
        self.assertIsNone(state.get("payload"))
        self._feed(state, result="the answer", num_turns=4)
        self.assertEqual(state["payload"]["result"], "the answer")

    def test_a_notification_after_a_held_answer_still_counts(self):
        """This run's own background task finishing is the real end."""
        state: dict = {"held_payload": {"result": "waiting"}}
        self._feed(state, origin={"kind": "task-notification"}, result="done")
        self.assertEqual(state["payload"]["result"], "done")


if __name__ == "__main__":
    unittest.main()


class SilentThinkingIsShownAsThinking(_Bridge):
    """1 Dec 2026: a request thought for 5m 30s with no words, the header said
    "nothing new", and the user stopped a turn that was working."""

    def test_the_parser_passes_the_token_count_on(self):
        seen: list = []
        line = json.dumps({"type": "system", "subtype": "thinking_tokens",
                           "estimated_tokens": 32800, "estimated_tokens_delta": 100})
        think._handle_stream_line(line, {}, seen.append)
        self.assertEqual([(e.kind, e.text) for e in seen], [("thinking_tokens", "32800")])

    def _pin(self) -> float:
        """A start time whose sums with whole seconds are exact.

        The tests used the real monotonic clock as t0. On a freshly booted
        GitHub runner it reads about 50 to 200 seconds, so t0 + 120 often
        crosses a power of two, rounds, and (t0 + 120) - t0 comes out as
        119.99999999999997. The header truncates to whole seconds and showed
        "1m 59s": about one run in six per test, which failed CI on 4, 6 and
        8 December 2026. Here the clock reads millions of seconds and it
        almost never happens, so it never showed locally.
        """
        self.w._last_event = 1000.0
        return self.w._last_event

    def _think(self, at: float, tokens: int):
        with mock.patch.object(self.mod.time, "monotonic", return_value=at):
            self.w.on_progress(think.Progress("thinking_tokens", str(tokens)))

    def _head(self, at: float) -> str:
        with mock.patch.object(self.mod.time, "monotonic", return_value=at):
            return self.w._render()

    def test_a_long_think_says_thinking_not_nothing_new(self):
        self.w.on_progress(think.Progress("tool", "Bash: herald search"))
        t0 = self._pin()
        for s in range(0, 331, 1):
            self._think(t0 + 5 + s, 50 + 100 * s)
        head = self._head(t0 + 335)
        self.assertIn("thinking for 5m 30s (~33.0k tokens)", head)
        self.assertNotIn("nothing new", head)
        self.assertNotIn("thinking_tokens", head)
        self.assertNotIn("33050", head)  # a count is not narration

    def test_a_short_think_adds_nothing(self):
        t0 = self._pin()
        self._think(t0 + 1, 50)
        self._think(t0 + 10, 900)
        self.assertNotIn("thinking for", self._head(t0 + 11))

    def test_counts_that_stop_arriving_fall_back_to_nothing_new(self):
        t0 = self._pin()
        for s in range(0, 40):
            self._think(t0 + s, 100 * s)
        head = self._head(t0 + 120)
        self.assertNotIn("thinking for", head)
        self.assertIn("waiting on the model for 2m 0s", head)

    def test_saying_something_ends_the_stretch(self):
        t0 = self._pin()
        for s in range(0, 40):
            self._think(t0 + s, 100 * s)
        with mock.patch.object(self.mod.time, "monotonic", return_value=t0 + 41):
            self.w.on_progress(think.Progress("tool", "Write: index.html"))
        self.assertNotIn("thinking for", self._head(t0 + 42))

    def test_a_long_think_opens_the_block_promptly(self):
        t0 = self._pin()
        self._think(t0 + 1, 50)
        self.assertFalse(self.w._dirty)
        self._think(t0 + 25, 5000)
        self.assertTrue(self.w._dirty)


class Subagents(unittest.TestCase):
    """A subagent's work is its own, not the main session's (9 Dec 2026).

    The events are shaped like `claude -p` 2.1.339's: subagent messages carry
    `parent_tool_use_id`, and a background agent reports by task_notification.
    """

    LAUNCH = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "toolu_A", "name": "Agent",
         "input": {"description": "probe echo", "prompt": "a long prompt " * 20}}]}}

    def feed(self, *events):
        seen, state = [], {}
        for e in events:
            think._handle_stream_line(json.dumps(e), state, seen.append)
        return seen, state

    def test_subagent_events_are_tagged_and_kept_out_of_the_main_stream(self):
        seen, state = self.feed(
            self.LAUNCH,
            {"type": "user", "tool_use_result": {"isAsync": True},
             "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_A", "content": "launched"}]}},
            {"type": "system", "subtype": "task_started", "task_type": "local_agent",
             "tool_use_id": "toolu_A", "description": "probe echo"},
            {"type": "assistant", "parent_tool_use_id": "toolu_A", "task_description": "probe echo",
             "message": {"usage": {"input_tokens": 5}, "content": [
                 {"type": "text", "text": "Running it."},
                 {"type": "tool_use", "id": "toolu_B", "name": "Bash", "input": {"command": "echo hi"}}]}},
            {"type": "user", "parent_tool_use_id": "toolu_A",
             "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_B", "content": "hi"}]}},
            {"type": "system", "subtype": "task_notification", "tool_use_id": "toolu_A",
             "status": "completed", "summary": "It printed hi."},
        )
        self.assertEqual([(e.kind, e.agent) for e in seen], [
            ("tool", None), ("agent_start", "toolu_A"), ("tool_done", None),
            ("agent_text", "toolu_A"), ("agent_tool", "toolu_A"), ("agent_tool_done", "toolu_A"),
            ("agent_done", "toolu_A")])
        self.assertEqual(seen[0].text, "Agent: probe echo")
        self.assertEqual(seen[-1].text, "It printed hi.")
        self.assertIsNone(state.get("last_assistant_usage"))
        self.assertEqual(state.get("round_trips"), 1)

    def test_the_context_size_is_reported_when_it_changes(self):
        def call(n, **extra):
            return dict(type="assistant", message={"usage": {"input_tokens": 5, "cache_read_input_tokens": n}, "content": []}, **extra)
        seen, _ = self.feed(call(100), call(100), call(9000, parent_tool_use_id="toolu_A"), call(200),
                            dict(type="assistant", message={"usage": {"input_tokens": 0}, "content": []}))
        sizes = [json.loads(e.text) for e in seen if e.kind == "context"]
        self.assertEqual(sizes, [{"tokens": 105, "window": None}, {"tokens": 205, "window": None}],
                         "once per change, never a subagent's")

    def test_a_foreground_agent_finishes_with_its_tool_result(self):
        seen, _ = self.feed(self.LAUNCH, {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_A", "content": "Report."}]}})
        self.assertEqual([e.kind for e in seen], ["tool", "agent_start", "agent_done", "tool_done"])
        self.assertEqual(seen[-2].text, "Report.")

    def test_a_command_that_ends_while_the_model_works_is_no_wake(self):
        task = [dict(type="system", subtype="task_started", task_id="x", task_type="local_bash", description="Check build"),
                dict(type="system", subtype="task_notification", task_id="x", status="completed")]
        said = dict(type="assistant", message={"content": []})
        for before in ([], [dict(type="result", result="Waiting."), said]):
            seen, _ = self.feed(*before, *task)
            self.assertEqual([e for e in seen if e.kind == "wake"], [])

    def test_named_background_command_wakes_once_without_log_output(self):
        seen, _ = self.feed(dict(type="result", result="Waiting for the build."), dict(type="system", subtype="task_started", task_id="x",
                                 task_type="local_bash", description="Check build"),
                            dict(type="system", subtype="task_notification", task_id="x",
                                 status="completed", summary="private log line"))
        self.assertEqual([(e.kind, e.text) for e in seen], [("wake", "Completed: Check build")])

    def test_a_monitor_notification_is_not_an_agent(self):
        seen, _ = self.feed({"type": "system", "subtype": "task_notification",
                             "tool_use_id": "toolu_M", "status": "completed", "summary": "x"})
        self.assertEqual(seen, [])


class SubagentCards(_Bridge):
    NARRATION = "messages"

    def test_one_card_per_subagent_threaded_and_silent(self):
        P = think.Progress
        self.w.on_progress(P("tool", "Agent: probe echo"))
        self.w._publish()
        self.w.on_progress(P("agent_start", "probe echo", agent="A"))
        self.w.on_progress(P("agent_text", "Running it.", agent="A"))
        self.w.on_progress(P("agent_tool", "Bash: echo hi", agent="A"))
        self.w.on_progress(P("agent_done", "It printed hi.", agent="A"))
        sends = [kw for m, kw in self.sent if m == "sendMessage"]
        self.assertEqual(len(sends), 2)          # the main block and one card
        card = sends[1]
        self.assertTrue(card["disable_notification"])
        self.assertEqual(card["reply_parameters"]["message_id"], 1)
        self.assertIn("Subagent: probe echo", card["text"])
        final = [kw for m, kw in self.sent if m == "editMessageText" and kw["message_id"] == 2][-1]
        self.assertIn("done", final["text"])
        self.assertIn("<blockquote expandable>It printed hi.</blockquote>", final["text"])
        self.assertNotIn("Running it.", self.w._render())   # not in the main transcript

    def test_an_unfinished_card_is_closed_with_the_turn(self):
        self.w.on_progress(think.Progress("agent_start", "slow", agent="A"))
        self.w.settle("Done.")
        last = [kw for m, kw in self.sent if kw.get("text", "").startswith("<b>Subagent")][-1]
        self.assertIn("ended with the turn", last["text"])


class BackgroundCommand(unittest.TestCase):
    def test_only_targeted_foreground_shell_and_confirmed_reply(self):
        import queue
        import time

        commands = think._ClaudeCommands()
        commands.observe(dict(type="assistant", message=dict(content=[
            dict(type="tool_use", id=key, name=name, input=dict(run_in_background=bg))
            for key, name, bg in [("a", "Bash", False), ("b", "Bash", False),
                                  ("c", "Read", False), ("d", "Bash", True)]])))
        self.assertEqual(set(commands.foreground), {"a", "b"})
        commands.observe(dict(type="system", subtype="task_started", tool_use_id="a"))
        self.assertTrue(commands.foreground["a"].is_set())
        answer = queue.SimpleQueue()
        proc = mock.Mock()
        commands.requests.put(("a", time.monotonic() + 5, answer))
        commands.flush(proc)
        request = json.loads(proc.stdin.write.call_args.args[0])
        self.assertEqual(request["request"], dict(subtype="background_tasks", tool_use_id="a"))
        self.assertTrue(answer.empty())
        commands.observe(dict(type="control_response", response=dict(
            request_id=request["request_id"], subtype="success", response=dict(backgrounded=True))))
        self.assertTrue(answer.get_nowait())
        self.assertEqual(set(commands.foreground), {"b"})
        commands.requests.put(("b", time.monotonic() + 5, answer))
        commands.observe(dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="b")])))
        commands.flush(proc)
        self.assertFalse(answer.get_nowait())
        proc.stdin.write.assert_called_once()
