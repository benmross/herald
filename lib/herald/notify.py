"""Reach the user, on whichever surface they read Herald on.

Unprompted messages (digests, alerts, approvals, questions, files from
`herald notify`) go to the primary surface (`surfaces.primary`), then each
`surfaces.fallback` in turn if it cannot deliver. A message raised from inside
a conversation's turn goes to that conversation instead, which the turn's
process knows from `HERALD_TOPIC` (set by think._spawn).

The neutral API is `send`, `send_file`, `ask_approval` and `send_buttons`. The
older names (`telegram`, `telegram_photo`, `telegram_document`, `ask`,
`buttons`, `push`, `tell`) remain as wrappers over it, because cycles and
extensions call them; despite the names they reach the primary surface.

There is one channel at a time, not two: ntfy was removed on 16 Nov 2026 after
it had become a second, inconsistent route, and a message that only reaches a
phone's lock screen cannot be answered.
"""

from __future__ import annotations

import os
import pathlib

from . import config, db, tgtext
from .surfaces.model import Address, Button, Outbound

#: Kept as an alias; the real value and the chunker live in tgtext.
TELEGRAM_LIMIT = tgtext.LIMIT

# A turn in a forum's General topic, which Telegram addresses with no thread
# id at all. Kept distinct from None ("no turn to answer into") because
# conflating them sent a file raised from a General turn to Updates instead of
# into the conversation (20 Oct 2026).
_GENERAL = object()


def _surfaces():
    from . import surfaces
    return surfaces


# --------------------------------------------------------------------------
# Where things go
# --------------------------------------------------------------------------

def own_key() -> str | None:
    """The topic key of the conversation turn this process belongs to."""
    return os.environ.get("HERALD_TOPIC") or os.environ.get("HERALD_TELEGRAM_TOPIC") or None


def _home(address: Address) -> Address | None:
    """Where unprompted things go on `address`'s surface."""
    try:
        return _surfaces().get(address.surface).unprompted_address("updates")
    except Exception:  # noqa: BLE001
        return None


def _usable(address: Address | None) -> Address | None:
    """A turn's conversation counts only when it is in the chat its surface
    sends to: a thread id belongs to one chat, and a turn in a second forum
    group must not lend its thread to a send aimed at the main one."""
    if address is None:
        return None
    home = _home(address)
    if home is not None and home.chat != address.chat:
        return None
    return address


def own_address() -> Address | None:
    """The conversation of the turn this process belongs to, exactly."""
    key = own_key()
    if not key:
        return None
    try:
        return _usable(_surfaces().address_for(key))
    except Exception:  # noqa: BLE001
        return None


def live_address() -> Address | None:
    """The conversation whose turn is running right now, if exactly one is.
    Ambiguous when two are mid-turn, so it says nothing rather than guessing."""
    if own_key():
        return own_address()
    try:
        from . import activity  # noqa: PLC0415
        live = [t["key"] for t in activity.active() if t.get("service") == "telegram"]
    except Exception:                                            # noqa: BLE001
        return None
    if len(live) != 1:
        return None
    try:
        return _usable(_surfaces().address_for(live[0]))
    except Exception:  # noqa: BLE001
        return None


def unprompted_address(purpose: str = "updates") -> Address | None:
    s = _surfaces()
    for name in [s.primary(), *s.fallback()]:
        try:
            found = s.get(name).unprompted_address(purpose)
        except Exception:  # noqa: BLE001
            continue
        if found:
            return found
    return None


def target(where=None, *, purpose: str = "updates") -> Address | None:
    """Resolve a destination: an Address, a topic key, `_GENERAL`, a thread
    number in the primary surface's chat, or None for the unprompted place."""
    if isinstance(where, Address):
        return where
    if where is _GENERAL:
        home = unprompted_address(purpose)
        return Address(home.surface, home.chat, None) if home else None
    if isinstance(where, str) and ":" in where:
        return _surfaces().address_for(where)
    if isinstance(where, int) or (isinstance(where, str) and where.isdigit()):
        home = unprompted_address(purpose)
        return Address(home.surface, home.chat, int(where)) if home else None
    return unprompted_address(purpose)


# --------------------------------------------------------------------------
# The neutral API
# --------------------------------------------------------------------------

def _record(title: str, body: str, ok: bool, channel: str) -> None:
    try:
        with db.session() as con:
            con.execute(
                "INSERT INTO notifications (ts, channel, priority, title, body, ok)"
                " VALUES (?, ?, 'default', ?, ?, ?)",
                (db.now(), channel, title, body, int(ok)))
            con.commit()
    except Exception:  # noqa: BLE001
        pass


def deliver(out: Outbound, where=None, *, purpose: str = "updates") -> list:
    """One message to `where` (see `target`), falling back through the
    surfaces when it does not land. Returns the refs that landed."""
    address = target(where, purpose=purpose) if where is not None else None
    if where is not None and address is None:
        address = None  # an unknown place falls back to the unprompted one
    return _surfaces().deliver(out, purpose, address=address)


