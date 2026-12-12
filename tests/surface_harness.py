"""Test doubles for the conversation core and its surfaces.

Nothing a test does may reach Telegram, a phone or the network. On 11 Dec
2026 a test called notify.push through a real delivery path and two fake
"Scout failed: timeout" alerts arrived on the owner's phone. Every test that
exercises delivery uses one of these:

- `guard_network(test)`: Telegram's transport, the Bot API upload and
  urllib.request.urlopen raise AssertionError for the rest of the test.
- `telegram(test)`: a real TelegramSurface whose Bot API is a recorder, so
  assertions can check the exact Bot API parameters the core produces
  (parity with the bridge before surfaces). Registered as "telegram".
- `FakeSurface`: a surface with no platform at all, recording what it is
  asked to send, show or emit.
"""
from __future__ import annotations

import pathlib
import sys
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT))

from herald import config, surfaces, tgapi  # noqa: E402
from herald.surfaces import (Address, Callback, Capabilities, Inbound, MessageRef,  # noqa: E402
                             Outbound, Surface, SurfaceError)
from herald.surfaces.model import ReplyTo  # noqa: E402
from herald.surfaces.telegram import TelegramSurface  # noqa: E402


def _refuse(*args, **kwargs):
    raise AssertionError("a test tried to reach the network or Telegram")


def _patch(test, target, attr, value):
    patcher = mock.patch.object(target, attr, value)
    patcher.start()
    test.addCleanup(patcher.stop)
    return value


def guard_network(test) -> None:
    """Make any real delivery fail the test instead of reaching anyone."""
    _patch(test, tgapi, "call", _refuse)
    _patch(test, tgapi.Client, "call", _refuse)
    _patch(test, TelegramSurface, "upload", _refuse)
    _patch(test, urllib.request, "urlopen", _refuse)
    surfaces.reset()
    test.addCleanup(surfaces.reset)


class BotAPI:
    """Records Bot API calls; answers them like Telegram.

    `responses` is a list consumed in order (then the default), or a
    callable (method, params) -> response. The default answer is ok with an
    incrementing message_id (edits echo theirs)."""

    def __init__(self, responses=None):
        self.calls: list[tuple[str, dict]] = []
        self.responses = responses if callable(responses) else list(responses or [])
        self.next_id = 1

    def __call__(self, method, **params):
        self.calls.append((method, params))
        if callable(self.responses):
            return self.responses(method, params)
        if self.responses:
            return self.responses.pop(0)
        if method in ("sendMessage", "sendDocument", "sendPhoto", "sendVideo"):
            mid, self.next_id = self.next_id, self.next_id + 1
            return {"ok": True, "result": {"message_id": mid}}
        if "message_id" in params:
            return {"ok": True, "result": {"message_id": params["message_id"]}}
        return {"ok": True, "result": True}

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]

    def of(self, method: str) -> list[dict]:
        return [p for m, p in self.calls if m == method]

    def texts(self, method: str = "sendMessage") -> list[str]:
        return [p.get("text") for p in self.of(method)]

    def clear(self) -> None:
        self.calls.clear()


class RecordingTelegram(TelegramSurface):
    """Telegram with its Bot API replaced by a recorder. File uploads are
    recorded too, through the same recorder (method, params + filename)."""

    def __init__(self, api: BotAPI | None = None):
        super().__init__()
        self.bot = api or BotAPI()
        self.api = self.bot

    def upload(self, method, field, filename, blob, **params):
        return self.bot(method, **{**params, "_field": field, "_filename": filename, "_blob": blob})


def telegram(test, responses=None, *, secrets: dict | None = None) -> RecordingTelegram:
    """Guard the network, then register a recording Telegram surface as the
    only enabled one. `secrets` overrides config.secret lookups (telegram.*)."""
    guard_network(test)
    surface = RecordingTelegram(BotAPI(responses))
    surfaces.register(surface)
    real_get = config.get

    def get(path, default=None):
        if path == "surfaces.enabled":
            return ["telegram"]
        if path in ("surfaces.primary",):
            return "telegram"
        if path == "surfaces.fallback":
            return []
        return real_get(path, default)
    _patch(test, config, "get", get)
    if secrets is not None:
        values = dict(secrets)
        _patch(test, config, "secret", lambda path, default=None: values.get(path, default))
    return surface


