"""What the conversation core and every surface exchange.

The core speaks only these types. A surface turns its platform's events into
`Inbound` and renders `Outbound` and `Progress` in whatever its platform
supports. Nothing here knows Telegram, the app, or any other platform.

Keys. A conversation is `Address(surface, chat, thread)`. Its topic key, under
which the core stores the topic's session, state, turns journal and approval
waits, is `"{chat}:{thread or 'main'}"`. For Telegram `chat` is the chat id, so
keys are exactly what they were before surfaces existed. Another surface uses
its own name as `chat` (`"app:57"`, `"app:main"`), unless it continues
conversations that began on Telegram and adopts their chat id (see
docs/surfaces.md, "Keys").
"""
from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass, field
from typing import Any

#: Outbound kinds. A surface decides how each notifies its person.
KINDS = ("reply", "interim", "progress", "request", "notice", "system")


def _thread(value):
    if value in (None, "", "main", 0, "0"):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return str(value)


def _chat(value):
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return value
    return value


@dataclass(frozen=True)
class Address:
    """One conversation on one surface. `thread` None is the surface's main
    (General) conversation."""
    surface: str
    chat: Any
    thread: Any = None

    def __post_init__(self):
        object.__setattr__(self, "chat", _chat(self.chat))
        object.__setattr__(self, "thread", _thread(self.thread))

    @property
    def key(self) -> str:
        return f"{self.chat}:{self.thread if self.thread is not None else 'main'}"

    @property
    def conversation(self) -> str:
        return "main" if self.thread is None else str(self.thread)

    def to_dict(self) -> dict:
        return {"surface": self.surface, "chat": self.chat, "thread": self.thread}

    @classmethod
    def from_dict(cls, data: dict) -> "Address":
        return cls(data["surface"], data["chat"], data.get("thread"))


def split_key(key: str):
    """(chat, thread) of a topic key; thread None for 'main'."""
    chat, _, thread = (key or "").rpartition(":")
    return _chat(chat), _thread(thread)


@dataclass(frozen=True)
class MessageRef:
    """A surface's handle to one message it sent or received."""
    address: Address
    id: Any

    def to_dict(self) -> dict:
        return {"address": self.address.to_dict(), "id": self.id}

    @classmethod
    def from_dict(cls, data: dict | None) -> "MessageRef | None":
        if not data:
            return None
        return cls(Address.from_dict(data["address"]), data["id"])


@dataclass
class Attachment:
    """A file the person sent. `file_id` is the surface's own handle; the
    surface fetches it (`Surface.fetch`)."""
    name: str
    file_id: str
    kind: str = "document"          # photo | document | voice | audio | video
    mime: str | None = None
    size: int | None = None

    @property
    def sound(self):
        return (self.kind in ("audio", "voice") or (self.mime or "").startswith("audio/")
                or self.name.lower().endswith((".wav", ".ogg", ".oga", ".opus", ".mp3", ".aac", ".m4a", ".flac", ".aiff")))

    @property
    def movie(self):
        return (self.kind in ("video", "video_note") or (self.mime or "").startswith("video/")
                or self.name.lower().endswith((".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v")))

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Attachment":
        return cls(**{k: data.get(k) for k in ("name", "file_id", "kind", "mime", "size")})


@dataclass
class ReplyTo:
    """The message the person replied to, as far as the core needs it."""
    id: Any
    text: str = ""
    by: str = "other"               # herald | user | other


@dataclass
class Location:
    latitude: float
    longitude: float
    accuracy: float | None = None
    live: bool = False


@dataclass
class Callback:
    """A tap on a button the core (or an extension, or notify) sent."""
    id: str
    data: str
    ref: MessageRef | None = None
    text: str = ""                  # the tapped message's text, as shown
    extra: dict = field(default_factory=dict)   # surface-only details (e.g. entities)


@dataclass
class Button:
    text: str
    data: str | None = None
    url: str | None = None

    def to_dict(self) -> dict:
        return {"text": self.text, **({"data": self.data} if self.data is not None else {}),
                **({"url": self.url} if self.url is not None else {})}

    @classmethod
    def from_dict(cls, data: dict) -> "Button":
        return cls(data["text"], data.get("data", data.get("callback_data")), data.get("url"))


