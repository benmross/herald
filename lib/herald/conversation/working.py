"""A running turn, shown while it runs, on whatever surface it came from.

A turn here runs anywhere from two seconds to twenty minutes, and the thing
that was broken was never the waiting -- it was not being able to tell a slow
answer from a dead one, and not being able to see any of the reasoning that a
terminal shows for free.

Two mechanisms, doing different jobs:

**The typing indicator** is the liveness signal. It expires after about five
seconds on Telegram, so refreshing it *is* the proof this process is alive,
and it vanishes on its own if the process dies.

**The progress block** is the transcript. Until 10 September 2026 this posted
a fresh "still on it, now: Read: foo.py" every two minutes, which buried the
conversation in status lines and threw away the interesting half -- the
sentences the model writes between tool calls. Those arrive as progress
events alongside the tool calls, accumulate into one structured `Progress`,
and the surface shows it (Telegram edits one message; the app shows rows).
A surface with `progress_under_reply` continues the block beneath the last
interim reply, so an update does not send a second message.

Updates are rate-limited and only happen when the rendering changed: Telegram
rejects an edit to identical content, and hammering edits earns a 429.
"""
from __future__ import annotations

import json
import re
import sys
import threading
import time
import uuid

from .. import config, nativetools, outbox, tgturns
from ..surfaces import Address, AgentProgress, MessageRef, Progress, Step, SurfaceError

TYPING_REFRESH = 4         # Telegram clears the typing indicator after ~5s
# The live transcript: how long before the first one appears, how often it may
# be edited after that. The delay exists so a two-second answer never gets a
# progress message at all.
PROGRESS_AFTER_SECONDS = 6
HOLD_SECONDS = 120         # a turn nobody asked for shows nothing sooner; it may have nothing to say
PROGRESS_EDIT_SECONDS = 4
# A turn can go minutes without an event: a slow or retried model request, or
# a tool that runs long. The block used to be edited only when something new
# arrived, so its clock froze too, and a working turn looked exactly like a
# hung one (14 Nov 2026: three minutes in one model request, then a wait loop
# whose command was failing silently, until the user stopped it). The header
# now keeps time on its own and says how long nothing has happened.
PROGRESS_REFRESH_SECONDS = 30
QUIET_NOTE_SECONDS = 60
# A model can also think for minutes before it says or runs anything, and its
# thinking blocks carry no words. Claude Code still reports a running token
# count about once a second, so the header says the turn is thinking instead
# of "nothing new" (1 Dec 2026: 5m 30s of thinking read as a hang and was
# stopped). The note appears once a stretch has run this long, and lapses
# back to "nothing new" if the counts stop arriving.
THINKING_NOTE_SECONDS = 20
WORKER_OUTPUT = 16_000     # characters of one worker call's output kept for its timeline
THINKING_STALE_SECONDS = 15
TOOL_BULLET = "‣"      # a single right-pointing bracket
# A step's state, once its result is back. Before 10 Dec 2026 every step
# looked the same whether it had returned in a second or had been running for
# twenty minutes. A running step now says how long it has run, a finished one
# how long it took, and the header names what the turn is waiting on.
TOOL_DONE = "✓"
TOOL_FAILED = "✗"
STEP_TIME_SECONDS = 2        # finished steps quicker than this show no time
#: Card updates are slower than the main block's: several agents run at once.
AGENT_EDIT_SECONDS = 8


def _clock(seconds: int) -> str:
    return f"{seconds}s" if seconds < 60 else f"{seconds // 60}m {seconds % 60}s"


def _core():
    from . import core
    return core


class AgentCard:
    """One subagent, shown as one message that is updated as it works.

    A subagent's narration used to reach the topic as ordinary messages, so a
    turn with two agents read as three sessions talking at once (9 Dec 2026).
    Its work now lives in a single card, sent silently beneath the turn's
    progress block so it is visibly part of that turn.
    """

    def __init__(self, description: str):
        self.description = description or "subagent"
        self.started = time.monotonic()
        self.ended: float | None = None
        self.status = "working"
        self.lines: list[str] = []
        self.steps = 0
        self.report = ""
        self.msg_id = None
        self.reply_to = None
        self.sent_text = ""
        self.dirty = True
        self.last_edit = 0.0

    def state(self) -> AgentProgress:
        return AgentProgress(self.description, self.status,
                             (self.ended or time.monotonic()) - self.started,
                             self.steps, list(self.lines), self.report)


