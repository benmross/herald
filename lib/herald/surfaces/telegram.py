"""Telegram: the Bot API surface.

Everything Telegram-specific lives here: long-polling getUpdates, turning an
Update into an Inbound, the HTML Herald renders itself (lib/herald/tgtext.py),
inline keyboards and callback queries, forum topics and message_thread_id,
the General topic's typing quirk, file downloads, the progress block and
subagent cards as HTML, and the command menu. lib/herald/tgapi.py stays the
transport (retries, flood control, logging every call).

Authorisation is on the sender, not the chat: a chat id is per conversation
(their DM, a forum group), their user id is the same everywhere. The first
person to message an unconfigured bot becomes its owner (only they know the
bot's name, and this process is the sole getUpdates consumer).
"""
from __future__ import annotations

import html
import json
import pathlib
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

from .. import config, tgapi, tglog, tgtext
from .base import Surface
from .model import (Address, AgentProgress, Attachment, Callback, Capabilities, Inbound, Location,
                    MessageRef, Outbound, Progress, ReplyTo, SurfaceError)

NAME = "telegram"
POLL_TIMEOUT = 50          # seconds of long-polling per request
GENERAL_THREAD_ID = 1      # a forum's General topic; sendChatAction needs it
MAX_REPLY = 3900
PROGRESS_LIMIT = 3400
AGENT_CARD_LIMIT = 3500    # body budget for a subagent card, under Telegram's 4096
MAX_DOWNLOAD = 45 * 1024 * 1024      # Telegram's own bot download cap is 20 MB
INBOX = "documents/inbox"
VIDEO = (".mp4", ".mov", ".webm", ".mkv")


def api(method: str, **params):
    """The Bot API, through tgapi (retries, cooldowns, the message log)."""
    return tgapi.call(method, http_timeout=POLL_TIMEOUT + 15, **params)


def display_units(rendered: str) -> int:
    """Telegram caps displayed text in UTF-16 units, excluding HTML tags."""
    plain = html.unescape(re.sub(r"<[^>]*>", "", rendered))
    return len(plain.encode("utf-16-le")) // 2


def _clock(seconds: int) -> str:
    return f"{seconds}s" if seconds < 60 else f"{seconds // 60}m {seconds % 60}s"


def keyboard(rows) -> dict:
    return {"inline_keyboard": [[{"text": b.text, **({"url": b.url} if b.url else {"callback_data": b.data})}
                                 for b in row] for row in (rows or [])]}


def _thread_extra(address: Address) -> dict:
    return {"message_thread_id": address.thread} if address.thread else {}


def _failure(response) -> SurfaceError:
    code = (response or {}).get("error_code", "network")
    return SurfaceError(f"telegram {code}", transient=tgapi.transient(response),
                        retry_after=tgapi.retry_after(response),
                        formatting=tgapi.formatting_error(response))