def buttons(rows) -> list[list[Button]] | None:
    """Normalise rows of Button, (label, data) pairs or Bot-API-style dicts."""
    if rows is None:
        return None
    out = []
    for row in rows:
        built = []
        for b in row:
            if isinstance(b, Button):
                built.append(b)
            elif isinstance(b, dict):
                built.append(Button.from_dict(b))
            else:
                label, data = b
                built.append(Button(str(label), str(data)))
        out.append(built)
    return out


@dataclass
class Inbound:
    """One thing that arrived from a surface, already authorised by it.

    `owner` is the surface's verdict that the person Herald works for sent it.
    `uid` identifies it durably for the turns journal (None for events the
    core makes itself). `meta` carries the core's own bookkeeping across
    collection, journaling and recovery; a surface never sets it.
    """
    kind: str                        # message | callback
    address: Address
    owner: bool = True
    ref: MessageRef | None = None
    refs: list = field(default_factory=list)    # every message merged into this one
    text: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    reply_to: ReplyTo | None = None
    quote: str = ""
    location: Location | None = None
    callback: Callback | None = None
    topic_name: str | None = None
    topic_name_soft: bool = False    # learned from a reply's root: only if nothing better is known
    date: float | None = None
    group: str | None = None         # a multi-file message's group id
    edited: bool = False
    general: bool = False            # the shared default conversation (Telegram's General)
    uid: str | None = None
    meta: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        return self.address.key

    @property
    def message_ids(self) -> list:
        ids = [self.ref.id] if self.ref else []
        return ids + [i for i in self.refs if i not in ids]

    @property
    def media(self) -> bool:
        return bool(self.attachments)

    @property
    def audio(self) -> bool:
        return any(a.sound for a in self.attachments)

    def to_dict(self) -> dict:
        def plain(value):
            if dataclasses.is_dataclass(value):
                return value.to_dict() if hasattr(value, "to_dict") else dataclasses.asdict(value)
            return value
        data = {"surface_inbound": 1, "kind": self.kind, "address": self.address.to_dict(),
                "owner": self.owner, "ref": self.ref.to_dict() if self.ref else None,
                "refs": list(self.refs), "text": self.text,
                "attachments": [a.to_dict() for a in self.attachments],
                "reply_to": dataclasses.asdict(self.reply_to) if self.reply_to else None,
                "quote": self.quote,
                "location": dataclasses.asdict(self.location) if self.location else None,
                "callback": None, "topic_name": self.topic_name,
                "topic_name_soft": self.topic_name_soft, "date": self.date,
                "group": self.group, "edited": self.edited, "general": self.general,
                "uid": self.uid, "meta": _jsonable(self.meta)}
        if self.callback:
            cb = self.callback
            data["callback"] = {"id": cb.id, "data": cb.data, "ref": cb.ref.to_dict() if cb.ref else None,
                                "text": cb.text, "extra": cb.extra}
        return {k: plain(v) for k, v in data.items()}

    @classmethod
    def from_dict(cls, data: dict) -> "Inbound":
        cb = data.get("callback")
        return cls(
            kind=data.get("kind", "message"), address=Address.from_dict(data["address"]),
            owner=bool(data.get("owner", True)), ref=MessageRef.from_dict(data.get("ref")),
            refs=list(data.get("refs") or []), text=data.get("text") or "",
            attachments=[Attachment.from_dict(a) for a in data.get("attachments") or []],
            reply_to=ReplyTo(**data["reply_to"]) if data.get("reply_to") else None,
            quote=data.get("quote") or "",
            location=Location(**data["location"]) if data.get("location") else None,
            callback=Callback(cb["id"], cb["data"], MessageRef.from_dict(cb.get("ref")),
                              cb.get("text") or "", cb.get("extra") or {}) if cb else None,
            topic_name=data.get("topic_name"), topic_name_soft=bool(data.get("topic_name_soft")),
            date=data.get("date"), group=data.get("group"),
            edited=bool(data.get("edited")), general=bool(data.get("general")),
            uid=data.get("uid"), meta=dict(data.get("meta") or {}))

    def copy(self, **changes) -> "Inbound":
        clone = Inbound.from_dict(self.to_dict())
        for k, v in changes.items():
            setattr(clone, k, v)
        return clone