def send(markdown: str, *, to=None, purpose: str = "updates", kind: str = "notice",
         buttons=None, plain: bool = False, record: bool = True) -> bool:
    """Send Markdown to `to` (default: where unprompted messages go). Long
    text is split for the surface that takes it. Returns whether it all landed."""
    s = _surfaces()
    address = target(to, purpose=purpose) if to is not None else None
    surface_name = address.surface if address else s.primary()
    try:
        pieces = s.get(surface_name).chunks(markdown) if not plain else [markdown]
    except Exception:  # noqa: BLE001
        pieces = tgtext.chunks(markdown)
    ok, landed_on = True, None
    for i, part in enumerate(pieces):
        out = Outbound(markdown=part, kind=kind, plain=plain,
                       buttons=buttons if i == len(pieces) - 1 else None)
        refs = s.deliver(out, purpose, address=address)
        ok = ok and bool(refs)
        if refs:
            landed_on = refs[0].address.surface
    if record:
        _record(markdown.splitlines()[0][:120] if markdown else "", markdown, ok, landed_on or surface_name)
    return ok


def send_file(path, *, caption: str | None = None, to=None, kind: str = "auto",
              record: bool = True, verbatim: bool = False, live: bool = True) -> bool:
    """Send a file. `kind` auto: images and videos show in the chat, anything
    else is a document. Goes to the conversation that is asking when one is
    live (a file is nearly always an answer), else where unprompted things go.
    Markdown gets a delivery-only compatibility copy unless `verbatim`."""
    path = pathlib.Path(path)
    if kind == "auto":
        suffix = path.suffix.lower()
        kind = ("video" if suffix in (".mp4", ".mov", ".webm", ".mkv") else
                "photo" if suffix in (".jpg", ".jpeg", ".png", ".gif", ".webp") else "document")
    address = target(to) if to is not None else (live_address() if live else None)
    # A file a turn sends into its own conversation is part of that turn; any
    # other is unprompted, and the app also files it in its inbox.
    out = Outbound(kind="notice", extra={} if (to is None and address is not None) else {"inbox": "updates"})
    blob = None
    if kind == "document" and not verbatim and path.suffix.lower() in (".md", ".markdown"):
        from . import tgmarkdown
        blob = tgmarkdown.attachment(path.read_bytes())
    s = _surfaces()
    names = [n for n in dict.fromkeys([address.surface if address else s.primary(), *s.fallback()]) if n]
    ok = False
    for name in names:
        try:
            surface = s.get(name)
            dest = address if address and address.surface == name else surface.unprompted_address("updates")
            if dest is None:
                continue
            extra = {"blob": blob} if blob is not None else {}
            try:
                refs = surface.send_file(dest, path, caption=caption or "", kind=kind, out=out, **extra)
            except TypeError:
                # An extension's surface written before send_file took `out`.
                refs = surface.send_file(dest, path, caption=caption or "", kind=kind, **extra)
            if refs:
                ok = True
                break
        except Exception as exc:  # noqa: BLE001 -- the next surface may still work
            import sys
            print(f"notify: {name} could not take the file ({type(exc).__name__})", file=sys.stderr)
    if record:
        label = "image" if kind in ("photo", "video") else "document"
        _record(f"{label}: {path.name}", caption or "", ok, names[0] if names else "none")
    return ok


def ask_approval(approval_id: int, text: str, *, yes: str = "Yes, do it", no: str = "No",
                 to=None, plain: bool = False, on_sent=None) -> bool:
    """Put a red-tier action in front of the user as two buttons.

    Pairs with lib/herald/approvals.py: this only asks. The tap is recorded by
    the conversation core and acted on by whichever process is waiting, so a
    notification cannot itself cause anything to happen.

    Asked where the request was made: the turn's own conversation, never the
    liveness guess (a cycle's approval in whichever topic happened to be busy
    would be worse than Updates). `on_sent(chat, thread, message_id)`.
    """
    address = target(to) if to is not None else (own_address() or unprompted_address())
    if address is None:
        return False
    if plain:
        if len(text.encode("utf-16-le")) // 2 > tgtext.LIMIT:
            raise ValueError("a literal approval cannot be truncated")
        body = text
    else:
        body = text[:tgtext.LIMIT]
    out = Outbound(markdown=body, plain=plain, kind="request",
                   buttons=[[Button(yes, f"approve:{approval_id}"), Button(no, f"deny:{approval_id}")]])
    try:
        refs = _surfaces().get(address.surface).send(address, out)
    except Exception:  # noqa: BLE001 -- an approval is never sent to a place nobody asked
        refs = []
    if not refs:
        return False
    if on_sent:
        ref = refs[0]
        if ref.id is None:
            return False
        on_sent(ref.address.chat, ref.address.thread, ref.id)
    return True