class FakeSurface(Surface):
    """A surface with no platform: it records everything."""

    def __init__(self, name: str = "fake", *, capabilities: Capabilities | None = None,
                 chat="fake", home_thread=None, fail: bool = False):
        self.name = name
        self.capabilities = capabilities or Capabilities(tool_calls=False, events=True,
                                                         acknowledge_steer=False)
        self.chat = chat
        self.home_thread = home_thread
        self.fail = fail
        self.sent: list[tuple[Address, Outbound]] = []
        self.edits: list[tuple[MessageRef, Outbound]] = []
        self.files: list[tuple[Address, pathlib.Path, str, str]] = []
        self.progress_states: list = []
        self.events: list = []
        self.answers: list = []
        self.done: list = []
        self.next_id = 100

    def _id(self):
        self.next_id += 1
        return self.next_id

    def address_for(self, key):
        chat, _, thread = (key or "").rpartition(":")
        if str(chat) != str(self.chat):
            return None
        return Address(self.name, self.chat, None if thread == "main" else thread)

    def unprompted_address(self, purpose="updates"):
        return Address(self.name, self.chat, self.home_thread)

    def send(self, address, out):
        if self.fail:
            raise SurfaceError("down", transient=True)
        self.sent.append((address, out))
        return [MessageRef(address, self._id())]

    def edit(self, ref, out):
        self.edits.append((ref, out))
        return True

    def clear_buttons(self, ref):
        self.edits.append((ref, Outbound(buttons=[])))
        return True

    def send_file(self, address, path, *, caption="", kind="document", out=None, blob=None):
        if self.fail:
            raise SurfaceError("down", transient=True)
        self.files.append((address, pathlib.Path(path), caption, kind))
        return [MessageRef(address, self._id())]

    def answer(self, callback, text=None, alert=False):
        self.answers.append(text)

    def progress(self, address, turn, state, ref=None):
        self.progress_states.append(state)
        return ref or MessageRef(address, self._id())

    def event(self, address, event):
        self.events.append(event)

    def turn_done(self, address, turn, state):
        self.done.append((turn, state))

    def texts(self) -> list[str]:
        return [out.markdown for _, out in self.sent]


class Conversation:
    """The conversation package seen as one namespace, as the bridge module
    used to be: reading a name finds it in core, limits, pickers, working,
    commands or prompts; patching it (mock.patch.object) replaces it in every
    one of those modules that holds that same object, so a patch reaches the
    callers in each, and stopping the patch restores them all."""

    __slots__ = ("_modules",)

    def __init__(self):
        from herald.conversation import commands, core, limits, pickers, prompts, working
        object.__setattr__(self, "_modules", (core, limits, pickers, working, commands, prompts))

    @property
    def __dict__(self):
        merged = {}
        for module in reversed(self._modules):
            merged.update(module.__dict__)
        return merged

    def __getattr__(self, name):
        for module in self._modules:
            if name in module.__dict__:
                return module.__dict__[name]
        raise AttributeError(name)

    def __setattr__(self, name, value):
        holders = [m for m in self._modules if name in m.__dict__]
        if not holders:
            setattr(self._modules[0], name, value)
            return
        current = holders[0].__dict__[name]
        for module in holders:
            if module.__dict__[name] is current:
                setattr(module, name, value)


def reset_core(test, state: dict | None = None):
    """Give the conversation core a clean slate for one test (it is a module,
    so what one test leaves in it would otherwise reach the next): no private
    sessions, recovered turns, locks, held albums or split pastes."""
    from herald.conversation import core
    for name in ("_private", "_running_turns", "_topic_locks", "_albums", "_splits",
                 "_topic_name_retry", "_live_turns"):
        getattr(core, name).clear()
    for name in ("_ingress_private", "_recovered_ids"):
        getattr(core, name).clear()
    core._running[:] = []
    previous = core.state
    core.state = state

    def restore():
        for name in ("_private", "_running_turns", "_topic_locks", "_albums", "_splits",
                     "_topic_name_retry", "_ingress_private", "_recovered_ids", "_live_turns"):
            getattr(core, name).clear()
        core.state = previous
    test.addCleanup(restore)
    return core


def tgtext_html(markdown: str) -> str:
    """What the Telegram surface sends for a Markdown body."""
    from herald import tgtext
    return tgtext.to_html(markdown)


def message(text: str = "", *, surface: str = "telegram", chat=-100, thread=None, mid: int = 10,
            reply_to=None, owner: bool = True, general: bool | None = None, **kw) -> Inbound:
    """An Inbound message from the owner."""
    address = Address(surface, chat, thread)
    if general is None:
        general = thread is None and isinstance(chat, int) and chat < 0
    return Inbound(kind="message", address=address, owner=owner, ref=MessageRef(address, mid),
                   text=text, general=general,
                   reply_to=ReplyTo(reply_to) if isinstance(reply_to, int) else reply_to, **kw)


def callback(data: str, *, surface: str = "telegram", chat=-100, thread=None, mid: int = 20,
             text: str = "", owner: bool = True, cid: str = "cb1") -> Inbound:
    """A tap on a button."""
    address = Address(surface, chat, thread)
    ref = MessageRef(address, mid)
    return Inbound(kind="callback", address=address, owner=owner, ref=ref,
                   callback=Callback(cid, data, ref, text))


def inbound(upd: dict) -> Inbound:
    """A Telegram Update as the core receives it (owner judged by the
    current telegram.user_id secret)."""
    return TelegramSurface().to_inbound(upd)


def text_inbound(text: str, *, edited: bool = False, chat=5, thread=None) -> Inbound:
    message = {"text": text, "chat": {"id": chat}}
    if thread is not None:
        message["message_thread_id"] = thread
    return inbound({"edited_message" if edited else "message": message})