def _jsonable(meta: dict) -> dict:
    out = {}
    for k, v in (meta or {}).items():
        if isinstance(v, Inbound):
            out[k] = v.to_dict()
        elif isinstance(v, list) and v and all(isinstance(x, Inbound) for x in v):
            out[k] = [x.to_dict() for x in v]
        else:
            try:
                json.dumps(v)
                out[k] = v
            except (TypeError, ValueError):
                continue
    return out


@dataclass
class Outbound:
    """One message for the person.

    `markdown` is the source and is always what a surface renders, except:
    `html`, a body already rendered as Telegram-style HTML by its author
    (only Telegram uses it; others render `markdown`), and `plain`, meaning
    `markdown` is literal text that must not be formatted.
    An edit replaces the whole message: `buttons` None or [] leaves none.
    """
    markdown: str = ""
    kind: str = "system"
    turn: str | None = None
    buttons: list | None = None
    files: list = field(default_factory=list)   # paths, for send_file
    reply_to: Any = None                        # a message id on the same address
    silent: bool = False
    html: str | None = None
    plain: bool = False
    extra: dict = field(default_factory=dict)    # surface-only hints (Telegram: entities)

    def __post_init__(self):
        self.buttons = buttons(self.buttons)

    def to_dict(self) -> dict:
        return {"markdown": self.markdown, "kind": self.kind, "turn": self.turn,
                "buttons": None if self.buttons is None else [[b.to_dict() for b in r] for r in self.buttons],
                "files": [str(f) for f in self.files], "reply_to": self.reply_to,
                "silent": self.silent, "html": self.html, "plain": self.plain, "extra": self.extra}

    @classmethod
    def from_dict(cls, data: dict) -> "Outbound":
        return cls(markdown=data.get("markdown") or "", kind=data.get("kind") or "system",
                   turn=data.get("turn"), buttons=data.get("buttons"), files=list(data.get("files") or []),
                   reply_to=data.get("reply_to"), silent=bool(data.get("silent")), html=data.get("html"),
                   plain=bool(data.get("plain")), extra=dict(data.get("extra") or {}))


@dataclass
class Step:
    """One line of a running turn: narration, or a tool call and its state."""
    text: str
    tool: bool = False
    state: str = "running"           # running | ok | error (tools); text lines are "ok"
    seconds: float | None = None     # how long it ran, or has been running


@dataclass
class Progress:
    """The structured state of a running turn, for a surface to render.

    `header` is the plain status line ("working · 1m 5s · 3 steps · ...").
    `lines` are ready-made text lines (narration and marked tool calls) for a
    surface that shows a transcript; `steps` the same as data. `anchor` is
    the Markdown of an interim reply this block continues under, for a
    surface that keeps progress beneath the reply it follows.
    """
    status: str = "working"          # working | done | stopped
    elapsed: float = 0.0
    step_count: int = 0
    header: str = ""
    lines: list = field(default_factory=list)
    steps: list = field(default_factory=list)
    anchor: str = ""
    thinking: str = ""
    done: bool = False


@dataclass
class AgentProgress:
    """One subagent of a turn, shown as its own card."""
    description: str
    status: str = "working"          # working | done | stopped | ended with the turn
    elapsed: float = 0.0
    steps: int = 0
    lines: list = field(default_factory=list)
    report: str = ""