class TelegramSurface(Surface):
    name = NAME
    arrival = "over Telegram"
    private_note = "Telegram keeps these messages on its side, as it does any others."
    capabilities = Capabilities(edits=True, buttons=True, files=True, topics=True, typing=True,
                                markdown=True, max_text=MAX_REPLY, location=True, tool_calls=False,
                                progress_under_reply=True, rename=True)

    def __init__(self):
        self.api = api
        self._no_general_typing: set = set()
        self._inflight: set[int] = set()
        self._inflight_lock = threading.Lock()
        self._stop = threading.Event()
        self.beat = time.monotonic()
        self.core = None
        self.private = lambda key: False

    # -- identities --------------------------------------------------------
    @staticmethod
    def owner_id():
        return config.secret("telegram.user_id")

    def ready(self) -> str | None:
        return None if config.secret("telegram.bot_token") else "no telegram.bot_token in secrets.json"

    _remember_lock = threading.Lock()

    @classmethod
    def remember(cls, field: str, value) -> None:
        # Read-modify-write on one shared file -- only matters before user_id
        # and chat_id are first learned, but two topics discovering them in the
        # same instant is exactly a concurrency bug to rule out.
        with cls._remember_lock:
            path = config.SECRETS_PATH
            data = json.loads(path.read_text())
            data.setdefault("telegram", {})[field] = value
            path.write_text(json.dumps(data, indent=2))
            path.chmod(0o600)
            config.reload()

    # -- keys ----------------------------------------------------------------
    def address_for(self, key: str) -> Address | None:
        chat, sep, thread = (key or "").rpartition(":")
        if not sep or not re.fullmatch(r"-?\d+", chat or "") or not (thread == "main" or thread.isdigit()):
            return None
        return Address(NAME, int(chat), None if thread == "main" else int(thread))

    def unprompted_address(self, purpose: str = "updates") -> Address | None:
        """Digests and pushes land in the group's Updates topic (8 Sep 2026: a
        digest in a DM nobody reads was the problem this fixed)."""
        config.reload()
        chat = config.secret("telegram.chat_id")
        if not chat:
            return None
        thread = config.secret("telegram.updates_thread_id") if purpose != "general" else None
        return Address(NAME, chat, thread)

    def is_private(self, key: str) -> bool:
        return bool(self.private(key))

    # -- inbound -------------------------------------------------------------
    def to_inbound(self, update: dict, *, learn: bool = False) -> Inbound | None:
        """One Update as an Inbound. `learn` records the owner's user id (first
        speaker) and their DM's chat id, as the live poller does."""
        cq = update.get("callback_query")
        if cq:
            msg = cq.get("message") or {}
            chat = (msg.get("chat") or {}).get("id")
            address = Address(NAME, chat, msg.get("message_thread_id")) if chat else Address(NAME, 0, None)
            ref = MessageRef(address, msg.get("message_id")) if msg.get("message_id") else None
            owner = self.owner_id()
            extra = {k: msg[k] for k in ("entities",) if msg.get(k)}
            return Inbound(kind="callback", address=address, owner=bool(owner) and (cq.get("from") or {}).get("id") == owner,
                           ref=ref, uid=f"update:{update['update_id']}" if update.get("update_id", -1) >= 0 else None,
                           callback=Callback(str(cq.get("id")), cq.get("data") or "", ref,
                                             msg.get("text") or "", extra),
                           meta={"cursor": [update["update_id"]]} if update.get("update_id", -1) >= 0 else {})
        msg = update.get("message") or update.get("edited_message") or {}
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        if not chat_id:
            return None
        sender = (msg.get("from") or {}).get("id")
        owner = self.owner_id()
        if learn and owner is None and sender:
            self.remember("user_id", sender)
            owner = sender
            print(f"learned user_id {sender}")
        is_owner = bool(owner) and sender == owner
        if learn and is_owner and config.secret("telegram.chat_id") is None and chat.get("type") == "private":
            # Where digests and alerts go. Their DM stays the default; a group
            # only takes over if the user asks for it.
            self.remember("chat_id", chat_id)
            print(f"learned chat_id {chat_id}")
        thread = msg.get("message_thread_id")
        address = Address(NAME, chat_id, thread)
        attachments = []
        if doc := msg.get("document"):
            attachments.append(Attachment(doc.get("file_name") or f"{doc['file_id']}.bin", doc["file_id"],
                                          "document", doc.get("mime_type"), doc.get("file_size")))
        elif photos := msg.get("photo"):
            largest = max(photos, key=lambda p: p.get("file_size") or 0)
            attachments.append(Attachment(f"{largest['file_id']}.jpg", largest["file_id"], "photo",
                                          "image/jpeg", largest.get("file_size")))
        for kind in ("voice", "audio", "video_note", "video"):
            if media := msg.get(kind):
                suffix = {"voice": "ogg", "audio": "mp3"}.get(kind, "mp4")
                name = media.get("file_name") or f"{kind}.{suffix}"
                attachments.append(Attachment(name, media.get("file_id", ""), kind,
                                              media.get("mime_type"), media.get("file_size")))
        reply = None
        ref_msg = msg.get("reply_to_message") or {}
        # A forum delivers every plain message as a reply to the service
        # message that created the topic. That is not a reply to anything.
        if ref_msg and not ref_msg.get("forum_topic_created") and not (
                ref_msg.get("message_id") and ref_msg.get("message_id") == thread):
            by = "herald" if (ref_msg.get("from") or {}).get("is_bot") else "other"
            if (ref_msg.get("from") or {}).get("id") and (ref_msg.get("from") or {}).get("id") == sender:
                by = "user"
            reply = ReplyTo(ref_msg.get("message_id"), ref_msg.get("text") or ref_msg.get("caption") or "", by)
        location = None
        if loc := msg.get("location"):
            location = Location(loc["latitude"], loc["longitude"], loc.get("horizontal_accuracy"),
                                bool(loc.get("live_period")))
        name, soft = self.topic_name(msg)
        update_id = update.get("update_id", -1)
        return Inbound(
            kind="message", address=address, owner=is_owner,
            ref=MessageRef(address, msg.get("message_id")) if msg.get("message_id") else None,
            text=(msg.get("text") or msg.get("caption") or ""), attachments=attachments,
            reply_to=reply, quote=(msg.get("quote") or {}).get("text") or "", location=location,
            topic_name=name, topic_name_soft=soft, date=msg.get("date"),
            group=msg.get("media_group_id"), edited=bool(update.get("edited_message")),
            general=thread is None and chat.get("type") != "private",
            uid=f"update:{update_id}" if update_id >= 0 else None,
            meta={"cursor": [update_id]} if update_id >= 0 else {})

    @staticmethod
    def topic_name(message: dict) -> tuple[str | None, bool]:
        """A topic's name from service events (authoritative), or from the
        root a reply points at (only if nothing better is known)."""
        thread_id = message.get("message_thread_id")
        if not thread_id or thread_id == GENERAL_THREAD_ID:
            return None, False
        edited = message.get("forum_topic_edited") or {}
        created = message.get("forum_topic_created") or {}
        if name := edited.get("name") or created.get("name"):
            return name, False
        root = message.get("reply_to_message") or {}
        if root.get("message_id") == thread_id:
            name = (root.get("forum_topic_created") or {}).get("name")
            if name:
                return name, True
        return None, False

    def _observe(self, response) -> None:
        """Telegram sometimes includes the topic's creation message in a reply.
        Learn that name from normal deliveries without sending discovery probes."""
        result = (response or {}).get("result")
        if self.core is None or not isinstance(result, dict) or not result.get("message_thread_id"):
            return
        name, soft = self.topic_name(result)
        if name:
            chat = (result.get("chat") or {}).get("id")
            if chat:
                self.core.observe_topic(Address(NAME, chat, result["message_thread_id"]).key, name, soft)

    def call(self, method: str, **params):
        response = self.api(method, **params)
        try:
            self._observe(response)
        except Exception:  # noqa: BLE001 -- a name is a decoration
            pass
        return response

    # -- sending -------------------------------------------------------------
    def chunks(self, markdown: str) -> list[str]:
        out = []
        for chunk in tgtext.chunks(markdown, MAX_REPLY):
            out += (tgtext.chunks(chunk, MAX_REPLY // 2)
                    if display_units(tgtext.to_html(chunk)) > MAX_REPLY else [chunk])
        return out

    def _params(self, out: Outbound) -> dict:
        if out.html is not None:
            params = {"text": out.html, "parse_mode": "HTML"}
        elif out.plain:
            params = {"text": out.markdown}
        else:
            params = {"text": tgtext.to_html(out.markdown), "parse_mode": "HTML"}
        params["link_preview_options"] = {"is_disabled": True}
        if out.buttons is not None:
            params["reply_markup"] = keyboard(out.buttons)
        if out.silent:
            params["disable_notification"] = True
        for k in ("entities",):
            if k in out.extra:
                params[k] = out.extra[k]
        return params

    def send(self, address: Address, out: Outbound) -> list[MessageRef]:
        params = dict(chat_id=address.chat, **self._params(out), **_thread_extra(address))
        if out.reply_to:
            params["reply_parameters"] = {"message_id": out.reply_to, "allow_sending_without_reply": True}
        response = self.call("sendMessage", **params)
        if not (response and response.get("ok")) and tgapi.formatting_error(response) \
                and out.html is None and not out.plain:
            # A bug in the converter, not anybody's content: send it unformatted.
            params["text"] = out.markdown
            params.pop("parse_mode", None)
            response = self.call("sendMessage", **params)
        if not (response and response.get("ok")):
            raise _failure(response)
        result = response.get("result")
        mid = result.get("message_id") if isinstance(result, dict) else None
        return [MessageRef(address, mid)] if mid else []

    def edit(self, ref: MessageRef, out: Outbound) -> bool:
        params = dict(chat_id=ref.address.chat, message_id=ref.id, **self._params(out))
        params.pop("disable_notification", None)
        response = self.call("editMessageText", **params)
        if not (response and response.get("ok")):
            raise _failure(response)
        return True

    def clear_buttons(self, ref: MessageRef) -> bool:
        response = self.call("editMessageReplyMarkup", chat_id=ref.address.chat, message_id=ref.id,
                             reply_markup={"inline_keyboard": []})
        return bool(response and response.get("ok"))

    def set_buttons(self, ref: MessageRef, rows) -> bool:
        response = self.call("editMessageReplyMarkup", chat_id=ref.address.chat, message_id=ref.id,
                             reply_markup=keyboard(rows))
        return bool(response and response.get("ok"))

    def delete(self, ref: MessageRef) -> bool:
        response = self.call("deleteMessage", chat_id=ref.address.chat, message_id=ref.id)
        return bool(response and response.get("ok"))

    def answer(self, callback: Callback, text: str | None = None, alert: bool = False) -> None:
        params = {"callback_query_id": callback.id}
        if text is not None:
            params["text"] = text
        if alert:
            params["show_alert"] = True
        try:
            self.call("answerCallbackQuery", **params)
        except Exception:  # noqa: BLE001
            pass

    def typing(self, address: Address) -> None:
        """Show the typing indicator, including in a forum's General topic.

        General messages arrive with no message_thread_id, and in a forum the
        indicator needs the explicit id even though sends must omit it. A plain
        group has no such topic and rejects the id, so one failure stops trying.
        """
        general = isinstance(address.chat, int) and address.chat < 0 and address.thread is None
        if general and address.chat not in self._no_general_typing:
            response = self.call("sendChatAction", chat_id=address.chat, action="typing",
                                 message_thread_id=GENERAL_THREAD_ID)
            if response and response.get("ok"):
                return
            if tgapi.transient(response):
                return  # A cooldown/outage says nothing about General support.
            self._no_general_typing.add(address.chat)
        self.call("sendChatAction", chat_id=address.chat, action="typing", **_thread_extra(address))

    def rename(self, address: Address, name: str) -> bool:
        if not address.thread or address.thread == GENERAL_THREAD_ID:
            return False
        response = self.call("editForumTopic", chat_id=address.chat, message_thread_id=address.thread, name=name)
        unchanged = (response or {}).get("error_code") == 400 and any(
            text in (response or {}).get("description", "").lower()
            for text in ("topic_not_modified", "topic is not modified"))
        return bool((response or {}).get("ok") or unchanged)

    def set_commands(self, commands: list[dict]) -> None:
        self.call("setMyCommands", commands=commands)

    # -- progress ------------------------------------------------------------
    def render_progress(self, state: Progress) -> str:
        """The turn's block: an italic header over a monospaced transcript,
        beneath the interim reply it continues, trimmed only from the front."""
        anchor = tgtext.to_html(state.anchor) if state.anchor else ""
        head = state.header
        prefix = anchor + "\n\n" if anchor else ""
        if state.done and not state.lines:
            return prefix + f"<i>{tgtext.escape(head)}</i>"
        body = "\n".join(state.lines) if state.lines else "thinking..."
        budget = min(PROGRESS_LIMIT, 4096 - display_units(anchor) - len(head) - 4)
        if len(body.encode("utf-16-le")) // 2 > budget:
            marker = "[earlier steps trimmed to fit]\n"
            remaining = max(0, budget - len(marker))
            cut = body.encode("utf-16-le")[-remaining * 2:] if remaining else b""
            body = marker + cut.decode("utf-16-le", errors="ignore")
        # Monospaced: it is full of paths and commands, which must stay
        # copyable and never be read as formatting. tgtext escapes them.
        return prefix + f"<i>{tgtext.escape(head)}</i>\n{tgtext.code_block(body)}"

    def progress(self, address: Address, turn: str, state: Progress,
                 ref: MessageRef | None = None) -> MessageRef | None:
        text = self.render_progress(state)
        if ref is None:
            response = self.call("sendMessage", chat_id=address.chat, text=text, parse_mode="HTML",
                                 link_preview_options={"is_disabled": True}, **_thread_extra(address))
            if response and response.get("ok"):
                mid = (response.get("result") or {}).get("message_id")
                return MessageRef(address, mid) if mid else None
            if tgapi.transient(response):
                raise _failure(response)
            return None
        response = self.call("editMessageText", chat_id=address.chat, message_id=ref.id, text=text,
                             parse_mode="HTML", link_preview_options={"is_disabled": True})
        if response and response.get("ok"):
            return ref
        if tgapi.transient(response):
            raise _failure(response)
        return None

    def render_agent(self, card: AgentProgress) -> str:
        clock = _clock(int(card.elapsed))
        steps = f" · {card.steps} step{'' if card.steps == 1 else 's'}" if card.steps else ""
        head = (f"<b>Subagent: {tgtext.escape(card.description)}</b>\n"
                f"<i>{tgtext.escape(f'{card.status} · {clock}{steps}')}</i>")
        body = card.report if card.status != "working" and card.report else "\n".join(card.lines)
        if not body.strip():
            return head
        if len(body) > AGENT_CARD_LIMIT:
            body = (body[:AGENT_CARD_LIMIT] + " [...]" if card.status != "working"
                    else "[earlier steps trimmed]\n" + body[-AGENT_CARD_LIMIT:])
        # Telegram's expandable blockquote keeps the card one line until opened.
        return f"{head}\n<blockquote expandable>{tgtext.escape(body)}</blockquote>"

    def agent(self, address: Address, turn: str, card: AgentProgress,
              ref: MessageRef | None = None, under: MessageRef | None = None) -> MessageRef | None:
        text = self.render_agent(card)
        if ref is None:
            extra = _thread_extra(address)
            if under:
                extra["reply_parameters"] = {"message_id": under.id, "allow_sending_without_reply": True}
            response = self.call("sendMessage", chat_id=address.chat, text=text, parse_mode="HTML",
                                 disable_notification=True, link_preview_options={"is_disabled": True}, **extra)
            mid = ((response or {}).get("result") or {}).get("message_id") if (response or {}).get("ok") else None
            return MessageRef(address, mid) if mid else None
        response = self.call("editMessageText", chat_id=address.chat, message_id=ref.id, text=text,
                             parse_mode="HTML", link_preview_options={"is_disabled": True})
        return ref if response and response.get("ok") else None

    # -- files ---------------------------------------------------------------
    def fetch(self, attachment, folder: pathlib.Path) -> pathlib.Path | None:
        """Pull an attachment onto the box, named with today's date."""
        info = self.call("getFile", file_id=attachment.file_id)
        if not (info and info.get("ok")):
            return None
        meta = info["result"]
        if (meta.get("file_size") or 0) > MAX_DOWNLOAD:
            return None
        token = config.secret("telegram.bot_token")
        url = tgapi.file_url(token, meta["file_path"])
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", attachment.name).strip("-") or "attachment"
        dest = folder / f"{time.strftime('%Y-%m-%d')}-{uuid.uuid4().hex[:10]}-{safe}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            with urllib.request.urlopen(url, timeout=180) as r, dest.open("xb") as fh:
                fh.write(r.read())
        except (urllib.error.URLError, OSError) as e:
            print(f"download failed: {type(e).__name__}", file=sys.stderr)
            return None
        return dest

    def upload(self, method: str, field: str, filename: str, blob: bytes, **params) -> dict | None:
        """POST a file to the Bot API as multipart/form-data, by hand: JSON
        cannot carry a file, and one content type is not worth a dependency."""
        token = config.secret("telegram.bot_token")
        if not token:
            return None
        boundary = f"----herald{uuid.uuid4().hex}"
        parts: list[bytes] = []
        for key, value in tgapi.outgoing(params).items():
            if value is None:
                continue
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n"
                         f"{value}\r\n".encode())
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\";"
                     f" filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n".encode())
        parts.append(blob)
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        req = urllib.request.Request(
            tgapi.method_url(token, method), data=b"".join(parts), method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        response = None
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                response = json.load(r)
        except urllib.error.HTTPError as error:
            # Telegram answers a refused upload with a 4xx whose body says why
            # ("message thread not found", "file too big"); keep it for the log.
            try:
                response = json.loads(error.read().decode("utf-8", "replace"))
            except (OSError, ValueError):
                response = {"ok": False, "error_code": error.code, "description": str(error.reason)}
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            response = None
        tglog.sent(method, params, response if isinstance(response, dict) else None, filename=filename)
        return response

    def send_file(self, address: Address, path, *, caption: str = "", kind: str = "document",
                  out: Outbound | None = None, blob: bytes | None = None) -> list[MessageRef]:
        """Photo and video play in the chat; Telegram refuses some as photos
        (over 10 MB, extreme aspect ratios), so those fall back to a document."""
        path = pathlib.Path(path)
        blob = path.read_bytes() if blob is None else blob
        common = {"chat_id": address.chat, **_thread_extra(address)}
        if caption:
            common["caption"] = caption[:1024]
        if out is not None and out.buttons:
            common["reply_markup"] = json.dumps(keyboard(out.buttons))
        response = None
        if kind in ("photo", "video"):
            video = kind == "video" or path.suffix.lower() in VIDEO
            if video:
                common.setdefault("supports_streaming", "true")
            method, field = ("sendVideo", "video") if video else ("sendPhoto", "photo")
            response = self.upload(method, field, path.name, blob, **common)
            common.pop("supports_streaming", None)
        if not (response and response.get("ok")):
            response = self.upload("sendDocument", "document", path.name, blob, **common)
        if not (response and response.get("ok")):
            raise _failure(response)
        mid = (response.get("result") or {}).get("message_id")
        return [MessageRef(address, mid)] if mid else []

    # -- durable jobs ----------------------------------------------------------
    def deliver_queued(self, op: str, payload: dict):
        if op == "bot":
            # A raw Bot API call queued before surfaces existed.
            params = dict(payload["params"])
            response = self.call(payload["method"], **params)
            if tgapi.formatting_error(response) and payload.get("fallback") is not None:
                params["text"] = payload["fallback"]
                params.pop("parse_mode", None)
                response = self.call(payload["method"], **params)
            if not (response and response.get("ok")):
                raise _failure(response)
            result = response.get("result")
            mid = result.get("message_id") if isinstance(result, dict) else None
            chat = params.get("chat_id")
            return [MessageRef(Address(NAME, chat, params.get("message_thread_id")), mid)] if mid else []
        return super().deliver_queued(op, payload)

    # -- the inbound loop ------------------------------------------------------
    def cursor(self, state: dict) -> dict:
        """What the core persists for this surface: the update offset, capped at
        the oldest update still in flight, so a crash re-delivers rather than
        skips it."""
        with self._inflight_lock:
            safe = min(self._inflight) if self._inflight else state.get("offset", 0)
        return {"offset": safe}

    def release(self, inbound: Inbound) -> None:
        with self._inflight_lock:
            for uid in inbound.meta.get("cursor") or []:
                self._inflight.discard(uid)

    def alive(self) -> bool:
        return time.monotonic() - self.beat < POLL_TIMEOUT * 3 + 60

    def stop(self) -> None:
        self._stop.set()

    def start(self, ingest, core) -> None:
        self.core = core
        state = core.state
        while not self._stop.is_set():
            self.beat = time.monotonic()
            resp = self.api("getUpdates", offset=state.get("offset", 0), timeout=POLL_TIMEOUT,
                            allowed_updates=["message", "edited_message", "callback_query"])
            self.beat = time.monotonic()
            if not resp or not resp.get("ok"):
                self._stop.wait(10)
                continue
            for update in resp.get("result", []):
                try:
                    tglog.received(update)
                    inbound = self.to_inbound(update, learn=True)
                    # The live offset advances here, synchronously, however long
                    # the update takes to handle: it is what tells the next
                    # getUpdates not to hand back what is already in flight.
                    # The persisted offset is capped by `cursor`.
                    with self._inflight_lock:
                        self._inflight.add(update["update_id"])
                    accepted = inbound is not None and ingest(inbound)
                except Exception as exc:  # noqa: BLE001
                    # Do not advance the offset until the request is durable.
                    with self._inflight_lock:
                        self._inflight.discard(update["update_id"])
                    print(f"incoming request not saved ({type(exc).__name__}); polling will retry",
                          file=sys.stderr)
                    self._stop.wait(5)
                    break
                if not accepted:
                    with self._inflight_lock:
                        self._inflight.discard(update["update_id"])
                state["offset"] = update["update_id"] + 1
            if not resp.get("result"):
                core.quiet()


SURFACE = TelegramSurface