def send_buttons(text: str, rows, *, to=None) -> bool:
    """A message with buttons, each `(label, callback_data)`. The tap arrives
    at the conversation core, which routes it by its data's prefix."""
    out = Outbound(markdown=text[:tgtext.LIMIT], kind="request", buttons=rows)
    refs = deliver(out, to)
    _record(text.splitlines()[0][:120] if text else "", text, bool(refs),
            refs[0].address.surface if refs else _surfaces().primary())
    return bool(refs)


# --------------------------------------------------------------------------
# The older names, kept for cycles and extensions
# --------------------------------------------------------------------------

def push(title: str, message: str, *, priority: str = "default",
         tags: str | None = None, click: str | None = None,
         actions: list[dict] | None = None, record: bool = True) -> bool:
    """Tell the user. `priority`, `tags`, `click` and `actions` were ntfy's and
    are accepted and ignored; callers (including extensions) still pass them."""
    return send(f"**{title}**\n\n{message}" if title else message, record=record)


def telegram(text: str, *, record: bool = True, thread_id=None) -> bool:
    """Send Markdown where unprompted things go (`thread_id=None`), or to the
    given place: a thread number in the primary surface's chat, `_GENERAL`,
    an Address or a topic key. Returns whether it landed."""
    return send(text, to=thread_id, record=record)


def telegram_photo(path, *, caption: str | None = None, thread_id=None,
                   record: bool = True) -> bool:
    """Send an image or a video so it shows in the chat; a surface that
    refuses it as a photo gets it as a document."""
    video = pathlib.Path(path).suffix.lower() in (".mp4", ".mov", ".webm", ".mkv")
    return send_file(path, caption=caption, to=thread_id, kind="video" if video else "photo", record=record)


def telegram_document(path, *, caption: str | None = None, thread_id=None,
                      record: bool = True, verbatim: bool = False) -> bool:
    """Send a file as a document, to the topic that is asking when one is
    live, otherwise to where unprompted things go. A plan that only exists as
    a file on the server is, from the user's phone, a file that does not exist."""
    return send_file(path, caption=caption, to=thread_id, kind="document", record=record, verbatim=verbatim)


def ask(approval_id: int, text: str, *, yes: str = "Yes, do it",
        no: str = "No", thread_id=None, plain: bool = False, on_sent=None) -> bool:
    return ask_approval(approval_id, text, yes=yes, no=no, to=thread_id, plain=plain, on_sent=on_sent)


def buttons(text: str, rows: list[list[tuple[str, str]]], *, thread_id=None) -> bool:
    return send_buttons(text, rows, to=thread_id)


def tell(title: str, body: str, *, priority: str = "default",
         tags: str | None = None, click: str | None = None,
         thread_id=None) -> str:
    """Reach the user once. Returns the surface it landed on, or "nowhere"."""
    # Bold, not italic: a digest headline is the one line that has to be
    # readable at a glance on a watch.
    message = f"**{title}**\n\n{body}" if title else body
    s = _surfaces()
    address = target(thread_id) if thread_id is not None else None
    refs_surface = None
    ok = True
    try:
        pieces = s.get(address.surface if address else s.primary()).chunks(message)
    except Exception:  # noqa: BLE001
        pieces = tgtext.chunks(message)
    for part in pieces:
        refs = s.deliver(Outbound(markdown=part, kind="notice"), "updates", address=address)
        ok = ok and bool(refs)
        if refs and refs_surface is None:
            refs_surface = refs[0].address.surface
    _record(message.splitlines()[0][:120] if message else "", message, ok, refs_surface or s.primary())
    return refs_surface if ok and refs_surface else "nowhere"


# Compatibility for callers that asked where a turn's own topic is.

def _thread_of(address: Address | None):
    if address is None:
        return None
    return _GENERAL if address.thread is None else address.thread


def _own_topic_thread(chat_id=None):
    address = own_address()
    if address is None or (chat_id is not None and str(address.chat) != str(chat_id)):
        return None
    return _thread_of(address)


def live_key() -> str | None:
    """The live conversation's topic key (JSON-safe, accepted as `to=`/`thread_id=`), or None."""
    address = live_address()
    return address.key if address else None


def _live_topic_thread():
    """The live conversation as a place to send to, or None. It is the topic
    key, so a caller that stores it (secret requests do) can keep it as JSON."""
    return live_key()


def _resolve(topic):
    if topic is _GENERAL:
        return None
    if isinstance(topic, Address):
        return topic.thread
    if topic is not None:
        return topic
    home = unprompted_address()
    return home.thread if home else None


def _telegram_chat_id():
    """The Telegram chat unprompted messages go to (Telegram's own setting)."""
    config.reload()
    return config.secret("telegram.chat_id")


def _updates_thread_id():
    config.reload()
    return config.secret("telegram.updates_thread_id")