class Working:
    """One progress block per turn, updated as the turn runs."""

    def __init__(self, address: Address, *, surface=None, narration: str | None = None,
                 private: bool = False, turn: str | None = None, hold: bool = False):
        from .. import surfaces
        self.address = address
        self.surface = surface or surfaces.get(address.surface)
        self.private = private
        caps = self.surface.capabilities
        # "messages": what the model says between tool calls goes out as its own
        # message, in order, the moment a tool call shows it was not the answer.
        # "transcript": it accumulates in the one block (the old way).
        self.narration = narration or config.get("telegram.narration", "messages")
        self._attach = bool(caps.progress_under_reply)
        self._tool_detail = bool(caps.tool_calls)
        self._pending: str | None = None     # a text block not yet known to be narration
        self.started = time.monotonic()
        # Messages of an internal turn kept back until it is due or ends (silence.py).
        self._held: list[tuple] | None = [] if hold else None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._lock = threading.Lock()
        self._publish_lock = threading.RLock()  # serialize message sends/edits
        self._lines: list[str] = []       # transcript, newest last
        self._latest = ""                 # the most recent tool call
        self._steps = 0                   # tool calls seen so far this turn
        self._dirty = False
        self._msg_id = None
        self._anchor = ""                 # Markdown of the reply above its progress
        self._sent_text = ""
        self._last_edit = 0.0
        self._last_event = self.started   # the latest narration or tool call
        self._thinking_since: float | None = None  # this stretch of thinking
        self._thinking_last = 0.0         # when its latest token count arrived
        self._thinking_tokens = 0
        self._thinking_shown = False
        self._settled = False
        self._finished_failed = False
        self._sent_replies: list[str] = []   # interim replies already sent
        self.message_ids: list = []          # everything this turn has posted
        self.journal_root: str | None = None
        # Groups this turn's status, tool calls and reply for a surface.
        self.turn = turn or uuid.uuid4().hex[:16]
        self._segment = 0                    # text segments emitted so far (event stream)
        self._pending_seg: int | None = None  # the held text block's segment
        self._reuse_seg: int | None = None    # a held block that became (part of) a reply
        self._reply_segs: dict[str, int] = {}  # interim replies' segments, by _key(text)
        self.answer_segment: int | None = None
        self.last_segment: int | None = None
        self.context: dict | None = None      # {tokens, window} as of the last model call
        self.window: int | None = None        # the model's context window, when the engine does not say mid-turn
        self.todos: list = []                 # the latest plan, for the context panel
        self._agent_steps: dict[str, int] = {}
        self._worker_said = ""                # a managed worker's latest text
        self._worker_calls: dict[str, str] = {}  # its calls' summaries, until their input arrives
        self._thinking_emitted = 0.0
        self._agents: dict[str, AgentCard] = {}  # subagents, by their Agent call
        # Steps whose call id is known: id -> [line index, started, ended, ok]
        self._tools: dict[str, list] = {}

    @property
    def key(self) -> str:
        return self.address.key

    def _save_messages(self):
        if self.journal_root:
            tgturns.progress(self.journal_root, self.surface.scope(self.address), self.message_ids)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=3)
        # settle() is the normal path and knows what the answer was. This is
        # the backstop for the paths that never reach it.
        if not self._settled:
            self.release()
            self._finish(failed=exc[0] is not None)
        return False

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def _is_private(self) -> bool:
        return self.private or _core().is_private(self.key)

    # -- the turn event stream (surfaces.model.EVENTS) -------------------------
    def emit(self, type_: str, **data) -> None:
        if self.surface.capabilities.events:
            if type_ in ("tool.started", "tool.finished") and "agent" in data:
                data["parent"] = data["agent"]      # the timeline contract's name for it
            _core().emit(self.address, type_, self.turn, **data)

    def text_event(self, markdown: str, *, interim: bool, agent: str | None = None,
                   segment: int | None = None) -> int:
        """One text segment of the turn, in order. Returns its number. A
        segment given again (a held block that turned out to be the answer,
        or an interim reply that grew from it) replaces what it showed."""
        if segment is None:
            segment = self._segment
            self._segment += 1
        self.emit("text", segment=segment, markdown=markdown, interim=interim,
                  **({"agent": agent} if agent else {}))
        return segment

    def _take_reuse(self) -> int | None:
        with self._lock:
            seg, self._reuse_seg = self._reuse_seg, None
        return seg

    def answer_event(self, markdown: str) -> int:
        """The turn's answer as its last text segment. A held block the answer
        repeats keeps its segment id, so the client replaces it in place."""
        seg = self.text_event(markdown, interim=False, segment=self._take_reuse())
        self.answer_segment = seg
        return seg

    def segment_for(self, reply: str) -> int | None:
        """The segment an interim reply was shown as (a turn whose answer went
        out before its background work finished)."""
        return self._reply_segs.get(self._key(reply))

    def _detail_events(self, detail: str) -> None:
        """A structured tool call: its full input and output for the timeline,
        plus the files it wrote and the plan it keeps."""
        try:
            info = json.loads(detail)
        except ValueError:
            return
        tool_id, name, state = str(info.get("id") or ""), info.get("name"), info.get("state")
        agent = info.get("agent") or None
        if not tool_id:
            return
        if state == "running":
            from .. import think
            action = {"can_background": True} if name == "Bash" and think.can_background(self.key, tool_id) else {}
            self.emit("tool.started", id=tool_id, agent=agent, name=name, input=info.get("input"), **action)
            raw = info.get("input")
            for path, action in _changed_files(name, raw):
                self.emit("files", path=path, action=action, **({"agent": agent} if agent else {}))
            try:
                args = json.loads(raw) if isinstance(raw, str) else (raw or {})
            except ValueError:
                args = {}
            if not isinstance(args, dict):
                return
            if name == "TodoWrite" and isinstance(args.get("todos"), list):
                items = [{"text": t.get("content") or t.get("activeForm") or "",
                          "state": _todo_state(t.get("status"))}
                         for t in args["todos"] if isinstance(t, dict)]
                if not agent:
                    self.todos = items
                self.emit("todos", items=items, **({"agent": agent} if agent else {}))
        else:
            self.emit("tool.finished", id=tool_id, agent=agent, name=name,
                      state="error" if state == "error" else "ok",
                      ms=info.get("ms"), output=info.get("output"))

    def on_progress(self, event) -> bool | None:
        """Passed straight to think.think() as on_progress=.

        Called from the thread reading the CLI's stream-json output, which is
        already flowing, so nothing here costs time or tokens. `event` is a
        `think.Progress`: narration or a tool call.
        """
        kind = getattr(event, "kind", "tool")
        text = getattr(event, "text", str(event))
        if not text:
            return
        if kind == "wake":
            return self.emit("wake", text=text)
        if kind == 'session':
            return  # handled by the turn's durable session callback
        if kind == "tool_detail":
            if self._tool_detail and not self._is_private():
                nativetools.record(self.address.chat, self.address.thread, self.turn, text)
                try:
                    self.surface.tool_detail(self.address, self.turn, text)
                except Exception:  # noqa: BLE001 -- a detail view never fails a turn
                    pass
                self._detail_events(text)
            return
        if kind == "thinking_tokens":
            return self._note_thinking(text)
        if kind == "context":
            size = json.loads(text)
            self.context = {"tokens": size["tokens"], "window": size.get("window") or self.window}
            return self.emit("context", **self.context)
        if kind == "plan":
            return self._plan(text)
        if kind.startswith("agent_"):
            return self._agent_event(kind, getattr(event, "agent", None) or "", text,
                                     getattr(event, "tool", None))
        if kind == "tool_done":
            self._last_event = time.monotonic()
            ms = None
            with self._lock:
                entry = self._tools.get(getattr(event, "tool", None) or "")
                if entry is not None and entry[2] is None:
                    entry[2], entry[3], self._dirty = time.monotonic(), text != "error", True
                    ms = int((entry[2] - entry[1]) * 1000)
            self.emit("tool.finished", id=getattr(event, "tool", None), agent=None,
                      state="error" if text == "error" else "ok", ms=ms)
            return
        self._last_event = time.monotonic()
        with self._lock:
            # Anything it says or runs ends the stretch of silent thinking.
            self._thinking_since, self._thinking_shown = None, False
        if kind == "retract":
            # A Stop hook sent the held draft back for a rewrite. It was never
            # narration; the rewrite that follows is the answer.
            with self._lock:
                self._pending = None
            return
        if kind == "commentary":
            # A wake holds chat messages until the silence decision. The
            # timeline is already live, so give commentary its place now,
            # before the next tool or answer can take it.
            seg = self.text_event(text, interim=True)
            return self._post(text, attach=False, segment=seg)
        if kind == "interim":
            self._drop_pending(text)
            return self._interim(text)
        if kind == "thinking":
            # A thinking block that came with words. They are not the turn's
            # answer, so there is nothing to hold: say them now, in order.
            mode = config.get("telegram.thinking", "messages")
            if mode == "off":
                self.emit("thinking", text=text)
                return
            if mode == "messages" and self.narration == "messages":
                self.emit("thinking", text=text)
                self._flush_pending()
                self._post(text, segment=False)
                return
            kind = "reasoning"   # into the block, and a thinking event below
        if self.narration == "messages" and kind == "text":
            # The turn's last text block is its answer, which the caller sends
            # itself, so a block is held until something follows it. A tool call
            # or another block means it was narration: say it now, as a message.
            self._flush_pending()
            # Shown on a timeline at once; the same segment is replaced if it
            # turns out to be the answer (see answer_event).
            seg = self.text_event(text, interim=True)
            with self._lock:
                self._pending, self._pending_seg = text, seg
            return
        if kind == "tool":
            self._flush_pending()
            self.emit("tool.started", id=getattr(event, "tool", None), agent=None, summary=text)
        elif kind in ("text", "reasoning"):
            # Transcript mode, or a reasoning summary: it stays in the block,
            # and is still a segment of the turn's timeline.
            if kind == "reasoning":
                self.emit("thinking", text=text)
            else:
                self.text_event(text, interim=True)
        with self._lock:
            if kind in ("text", "reasoning"):
                self._lines.append(text)
            else:
                self._steps += 1
                self._latest = text
                tool_id = getattr(event, "tool", None)
                if tool_id:
                    self._tools[tool_id] = [len(self._lines), time.monotonic(), None, True]
                self._lines.append(f"{TOOL_BULLET} {text}")
            self._dirty = True

    def _agent_event(self, kind: str, agent: str, text: str, tool: str | None = None) -> None:
        """A subagent's step, kept on its card and out of the main transcript.
        It still counts as activity, so the header does not call it quiet."""
        self._last_event = time.monotonic()
        self._agent_stream(kind, agent, text, tool)
        if kind == "agent_tool_done":
            return
        with self._lock:
            card = self._agents.get(agent)
            if card is None:
                card = self._agents[agent] = AgentCard(text if kind == "agent_start" else "")
                card.reply_to = self._msg_id
            if kind == "agent_text":
                card.lines.append(text)
            elif kind == "agent_tool":
                card.steps += 1
                card.lines.append(f"{TOOL_BULLET} {text}")
            elif kind == "agent_done":
                failed = any(text.startswith(w) for w in ("failed", "killed", "stopped", "error"))
                card.status = "stopped" if failed else "done"
                card.report = text
                card.ended = time.monotonic()
            card.dirty = True
        if kind in ("agent_start", "agent_done"):
            self._publish_agent(card)

    @property
    def shows_tool_calls(self) -> bool:
        return self._tool_detail

    def worker_event(self, event, agent: str) -> None:
        """One progress event of a managed worker, shown as the same event of
        a conversation's own turn would be: what it writes between tool calls,
        its calls in full and its thinking. Claude's narration arrives as
        "text", which was dropped until 24 Dec 2026, so a Claude worker's
        transcript was a list of commands with no words."""
        kind, text = event.kind, event.text
        if not text:
            return
        if kind == "wake":
            return self.emit("wake", text=text, parent=agent)
        if kind == "tool_detail":
            return self._worker_detail(text, agent)
        if kind in ("thinking", "reasoning", "thinking_tokens"):
            return self._worker_thinking(kind, text, agent)
        if kind not in ("tool", "tool_done", "text", "commentary", "interim"):
            return
        self._thinking_since = None
        if kind in ("tool", "tool_done"):
            if kind == "tool" and event.tool:
                self._worker_calls[event.tool] = text
            self._agent_event("agent_" + kind, agent, text, event.tool)
        else:
            # A reply held for background work repeats the text before it.
            if kind == "interim" and text.strip() == self._worker_said:
                return
            self._worker_said = text.strip()
            self._agent_event("agent_text", agent, text)
        self._publish_agents()

    def _worker_detail(self, detail: str, agent: str) -> None:
        if not self._tool_detail or self._is_private():
            return
        try:
            info = json.loads(detail)
        except ValueError:
            return
        tool = str(info.get("id") or "")
        if not tool:
            return
        if info.get("state") == "running":
            from .. import think
            action = ({"can_background": True} if info.get("name") == "Bash"
                      and think.can_background("agent-" + agent.removeprefix("managed-"), tool) else {})
            self.emit("tool.started", id=tool, agent=agent, name=info.get("name"),
                      summary=self._worker_calls.pop(tool, None), input=info.get("input"), **action)
            return
        output = info.get("output") or ""
        if len(output) > WORKER_OUTPUT:
            output = output[:WORKER_OUTPUT] + f"\n[{len(output) - WORKER_OUTPUT} more characters]"
        self.emit("tool.finished", id=tool, agent=agent, name=info.get("name"),
                  state="error" if info.get("state") == "error" else "ok", ms=info.get("ms"), output=output)

    def _worker_thinking(self, kind: str, text: str, agent: str) -> None:
        """Its own event type: an app from before it would draw a "thinking"
        event with an agent in the conversation instead of the worker's view."""
        if kind != "thinking_tokens":
            self._thinking_since = None
            self.emit("agent.thinking", id=agent, text=text)
            return
        now = time.monotonic()
        if self._thinking_since is None:
            self._thinking_since = now
        if now - self._thinking_emitted >= 10:
            self._thinking_emitted = now
            self.emit("agent.thinking", id=agent, seconds=int(now - self._thinking_since))

    def _agent_stream(self, kind: str, agent: str, text: str, tool: str | None = None) -> None:
        if not self.surface.capabilities.events:
            return
        if tool and self._tool_detail and agent.startswith("managed-"):
            return      # sent once, in full, by _worker_detail
        if kind == "agent_start":
            self.emit("agent.started", id=agent, description=text)
        elif kind == "agent_tool":
            n = self._agent_steps.get(agent, 0) + 1
            self._agent_steps[agent] = n
            from .. import think
            key = "agent-" + agent[8:] if agent.startswith("managed-") else self.key
            action = {"can_background": True} if tool and think.can_background(key, tool) else {}
            self.emit("tool.started", id=tool or f"{agent}#{n}", agent=agent, summary=text, **action)
        elif kind == "agent_tool_done":
            if tool:
                self.emit("tool.finished", id=tool, agent=agent, state="error" if text == "error" else "ok")
        elif kind == "agent_text":
            self.text_event(text, interim=True, agent=agent)
        elif kind == "agent_done":
            failed = any(text.startswith(w) for w in ("failed", "killed", "stopped", "error"))
            self.emit("agent.finished", id=agent, state="stopped" if failed else "done", report=text)

    def _publish_agent(self, card: AgentCard, *, force: bool = False) -> None:
        with self._publish_lock:
            state = card.state()
            text = self.surface.render_agent(state)
            if text == card.sent_text:
                card.dirty = False
                return
            ref = MessageRef(self.address, card.msg_id) if card.msg_id is not None else None
            under = MessageRef(self.address, card.reply_to) if card.reply_to else None
            try:
                got = self.surface.agent(self.address, self.turn, state, ref, under)
            except SurfaceError:
                got = None
            if got is not None:
                if card.msg_id is None and got.id is not None:
                    card.msg_id = got.id
                    self.message_ids.append(got.id)
                    self._save_messages()
                card.sent_text, card.dirty = text, False
            card.last_edit = time.monotonic()

    def _publish_agents(self, *, final: bool = False) -> None:
        with self._lock:
            cards = list(self._agents.values())
        now = time.monotonic()
        for card in cards:
            if final and card.status == "working":
                # The turn ended without the agent reporting back.
                card.status, card.ended, card.dirty = "ended with the turn", now, True
            if card.dirty and (final or now - card.last_edit >= AGENT_EDIT_SECONDS):
                self._publish_agent(card)

    def _plan(self, text: str) -> None:
        """A Codex plan update: its steps as the turn's todo list."""
        try:
            items = json.loads(text)
        except ValueError:
            return
        if isinstance(items, list):
            self.todos = [{"text": str(i.get("text") or ""), "state": _todo_state(i.get("state"))}
                          for i in items if isinstance(i, dict)]
            self.emit("todos", items=self.todos)

    def _note_thinking(self, text: str) -> None:
        """A token count from a model thinking without words. Not narration:
        it only keeps the header honest about what the silence is."""
        try:
            tokens = int(text)
        except ValueError:
            return
        now = time.monotonic()
        with self._lock:
            if self._thinking_since is None:
                self._thinking_since = now
            self._thinking_last, self._thinking_tokens = now, tokens
            since = self._thinking_since
            report = now - self._thinking_emitted >= 5
            if report:
                self._thinking_emitted = now
        if report:
            self.emit("thinking", seconds=int(now - since), tokens=tokens)
        with self._lock:
            if (not self._thinking_shown
                    and now - since >= THINKING_NOTE_SECONDS):
                # Show it now rather than at the next 30-second refresh, and
                # let a turn that has shown nothing yet open its block.
                self._thinking_shown, self._dirty = True, True

    def _thinking_note(self, now: float) -> str:
        """' · thinking for 5m 30s (~32.8k tokens)', or '' when it is not."""
        with self._lock:
            since, last, tokens = (self._thinking_since, self._thinking_last,
                                   self._thinking_tokens)
        if (since is None or now - last >= THINKING_STALE_SECONDS
                or now - since < THINKING_NOTE_SECONDS):
            return ""
        count = f"{tokens / 1000:.1f}k" if tokens >= 1000 else str(tokens)
        return f" · thinking for {_clock(int(now - since))} (~{count} tokens)"

    def _flush_pending(self) -> None:
        """The held text block turned out to be narration: send it as a message."""
        with self._lock:
            text, self._pending = self._pending, None
            seg, self._pending_seg = self._pending_seg, None
        if text:
            self._post(text, segment=seg if seg is not None else True)

    def _drop_pending(self, reply: str) -> None:
        """The held block is (part of) the reply that is about to be sent
        another way, so it must not go out twice. Anything else is sent."""
        with self._lock:
            text = self._pending
        if not text:
            return
        whole, held = self._key(reply), self._key(text)
        if held and whole and (held in whole or whole in held or held[:40] == whole[:40]):
            with self._lock:
                self._pending = None
                # The reply that is about to be shown replaces this block's segment.
                self._reuse_seg, self._pending_seg = self._pending_seg, None
        else:
            self._flush_pending()

    def _post(self, text: str, *, attach: bool = True, segment: bool | int = True) -> bool:
        """Codex commentary stands alone. Other replies can host later steps
        on a surface that keeps progress beneath the reply it follows.
        `segment`: True emits a new text segment (or the one a held block
        left for it), a number means that segment was already emitted, False
        emits none. Returns whether every piece landed."""
        with self._publish_lock:
            if self._held is not None:
                self._held.append((text, attach, segment))
                return True
        attach = attach and self._attach
        with self._publish_lock:
            with self._lock:
                shown = self._msg_id is not None or bool(self._lines)
            if shown:
                self._publish(done=True)
            sent, anchor, complete = [], "", True
            if segment is True:
                self.last_segment = self.text_event(text, interim=True, segment=self._take_reuse())
            elif segment is not False:
                self.last_segment = segment
            for chunk in self.surface.chunks(text):
                ids = _core().send(self.address, chunk, kind="interim", turn=self.turn)
                complete = complete and bool(ids)
                if ids:
                    sent += ids
                    anchor = chunk
            with self._lock:
                self.message_ids += sent
                self._lines, self._steps, self._latest = [], 0, ""
                self._tools = {}
                self._msg_id = sent[-1] if sent and attach else None
                self._anchor = anchor if attach else ""
                # What the message shows now: the reply alone, so the next
                # update adds the block beneath it.
                self._sent_text, self._dirty = self._anchor, False
            self._last_edit = time.monotonic()
            self._save_messages()
            return complete

    @staticmethod
    def _display_units(rendered: str) -> int:
        from ..surfaces.telegram import display_units
        return display_units(rendered)

    def _interim(self, text: str) -> bool:
        """A reply given mid-turn, before the turn went back to waiting on
        background work. Sent as a reply, now.

        think holds that `result` and returns only the last one, so before
        5 October 2026 the first reply of such a turn existed nowhere but in
        this transcript. It is a reply and is sent as one. The transcript so
        far is closed; later progress continues beneath this reply.
        """
        self.release()
        with self._lock:
            self._drop_tail(text)
        delivered = self._post(text)
        if delivered:
            with self._lock:
                self._sent_replies.append(text)
                if self.last_segment is not None:
                    self._reply_segs[self._key(text)] = self.last_segment
        return delivered

    def already_sent(self, reply: str) -> bool:
        """True if `reply` went out as an interim reply this turn: a turn whose
        background work never reported back ends on the reply it was holding."""
        return self._key(reply) in {self._key(t) for t in self._sent_replies}

    # Compared with punctuation and spacing removed, because a narration block
    # and the reply it became are near-identical rather than identical.
    @staticmethod
    def _key(text: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", (text or "").lower())

    def _drop_tail(self, reply: str) -> None:
        """Remove trailing narration that `reply` repeats. Caller holds the lock."""
        whole = self._key(reply)
        if not whole:
            return
        while self._lines and not self._lines[-1].startswith(TOOL_BULLET):
            last = self._key(self._lines[-1])
            # Contained in the reply, or opening it: a block the reply
            # was assembled from, or one it continues.
            if last and (last in whole or last[:40] == whole[:40]):
                self._lines.pop()
                continue
            break

    def _step_lines(self, now: float, done: bool) -> tuple[list[str], float | None, list]:
        """The transcript with each known step marked running, done or failed,
        when the longest-running step still open began, and the steps as data.
        Caller holds the lock."""
        lines, running = list(self._lines), None
        steps = [Step(line, tool=line.startswith(TOOL_BULLET),
                      state="running" if line.startswith(TOOL_BULLET) and not done else "ok")
                 for line in lines]
        for start_i, started, ended, ok in self._tools.values():
            if start_i >= len(lines) or not lines[start_i].startswith(TOOL_BULLET):
                continue
            body = lines[start_i][len(TOOL_BULLET):]
            step = steps[start_i]
            step.text = body.strip()
            if ended is not None:
                took = ended - started
                mark = TOOL_DONE if ok else TOOL_FAILED
                note = f" · {_clock(int(took))}" if took >= STEP_TIME_SECONDS else ""
                lines[start_i] = f"{mark}{body}{note}"
                step.state, step.seconds = ("ok" if ok else "error"), took
            elif not done:
                lines[start_i] = f"{TOOL_BULLET}{body} · running {_clock(int(now - started))}"
                running = started if running is None else min(running, started)
                step.seconds = now - started
        for step, line in zip(steps, self._lines):
            if step.tool and step.text == line:
                step.text = line[len(TOOL_BULLET):].strip()
        return lines, running, steps

    def _state(self, *, done: bool = False, failed: bool = False) -> Progress:
        """The block as data. Caller may hold the lock (it is re-entrant here)."""
        now = time.monotonic()
        lines, running, steps = self._step_lines(now, done)
        count = self._steps
        clock = _clock(int(self.elapsed))
        step_note = f" · {count} step{'' if count == 1 else 's'}" if count else ""
        thinking = ""
        if done:
            head = f"{'stopped' if failed else 'done'} · {clock}{step_note}"
        else:
            head = f"working · {clock}{step_note}"
            quiet = int(now - self._last_event)
            thinking = self._thinking_note_unlocked(now)
            if running is not None and now - running >= QUIET_NOTE_SECONDS:
                head += f" · a step has run for {_clock(int(now - running))}"
            elif thinking:
                head += thinking
            elif quiet >= QUIET_NOTE_SECONDS:
                # No step open and no thinking tokens: the model request
                # itself is what is slow (or being retried).
                head += f" · waiting on the model for {_clock(quiet)}"
        return Progress(status=("stopped" if failed else "done") if done else "working",
                        elapsed=self.elapsed, step_count=count, header=head, lines=lines,
                        steps=steps, anchor=self._anchor, thinking=thinking.strip(" ·"), done=done)

    def _thinking_note_unlocked(self, now: float) -> str:
        since, last, tokens = self._thinking_since, self._thinking_last, self._thinking_tokens
        if (since is None or now - last >= THINKING_STALE_SECONDS
                or now - since < THINKING_NOTE_SECONDS):
            return ""
        count = f"{tokens / 1000:.1f}k" if tokens >= 1000 else str(tokens)
        return f" · thinking for {_clock(int(now - since))} (~{count} tokens)"

    def _render(self, *, done: bool = False, failed: bool = False) -> str:
        """The block as this surface renders it (Telegram: its HTML)."""
        with self._lock:
            state = self._state(done=done, failed=failed)
        return self.surface.render_progress(state)

    def release(self) -> None:
        """Say what was held back, in order; from now on nothing is."""
        with self._publish_lock:
            held, self._held = self._held, None
            for text, attach, segment in held or []:
                self._post(text, attach=attach, segment=segment)

    def hush(self) -> None:
        """The turn ends silently: what was held back, and the text that would
        have been its reply, are not said. What is already shown is closed."""
        with self._publish_lock, self._lock:
            self._pending = None
            if self._held is not None:
                self._held = []
                if self._msg_id is None:
                    self._lines = []

    def _publish(self, *, done: bool = False, failed: bool = False) -> None:
        with self._publish_lock:
            if self._held is not None:
                return
            self._publish_current(done=done, failed=failed)

    def _publish_current(self, *, done: bool = False, failed: bool = False) -> None:
        # A typing/progress thread may still be returning from a slow request
        # after settle(). It must never overwrite "done" with "working".
        done = done or self._settled
        failed = failed or self._finished_failed
        with self._lock:
            state = self._state(done=done, failed=failed)
        text = self.surface.render_progress(state)
        if text == self._sent_text:
            return
        ref = MessageRef(self.address, self._msg_id) if self._msg_id is not None else None
        try:
            got = self.surface.progress(self.address, self.turn, state, ref)
        except SurfaceError as exc:
            got = None
            if ref is not None and done and exc.transient and not self._is_private():
                try:
                    outbox.enqueue(self.surface.name, "progress",
                                   {"address": self.address.to_dict(), "turn": self.turn,
                                    "state": _state_dict(state), "ref": ref.to_dict()},
                                   key=f"progress:{self.key}:{self._msg_id}")
                except Exception as err:  # noqa: BLE001 -- never lose the actual reply
                    print(f"terminal progress not queued ({type(err).__name__})", file=sys.stderr)
        if got is not None:
            self._sent_text = text
            if self._msg_id is None:
                self._msg_id = got.id
                if got.id is not None:
                    self.message_ids.append(got.id)
                    self._save_messages()
        # Without this the first edit could fire immediately after the send.
        self._last_edit = time.monotonic()

    def settle(self, reply: str = "", *, stopped: bool = False) -> None:
        """Called once the turn's answer is known, before it is sent.

        Drops the reply from the tail of the transcript. The model's *final*
        message arrives through the same stream as its narration, so without
        this the progress block ends with the reply and the reply then arrives
        underneath it, saying the same thing twice. Every trailing text block
        the reply contains is removed, and a turn left with nothing but its
        header shows only that (23 Sep 2026: the repeat took up the screen).
        """
        if reply:
            self._drop_pending(reply)
        self._flush_pending()          # a turn that ended without a reply: keep what it said
        with self._lock:
            self._drop_tail(reply)
        self._settled = True
        self._finish(failed=stopped)

    def _finish(self, *, failed: bool = False) -> None:
        """Leave the transcript in the chat, marked finished. Deliberately not
        deleted: what the turn actually did is the part worth keeping."""
        self._settled = True
        self._finished_failed = failed
        self._publish_agents(final=True)
        if self._msg_id is None and not self._lines:
            return
        self._publish(done=True, failed=failed)

    def _send_typing(self) -> None:
        if not self.surface.capabilities.typing:
            return
        try:
            self.surface.typing(self.address)
        except Exception:  # noqa: BLE001 -- liveness is a decoration
            pass

    def _run(self) -> None:
        while not self._stop.is_set():
            if self._held is not None and self.elapsed >= HOLD_SECONDS:
                self.release()
            self._send_typing()
            with self._lock:
                dirty = self._dirty
            since_edit = time.monotonic() - self._last_edit
            due = since_edit >= PROGRESS_EDIT_SECONDS
            first = self._msg_id is None and self.elapsed >= PROGRESS_AFTER_SECONDS
            # Keep the clock moving while nothing arrives, so a long wait reads
            # as one. Only a block that is already showing is refreshed.
            stale = (self._msg_id is not None and not self._settled
                     and since_edit >= PROGRESS_REFRESH_SECONDS)
            if (dirty and due) or (first and dirty) or stale:
                with self._lock:
                    self._dirty = False
                self._publish()
            self._publish_agents()
            self._stop.wait(TYPING_REFRESH)


def _todo_state(status) -> str:
    """pending, in_progress or completed, whichever engine wrote it."""
    value = str(status or "").replace("-", "").replace("_", "").lower()
    return {"inprogress": "in_progress", "active": "in_progress",
            "completed": "completed", "done": "completed"}.get(value, "pending")


_CODEX_CHANGE = re.compile(r"^(add|create|update|edit|modify|delete|remove|change)\s+(\S.*)$", re.M)


def _changed_files(name, raw) -> list[tuple[str, str]]:
    """(path, created|edited) for a tool call that writes files: Claude's
    Write/Edit family (JSON input) or a Codex file change (its summary lines)."""
    if name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        try:
            args = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except ValueError:
            args = {}
        if isinstance(args, dict):
            path = args.get("file_path") or args.get("notebook_path")
            if path:
                return [(str(path), "created" if name == "Write" else "edited")]
        if name != "Edit" or not isinstance(raw, str):
            return []
    if name == "Edit" and isinstance(raw, str):
        out = []
        for verb, path in _CODEX_CHANGE.findall(raw):
            if verb in ("delete", "remove"):
                continue
            out.append((path.strip(), "created" if verb in ("add", "create") else "edited"))
        return out
    return []


def _state_dict(state: Progress) -> dict:
    return {"status": state.status, "elapsed": state.elapsed, "step_count": state.step_count,
            "header": state.header, "lines": list(state.lines), "steps": [],
            "anchor": state.anchor, "thinking": state.thinking, "done": state.done}