@dataclass
class Capabilities:
    edits: bool = True
    buttons: bool = True
    files: bool = True
    topics: bool = True
    typing: bool = True
    markdown: bool = True
    max_text: int = 3900
    reactions: bool = False
    location: bool = True
    tool_calls: bool = False         # shows each tool call in full (wants think's tool_detail)
    progress_under_reply: bool = False   # continues the progress block beneath an interim reply
    rename: bool = False
    events: bool = False             # wants the turn event stream (`Surface.event`)
    acknowledge_steer: bool = True   # a steered message gets a "folding this in" message;
                                     # False: the surface shows input.steered on the message instead


#: The turn event stream, for a surface that renders a turn as a timeline
#: (`Capabilities.events`). Every event carries the conversation's key and,
#: except `notice` and `input.received` outside a turn, the turn id. Data:
#:
#:   turn.started      by: [message ids], engine, model, effort, account (alias or address, when
#:                     account routing is on)
#:   text              segment (0, 1, ...), markdown, interim (False: the turn's answer),
#:                     agent (a subagent's narration). A segment is sent as soon as its text
#:                     arrives and sent again, under the same number, when it turns out to be
#:                     the answer or grows into an interim reply: a client replaces it.
#:   tool.started      id, agent (parent agent id or None; also sent as `parent`), name, summary, input
#:   tool.finished     id, agent, parent, state (ok|error), ms, output
#:   thinking          seconds, tokens, text
#:   agent.started     id, description
#:   agent.thinking    id, seconds, text (a managed worker's thinking)
#:   agent.finished    id, state (done|stopped|ended), report
#:   input.received    message (ids), message_id (the first), step (the running turn's steps
#:                     so far, or None); the event's turn is the running turn, or None
#:   input.steered     message (ids), message_id, step (steps the turn had taken), after
#:                     (what it was doing)
#:   request           message (id), kind (question|approval|choice), prompt, options [{text, data}]
#:   request.resolved  message (id), data, answer (the tapped label, when known)
#:   wake              text, optional agent (report source), parent (worker resumed)
#:   notice            kind (model|session|limit|account|provider|resume), text
#:   context           tokens, window (or None): the session's size after a model call, sent
#:                     while the turn runs. A reading, not history: do not store it
#:   handoff           reason (a sentence), last {session, engine, model, turns, tokens, window, started,
#:                     ended} (any may be None), text (what the new session was told of it, Markdown;
#:                     may be empty): this turn runs in a new session
#:   turn.ended        renews (true when the next message starts a new session; otherwise absent),
#:                     state (ok|cancelled|failed), answer (message ids of the reply),
#:                     segment (the answer's text segment, or None), ms, cost_usd, model,
#:                     usage {cost_usd, input_tokens, output_tokens, cache_read, cache_write},
#:                     context {tokens, window}, and context_tokens / context_window as before
#:   files             path, action (created|edited|sent), file_id (sent files), agent
#:   todos             items [{text, state: pending|in_progress|completed}], agent
#:
#: Events with the same tool or agent id refine earlier ones (a call's summary
#: arrives first, its full input and then its output later), so a surface
#: merges by id. `request` is emitted by the surface that shows the request
#: (it knows the message id); `request.resolved` by the core when tapped.
#:
#: Telegram ignores these: it renders the same turn as a progress card,
#: narration messages and a reply, as it always has.
EVENTS = ("turn.started", "text", "tool.started", "tool.finished", "thinking", "agent.started",
          "agent.thinking", "agent.finished", "input.received", "input.steered", "request", "request.resolved",
          "notice", "wake", "handoff", "context", "turn.ended", "files", "todos")


@dataclass
class TurnEvent:
    type: str
    key: str
    turn: str | None = None
    data: dict = field(default_factory=dict)
    at: float = 0.0
    private: bool = False            # a private conversation's: keep it in memory only

    def to_dict(self) -> dict:
        return {"type": self.type, "key": self.key, "turn": self.turn, "data": self.data,
                "at": self.at, "private": self.private}


class SurfaceError(Exception):
    """A send or edit that did not land. `transient` failures may be retried."""

    def __init__(self, message: str = "", *, transient: bool = False, retry_after: float = 0.0,
                 formatting: bool = False):
        super().__init__(message)
        self.transient, self.retry_after, self.formatting = transient, retry_after, formatting
