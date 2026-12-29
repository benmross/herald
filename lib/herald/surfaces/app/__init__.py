"""The Herald app: the iPhone and Mac apps as a surface.

The surfaces daemon serves the App API (server.py) over HTTPS on a tailnet
address, stores conversations in native.db (store.py), streams changes to the
apps over Server-Sent Events, records the turn event stream for the app's
timeline, and alerts the phone through APNs (apns.py). It replaces the Native
gateway, which emulated Telegram's Bot API so the old bridge could be pointed
at it: the core now talks to this adapter directly. See docs/app.md.

Keys. A conversation is `Address("app", chat, thread)`; thread None is
General (thread 0 in the API). `chat` is the chat id the store was created
with and keeps in its `meta` table. An install that used Telegram (or the
Native gateway) adopts the Telegram forum's chat id, so thread N's key is the
same `"<chat>:<N>"` its Telegram topic had, and every stored session, topic
choice and turn continues in the app. An install that never used Telegram gets
the chat `"app"`, and keys `"app:<N>"` / `"app:main"`. Message ids continue
above every id Telegram issued in that chat, so a reply to an imported
Telegram message still finds its session in the chat's reply namespace.

Other processes. A cycle or `herald notify` gets its own AppSurface. Its sends
go to the daemon's control socket (`control.sock` in the data directory, 0600),
so a private conversation's messages never touch the disk and pushes come from
one place. When the daemon is not running it writes to the store directly and
leaves an `announce` row; the daemon streams and pushes those when it starts.
"""
from __future__ import annotations

import base64
import html
import json
import mimetypes
import os
import pathlib
import queue
import re
import socket
import socketserver
import sqlite3
import ssl
import sys
import threading
import time

from ... import config, tgtext
from ..base import Surface
from ..model import (Address, AgentProgress, Attachment, Callback, Capabilities, Inbound, Location,
                     MessageRef, Outbound, Progress, ReplyTo, SurfaceError, TurnEvent)
from . import apns, pairing, relay, server, viewed
from .attention import Attention
from .store import GENERAL, NotFound, Store, html_to_plain

NAME = "app"
DEFAULT_DATA = pathlib.Path.home() / ".local/share/herald/apple-chat"
MAX_TEXT = 60000
SOCKET = "control.sock"
RPC_OPS = ("topic", "send", "edit", "delete", "clear_buttons", "set_buttons", "send_file", "progress")


def setting(name: str, default=None):
    value = config.get(f"surfaces.app.{name}")
    return default if value is None else value


def data_dir() -> pathlib.Path:
    return pathlib.Path(os.path.expanduser(str(setting("data_dir") or DEFAULT_DATA)))


def _buttons(rows):
    """Rows of Button as the store keeps them (the gateway's Telegram shape)."""
    if not rows:
        return None
    out = [[{"text": b.text, **({"url": b.url} if b.url else {"callback_data": b.data})} for b in row]
           for row in rows]
    return [r for r in out if r] or None


def _request_kind(out: Outbound) -> str:
    datas = [b.data or "" for row in out.buttons or [] for b in row]
    return ("approval" if any(d.startswith(("approve:", "deny:")) for d in datas) else
            "question" if any(d.startswith("question:") for d in datas) else "choice")


def _inbox(out: Outbound):
    """(kind, title) when a message belongs in the inbox: one surfaces.deliver
    marked because it is addressed to no conversation. The store also files
    whatever else lands in the Updates conversation. Questions, approvals and
    files asked or sent in a conversation stay there."""
    if out.extra.get("inbox"):
        return ("request" if out.kind == "request" and out.buttons else "notice", None)
    return None


def render(out: Outbound) -> tuple[str, str, str | None]:
    """(text_html, plain, markdown) of an Outbound."""
    if out.html is not None:
        text_html = out.html
        markdown = out.markdown or None
    elif out.plain:
        text_html, markdown = html.escape(out.markdown or "", quote=False), None
    else:
        text_html, markdown = tgtext.to_html(out.markdown or ""), out.markdown or None
    return text_html, html_to_plain(text_html), markdown


def _clock(seconds: int) -> str:
    return f"{seconds}s" if seconds < 60 else f"{seconds // 60}m {seconds % 60}s"


class _Control(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    surface = None


class _ControlHandler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            request = json.loads(self.rfile.readline(64 * 1024 * 1024) or b"{}")
            result = self.server.surface._serve_rpc(request.get("op"), request.get("args") or {})
            reply = {"ok": True, "result": result}
        except SurfaceError as exc:
            reply = {"ok": False, "error": str(exc), "transient": exc.transient}
        except Exception as exc:  # noqa: BLE001
            reply = {"ok": False, "error": type(exc).__name__, "transient": False}
        self.wfile.write(json.dumps(reply).encode() + b"\n")


class AppSurface(Surface):
    name = NAME
    arrival = "in the Herald app"
    reply_format = (
        r"The Herald app renders LaTeX math in replies. Use \(x^2\) for inline math "
        r"and \[\frac{a}{b}\] for display equations. Keep math outside backticks "
        "and code blocks unless the user wants the source."
    )
    private_note = "The app keeps a private conversation's messages in memory only, never on disk."
    capabilities = Capabilities(edits=True, buttons=True, files=True, topics=True, typing=True,
                                markdown=True, max_text=MAX_TEXT, location=True, tool_calls=True,
                                progress_under_reply=False, rename=True, events=True,
                                acknowledge_steer=False)

    def __init__(self, root: pathlib.Path | None = None):
        self._root = pathlib.Path(root) if root else None
        self._store: Store | None = None
        self._passive: Store | None = None
        self._open_lock = threading.Lock()
        self.serving = False             # this process owns the store (the daemon, or a test)
        self.ingest = None
        self.core = None
        self.private = lambda key: False
        self.alerts: queue.Queue = queue.Queue()
        self.pushes: list = []           # alerts sent, for diagnostics (bodies are not logged)
        self.attention = Attention()     # who is at a computer, and the alerts held for them
        self._stop = threading.Event()
        self._http = None
        self._control = None
        self._threads_started = False

    # -- identities and settings ----------------------------------------------
    @property
    def root(self) -> pathlib.Path:
        return self._root or data_dir()

    @staticmethod
    def devices() -> dict:
        return {str(k): str(v) for k, v in (setting("devices") or {}).items()}

    def _tls_paths(self):
        run = config.HOME / "run" / "apple-chat"
        return (pathlib.Path(os.path.expanduser(str(setting("tls_cert") or run / "server.crt"))),
                pathlib.Path(os.path.expanduser(str(setting("tls_key") or run / "server.key"))))

    def admits(self, ip: str) -> bool:
        """Whether a connection from `ip` gets a TLS handshake at all. With
        `devices` set, only those addresses (as before pairing codes). Without
        it, any tailnet address: a device then needs a token paired by code."""
        devices = self.devices()
        return ip in devices if devices else pairing.tailnet(ip)

    def ready(self) -> str | None:
        if not setting("host"):
            return "surfaces.app.host is not set (the tailnet address to serve on; `herald app setup`)"
        if setting("tls", True):
            cert, key = self._tls_paths()
            if not (cert.is_file() and key.is_file()):
                return f"no TLS certificate at {cert} (see docs/app.md)"
        elif setting("host") not in ("127.0.0.1", "::1"):
            return "surfaces.app.tls false is for a loopback host only"
        return None

    # -- the store ---------------------------------------------------------------
    def open(self) -> Store:
        """Open the store as its owner (the daemon, or a test)."""
        with self._open_lock:
            if self._store is None:
                self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
                floors = (0, 0)
                if setting("import_history", True):
                    try:
                        from .importer import herald_floors
                        floors = herald_floors()
                    except Exception as exc:  # noqa: BLE001
                        print(f"app: id floors unavailable ({type(exc).__name__})", file=sys.stderr)
                self._store = Store(self.root / "native.db", chat_id=self._initial_chat(),
                                    user_id=config.secret("telegram.user_id"),
                                    updates_thread=config.secret("telegram.updates_thread_id"),
                                    files_dir=self.root / "native-files", on_alert=self.alerts.put,
                                    phone_interim=setting("apns.interim", False),
                                    id_floor=floors[0], thread_floor=floors[1])
            self.serving = True
            return self._store

    @property
    def store(self) -> Store:
        return self._store if self._store is not None else self.open()

    @staticmethod
    def _initial_chat():
        """The chat a new store adopts: the configured one, else the Telegram
        forum's (so its keys continue), else "app"."""
        return setting("chat_id") or config.secret("telegram.chat_id") or "app"

    def _passive_store(self) -> Store:
        with self._open_lock:
            if self._passive is None:
                if not (self.root / "native.db").exists():
                    raise SurfaceError("the app surface has never run here")
                self._passive = Store(self.root / "native.db", files_dir=self.root / "native-files",
                                      passive=True)
            return self._passive

    def chat(self):
        """This surface's chat id, without creating anything."""
        if self._store is not None:
            return self._store.chat_id
        path = self.root / "native.db"
        if not path.exists():
            return None
        try:
            c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            try:
                row = c.execute("SELECT value FROM meta WHERE key='chat_id'").fetchone()
            finally:
                c.close()
        except sqlite3.Error:
            return None
        if row is None:
            return self._initial_chat()
        value = row[0]
        try:
            return int(value)
        except (TypeError, ValueError):
            return value

    def _updates_thread(self):
        if self._store is not None:
            return self._store.updates_thread
        path = self.root / "native.db"
        try:
            c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            try:
                row = c.execute("SELECT value FROM meta WHERE key='updates_thread'").fetchone()
            finally:
                c.close()
            if row and row[0]:
                return int(row[0])
        except sqlite3.Error:
            pass
        value = config.secret("telegram.updates_thread_id")
        return int(value) if value else None

    # -- keys ----------------------------------------------------------------------
    def address_for(self, key: str) -> Address | None:
        chat_s, sep, thread = (key or "").rpartition(":")
        if not sep:
            return None
        chat = self.chat()
        if chat is None or chat_s != str(chat):
            return None
        if thread == "main":
            return Address(NAME, chat, None)
        if not thread.isdigit():
            return None
        return Address(NAME, chat, int(thread))

    def owns(self, key: str) -> bool:
        """Keys adopted from Telegram (the chat is a Telegram chat id) resolve
        here first when both surfaces are enabled."""
        return isinstance(self.chat(), int) and self.address_for(key) is not None

    def unprompted_address(self, purpose: str = "updates") -> Address | None:
        chat = self.chat()
        if chat is None:
            return None
        thread = None if purpose == "general" else self._updates_thread()
        return Address(NAME, chat, thread)

    def scope(self, address: Address):
        # The chat id: imported Telegram messages keep their ids and were filed
        # under it, and the store's own ids start above every Telegram id.
        return address.chat

    def add_runtimes(self, topics: list) -> None:
        """Each topic's engine and the account it draws on, from the core."""
        core = self.core
        if core is None or not hasattr(core, "topic_runtimes") or not topics:
            return
        try:
            found = core.topic_runtimes([self._address(t["thread"]) for t in topics])
        except Exception:  # noqa: BLE001 -- the sidebar still loads without it
            return
        for t in topics:
            key = self._address(t["thread"]).key
            try:
                # Authoritative now, so a device that was away does not show
                # a finished conversation as working while it catches up.
                t["running"] = bool(core.running(key))
            except Exception:  # noqa: BLE001
                pass
            extra = found.get(key) or {}
            if extra.get("engine"):
                t["engine"] = extra["engine"]
            if extra.get("account"):
                t["account"] = extra["account"]

    def is_private(self, key: str) -> bool:
        return bool(self.private(key))

    @staticmethod
    def _thread(address: Address) -> int:
        return GENERAL if address.thread is None else int(address.thread)

    def _address(self, thread: int) -> Address:
        return Address(NAME, self.store.chat_id, None if not thread else thread)

    def _sync_private(self, address: Address) -> bool:
        """Whether this conversation is private now (the core decides); the
        store is told before anything of it is written."""
        private = bool(self.private(address.key))
        if private and not self.store.is_private(self._thread(address)):
            self.store.set_private(self._thread(address), True)
        return private

    # -- other processes ---------------------------------------------------------
    def _rpc(self, op: str, **args):
        """Ask the daemon to carry out one send. Returns _ABSENT when it is not running."""
        path = self.root / SOCKET
        if not path.exists():
            return _ABSENT
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(60)
                sock.connect(str(path))
                sock.sendall(json.dumps({"op": op, "args": args}).encode() + b"\n")
                data = b""
                while not data.endswith(b"\n"):
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    data += chunk
        except (ConnectionRefusedError, FileNotFoundError):
            return _ABSENT
        except OSError as exc:
            raise SurfaceError(f"app daemon unreachable ({type(exc).__name__})", transient=True) from exc
        reply = json.loads(data or b"{}")
        if not reply.get("ok"):
            raise SurfaceError(reply.get("error") or "app daemon refused", transient=bool(reply.get("transient")))
        return reply.get("result")

    def _serve_rpc(self, op: str, args: dict):
        if op not in RPC_OPS:
            raise SurfaceError(f"unknown op {op}")
        refs = lambda rs: [r.to_dict() for r in rs or [] if r]  # noqa: E731
        if op == "topic":
            from ...conversation import topics
            try:
                return topics.rpc(**args)
            except ValueError as exc:
                raise SurfaceError(str(exc)) from exc
        if op == "send":
            return refs(self.send(Address.from_dict(args["address"]), Outbound.from_dict(args["out"])))
        if op == "send_file":
            blob = base64.b64decode(args["blob"]) if args.get("blob") is not None else None
            out = Outbound.from_dict(args["out"]) if args.get("out") else None
            return refs(self.send_file(Address.from_dict(args["address"]), args["path"],
                                       caption=args.get("caption") or "", kind=args.get("kind") or "document",
                                       out=out, blob=blob))
        if op == "progress":
            got = self.progress(Address.from_dict(args["address"]), args.get("turn") or "",
                                Progress(**args["state"]), MessageRef.from_dict(args.get("ref")))
            return refs([got])
        ref = MessageRef.from_dict(args["ref"])
        if op == "edit":
            return self.edit(ref, Outbound.from_dict(args["out"]))
        if op == "delete":
            return self.delete(ref)
        if op == "clear_buttons":
            return self.clear_buttons(ref)
        if op == "set_buttons":
            from ..model import buttons as _rows
            return self.set_buttons(ref, _rows(args.get("rows") or []))

    def _remote(self, op: str, **args):
        """In a process that does not serve the app: the daemon, else _ABSENT."""
        if self.serving:
            return _ABSENT
        return self._rpc(op, **args)

    # -- sending -------------------------------------------------------------------
    def chunks(self, markdown: str) -> list[str]:
        return tgtext.chunks(markdown, MAX_TEXT)

    def send(self, address: Address, out: Outbound) -> list[MessageRef]:
        remote = self._remote("send", address=address.to_dict(), out=out.to_dict())
        if remote is not _ABSENT:
            return [MessageRef.from_dict(r) for r in remote]
        text_html, plain, markdown = render(out)
        store = self.store if self.serving else self._passive_store()
        try:
            private = self._sync_private(address) if self.serving else False
            m = store.bot_send(self._thread(address), text_html=text_html, plain=plain, markdown=markdown,
                               kind=out.kind, turn=out.turn, buttons=_buttons(out.buttons),
                               reply_to=out.reply_to, private=private, inbox=_inbox(out))
        except NotFound as exc:
            raise SurfaceError("no such conversation in the app") from exc
        except ValueError as exc:
            raise SurfaceError(str(exc)) from exc
        self._log("out", "send", address, m["id"], plain)
        if out.kind == "request" and out.buttons:
            self._request_event(store, address, m["id"], out, private)
        return [MessageRef(address, m["id"])]

    def _request_event(self, store, address: Address, message_id, out: Outbound, private: bool) -> None:
        """Something that needs the person, for the timeline's request cards
        (the core emits request.resolved when it is answered)."""
        kind = _request_kind(out)
        try:
            store.turn_event(self._thread(address), {
                "type": "request", "turn": out.turn, "at": time.time(),
                "data": {"message": message_id, "kind": kind, "prompt": out.markdown,
                         "options": [b.to_dict() for row in out.buttons for b in row]}},
                private=private)
        except Exception as exc:  # noqa: BLE001 -- the message itself landed
            print(f"app: request event not stored ({type(exc).__name__})", file=sys.stderr)

    def edit(self, ref: MessageRef, out: Outbound) -> bool:
        remote = self._remote("edit", ref=ref.to_dict(), out=out.to_dict())
        if remote is not _ABSENT:
            return bool(remote)
        text_html, plain, markdown = render(out)
        store = self.store if self.serving else self._passive_store()
        try:
            store.bot_edit(ref.id, text_html=text_html, plain=plain, markdown=markdown,
                           kind=None if out.kind == "system" else out.kind, turn=out.turn,
                           buttons=_buttons(out.buttons), literal=out.plain)
        except NotFound as exc:
            raise SurfaceError("message to edit not found") from exc
        return True

    def clear_buttons(self, ref: MessageRef) -> bool:
        return self.set_buttons(ref, [])

    def set_buttons(self, ref: MessageRef, rows) -> bool:
        remote = self._remote("set_buttons", ref=ref.to_dict(),
                              rows=[[b.to_dict() for b in row] for row in rows or []])
        if remote is not _ABSENT:
            return bool(remote)
        store = self.store if self.serving else self._passive_store()
        try:
            store.bot_edit(ref.id, buttons=_buttons(rows), markup_only=True)
        except NotFound:
            return False
        return True

    def delete(self, ref: MessageRef) -> bool:
        remote = self._remote("delete", ref=ref.to_dict())
        if remote is not _ABSENT:
            return bool(remote)
        store = self.store if self.serving else self._passive_store()
        return store.bot_delete(ref.id)

    def send_file(self, address: Address, path, *, caption: str = "", kind: str = "document",
                  out: Outbound | None = None, blob: bytes | None = None) -> list[MessageRef]:
        path = pathlib.Path(path)
        remote = self._remote("send_file", address=address.to_dict(), path=str(path), caption=caption,
                              kind=kind, out=out.to_dict() if out else None,
                              blob=base64.b64encode(blob).decode() if blob is not None else None)
        if remote is not _ABSENT:
            return [MessageRef.from_dict(r) for r in remote]
        data = path.read_bytes() if blob is None else blob
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        store = self.store if self.serving else self._passive_store()
        try:
            private = self._sync_private(address) if self.serving else store.is_private(self._thread(address))
            if private and not self.serving:
                raise SurfaceError("A private conversation's files are held by the running app surface only.")
            meta = store.save_file(data, path.name, mime, private=private,
                                   kind={"photo": "photo", "video": "video"}.get(kind, "document"))
            inbox = ("file", path.name) if out is not None and out.extra.get("inbox") else None
            m = store.bot_send(self._thread(address), text_html=html.escape(caption or "", quote=False),
                               plain=caption or "", markdown=caption or None,
                               kind=out.kind if out and out.kind != "system" else "notice",
                               turn=out.turn if out else None, buttons=_buttons(out.buttons if out else None),
                               files=[meta["file_id"]], private=private, inbox=inbox)
        except NotFound as exc:
            raise SurfaceError("no such conversation in the app") from exc
        self._log("out", "send_file", address, m["id"], caption, extra={"file": path.name})
        if self.serving:
            self._file_event(address, path, meta, private)
        return [MessageRef(address, m["id"])]

    def _file_event(self, address: Address, path, meta: dict, private: bool) -> None:
        """A file sent into a conversation is one of its outputs, and part of
        the turn running there, if any."""
        turn = None
        try:
            from ...conversation import core as core_mod
            live = core_mod._live_turns.get(address.key)
            turn = live.turn if live is not None else None
        except Exception:  # noqa: BLE001
            pass
        try:
            self.store.turn_event(self._thread(address), {
                "type": "files", "turn": turn, "at": time.time(),
                "data": {"path": str(path), "action": "sent", "file_id": meta["file_id"],
                         "name": meta["name"]}}, private=private)
        except Exception as exc:  # noqa: BLE001 -- the file itself landed
            print(f"app: file event not stored ({type(exc).__name__})", file=sys.stderr)

    def typing(self, address: Address) -> None:
        if self.serving:
            self.store.typing(self._thread(address))

    def answer(self, callback: Callback, text: str | None = None, alert: bool = False) -> None:
        if self.serving:
            self.store.answer_callback(callback.id, text, alert)

    def render_progress(self, state: Progress) -> str:
        head = state.header
        if state.done and not state.lines:
            return f"<i>{tgtext.escape(head)}</i>"
        body = "\n".join(state.lines) if state.lines else "thinking..."
        return f"<i>{tgtext.escape(head)}</i>\n{tgtext.code_block(body)}"

    def _progress_markdown(self, state: Progress) -> str:
        if state.done and not state.lines:
            return f"*{state.header}*"
        body = "\n".join(state.lines) if state.lines else "thinking..."
        return f"*{state.header}*\n```\n{body}\n```"

    def progress(self, address: Address, turn: str, state: Progress,
                 ref: MessageRef | None = None) -> MessageRef | None:
        if not self.serving:
            remote = self._rpc("progress", address=address.to_dict(), turn=turn,
                               state=_state_dict(state), ref=ref.to_dict() if ref else None)
            if remote is not _ABSENT:
                return MessageRef.from_dict(remote[0]) if remote else None
        text_html = self.render_progress(state)
        return self._card(address, turn, text_html, self._progress_markdown(state), ref)

    def _card(self, address, turn, text_html, markdown, ref, reply_to=None) -> MessageRef | None:
        store = self.store
        plain = html_to_plain(text_html)
        if ref is not None:
            try:
                store.bot_edit(ref.id, text_html=text_html, plain=plain, markdown=markdown, kind="progress",
                               turn=turn)
                return ref
            except NotFound:
                pass
        try:
            m = store.bot_send(self._thread(address), text_html=text_html, plain=plain, markdown=markdown,
                               kind="progress", turn=turn, reply_to=reply_to, private=self._sync_private(address))
        except NotFound:
            return None
        return MessageRef(address, m["id"])

    def render_agent(self, card: AgentProgress) -> str:
        clock = _clock(int(card.elapsed))
        steps = f" · {card.steps} step{'' if card.steps == 1 else 's'}" if card.steps else ""
        head = (f"<b>Subagent: {tgtext.escape(card.description)}</b>\n"
                f"<i>{tgtext.escape(f'{card.status} · {clock}{steps}')}</i>")
        body = card.report if card.status != "working" and card.report else "\n".join(card.lines)
        return f"{head}\n<blockquote>{tgtext.escape(body)}</blockquote>" if body.strip() else head

    def agent(self, address: Address, turn: str, card: AgentProgress,
              ref: MessageRef | None = None, under: MessageRef | None = None) -> MessageRef | None:
        if not self.serving:
            return None
        text_html = self.render_agent(card)
        body = card.report if card.status != "working" and card.report else "\n".join(card.lines)
        markdown = f"**Subagent: {card.description}**\n*{card.status} · {_clock(int(card.elapsed))}*" + (
            f"\n\n{body}" if body.strip() else "")
        return self._card(address, turn, text_html, markdown, ref, reply_to=under.id if under else None)

    def turn_done(self, address: Address, turn: str, state: str) -> None:
        if self.serving and turn:
            self.store.turn_finished(self._thread(address), turn, state)
            # Messages queued behind this turn go now (from a thread of their
            # own: the turn's thread still holds the conversation's lock).
            threading.Thread(target=self._flush_when_free, args=(self._thread(address),),
                             name="app-queue", daemon=True).start()

    def tool_detail(self, address: Address, turn: str, detail: str) -> None:
        if self.serving:
            self.store.event({"type": "tools", "thread": self._thread(address), "turn": turn})

    def event(self, address: Address, event: TurnEvent) -> None:
        if not self.serving:
            return
        private = event.private or bool(self.private(address.key))
        if private:
            self._sync_private(address)
        if event.type == "context":
            # A gauge reading: only the latest matters, and /v1/context has it.
            self.store.event({"type": "context", "thread": self._thread(address), **event.data})
            return
        self.store.turn_event(self._thread(address), {"type": event.type, "turn": event.turn,
                                                     "data": event.data, "at": event.at}, private=private)

    def rename(self, address: Address, name: str) -> bool:
        if address.thread is None or not self.serving:
            return False
        try:
            self.store.rename_topic(int(address.thread), name, by_user=False)
        except (NotFound, ValueError):
            return False
        return True

    def set_commands(self, commands: list[dict]) -> None:
        self.store.set_commands(commands)

    def fetch(self, attachment, folder: pathlib.Path) -> pathlib.Path | None:
        meta, data, path = self.store.open_file(attachment.file_id)
        if not meta:
            return None
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", attachment.name or meta.get("name") or "").strip("-") or "attachment"
        dest = pathlib.Path(folder) / f"{time.strftime('%Y-%m-%d')}-{safe}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            # Multiple uploads can have the same name, even in one message.
            # Reserve atomically across concurrent turns and never truncate.
            base = dest
            number = 1
            while True:
                try:
                    output = dest.open("xb")
                    break
                except FileExistsError:
                    number += 1
                    dest = base.with_name(f"{base.stem}-{number}{base.suffix}")
            with output:
                if data is not None:
                    output.write(data)
                else:
                    with open(path, "rb") as src:
                        while chunk := src.read(1 << 20):
                            output.write(chunk)
        except OSError as exc:
            print(f"app: attachment not copied ({type(exc).__name__})", file=sys.stderr)
            return None
        return dest

    # -- inbound -----------------------------------------------------------------
    def bot_user(self) -> dict:
        return {"id": 7000000001, "is_bot": True, "first_name": config.get("agent.name") or "Herald",
                "username": "herald_native_bot", "can_join_groups": True,
                "can_read_all_group_messages": True, "supports_inline_queries": False}

    def bootstrap(self, device: str) -> dict:
        return server.api_bootstrap(self, device)

    def agent_messages(self, thread: int, agent: str = "") -> list[dict]:
        """Read only exchanges touching this topic or the requested assignment."""
        from ... import db
        topic = self._address(thread).key
        if not self.store.topic(thread) or self.store.is_private(thread) or self.is_private(topic):
            return []
        task = None
        if agent:
            if not agent.startswith("managed-"):
                return []
            jobs = db.query("SELECT coalesce(task_id,id) FROM agent_jobs WHERE id=? AND topic=?",
                            (agent.removeprefix("managed-"), topic))
            if not jobs:
                return []
            task = jobs[0][0]
        messages = [dict(r) for r in db.query("""
            SELECT 'instruction-'||i.id AS id, 'Main session' AS sender, j.name AS recipient,
                   i.body, i.created, 0 AS outgoing, CASE WHEN i.historical THEN 'history'
                   WHEN i.offered IS NOT NULL THEN 'offered' WHEN j.finished IS NOT NULL
                   OR j.suppressed THEN 'unsent' ELSE 'pending' END AS status
            FROM agent_instructions i JOIN agent_jobs j ON j.id=i.job
            WHERE j.topic=? AND (? IS NULL OR coalesce(j.task_id,j.id)=?)""", (topic, task, task))]
        peer = "work-" + task if task else None
        hidden = set()
        for r in db.query("""
            SELECT 'peer-'||m.id AS id, a.name AS sender, b.name AS recipient,
                   a.topic AS src, b.topic AS dst, m.body, m.created,
                   m.sender IS ? AS outgoing, CASE WHEN m.offered IS NOT NULL THEN 'offered' WHEN m.expires<=?
                   THEN 'expired' ELSE 'pending' END AS status
            FROM agent_messages m JOIN agent_peers a ON a.id=m.sender
            JOIN agent_peers b ON b.id=m.recipient
            WHERE (a.topic=? OR b.topic=?) AND (? IS NULL OR m.sender=? OR m.recipient=?)""",
                          (peer, time.time(), topic, topic, peer, peer, peer)):
            message = dict(r)
            other = {message.pop("src"), message.pop("dst")} - {topic}
            for key in other:
                tail = key.rsplit(":", 1)[-1]
                if self.is_private(key) or self.store.is_private(int(tail) if tail.isdigit() else 0):
                    hidden.add(key)
            if not other & hidden:
                messages.append(message)
        for m in messages:
            m["outgoing"] = bool(m["outgoing"])     # sent by the worker asked about
        return sorted(messages, key=lambda m: m["created"])

    def agent_prompt(self, thread: int, turn: str, agent: str) -> dict:
        """Link earlier runs by assignment or legacy saved engine session, never by the worker's display name."""
        from ... import db
        if not turn or not agent.startswith("managed-") or not self.store.topic(thread) or self.store.is_private(thread):
            return {"prompt": None}
        topic = self._address(thread).key
        rows = db.query("""SELECT brief, generation, engine, session, created, task_id FROM agent_jobs
                           WHERE id=? AND topic=? AND parent_turn=?""",
                        (agent.removeprefix("managed-"), topic, turn))
        if not rows:
            return {"prompt": None}
        job = rows[0]
        reply = {"prompt": job["brief"]}
        if job["task_id"] or job["session"]:
            earlier = db.query("""SELECT 'managed-' || id AS agent, parent_turn AS turn,
                                         coalesce(started, created) AS started, state, brief AS prompt
                                  FROM agent_jobs WHERE topic=? AND generation=? AND engine=?
                                  AND (task_id=? OR (task_id IS NULL AND session=? AND session!=''))
                                  AND created<? ORDER BY created, id""",
                               (topic, job["generation"], job["engine"], job["task_id"], job["session"], job["created"]))
            if earlier:
                reply["earlier"] = [dict(row) for row in earlier]
        return reply

    def tools(self, thread: int, turn: str) -> list:
        if not turn or self.store.is_private(thread):
            return []
        try:
            from ... import db
            rows = db.query("SELECT tool_id, name, input, output, state, started, ms FROM native_tools "
                            "WHERE turn=? AND chat_id=? AND thread_id IS ? ORDER BY started, rowid",
                            (turn, self.store.chat_id, thread or None))
        except sqlite3.OperationalError:
            return []
        return [{"id": r["tool_id"], "name": r["name"], "input": r["input"], "output": r["output"],
                 "state": r["state"], "ms": r["ms"], "started": r["started"]} for r in rows]

    def observe_name(self, thread: int, name: str) -> None:
        if self.core is not None and thread:
            try:
                self.core.observe_topic(self._address(thread).key, name)
            except Exception:  # noqa: BLE001 -- a name is a decoration
                pass

    def to_inbound(self, sent: list[dict]) -> Inbound:
        """The person's stored message(s) as one Inbound."""
        store = self.store
        first = sent[0]
        thread = first["thread"]
        address = self._address(thread)
        attachments = []
        for m in sent:
            for fid in m.get("files") or []:
                meta = store.file_meta(fid) or {}
                attachments.append(Attachment(meta.get("name") or "file", fid,
                                              meta.get("kind") if meta.get("kind") in ("photo", "audio", "video") else "document",
                                              meta.get("mime"), meta.get("size")))
        reply = None
        if first.get("reply_to"):
            ref = store.message(first["reply_to"])
            if ref:
                reply = ReplyTo(ref["id"], ref.get("plain") or "", "herald" if ref["from_bot"] else "user")
        location = None
        if loc := first.get("location"):
            location = Location(loc["latitude"], loc["longitude"], loc.get("accuracy"), False)
        return Inbound(kind="message", address=address, owner=True, ref=MessageRef(address, first["id"]),
                       refs=[m["id"] for m in sent[1:]], text=first.get("plain") or "",
                       attachments=attachments, reply_to=reply, location=location,
                       topic_name=store.topic_name(thread) if thread else None, date=int(first["date"]),
                       general=thread == GENERAL, uid=f"app:{store.chat_id}:{first['id']}")

    def _hand(self, inbound: Inbound) -> None:
        if self.ingest is None:
            raise server.Refused()
        try:
            self.ingest(inbound)
        except Exception as exc:  # noqa: BLE001 -- the app is told to send it again
            print(f"app: incoming message not saved ({type(exc).__name__})", file=sys.stderr, flush=True)
            raise server.Refused() from exc

    def receive(self, thread: int, text: str, *, reply_to=None, files=(), location=None) -> list[dict]:
        """A message from the app: stored, then handed to the core."""
        sent = self.store.user_send(thread, text, reply_to=reply_to, files=files, location=location)
        for m in sent:
            self._log("in", "message", self._address(thread), m["id"], m.get("plain"))
        self._hand(self.to_inbound(sent))
        return [self.store.app_message(m) for m in sent]

    def receive_tap(self, message_id: int, data: str) -> None:
        m, qid = self.store.tap(message_id, data)
        address = self._address(m["thread"])
        ref = MessageRef(address, m["id"])
        label = next((b.get("text") for row in m.get("buttons") or [] for b in row
                      if b.get("callback_data") == data), None)
        self._hand(Inbound(kind="callback", address=address, owner=True, ref=ref,
                           callback=Callback(qid, data, ref, m.get("plain") or "", {"label": label}),
                           uid=f"app-tap:{qid}"))
        self.store.inbox_done(m["id"])

    # -- the context panel, session controls and queued sends ----------------------
    def _need_core(self):
        if self.core is None:
            raise server.Refused()
        return self.core

    @staticmethod
    def _worker_sessions(topic: str) -> list[list[str]]:
        """Group runs oldest first without sending engine session IDs to clients."""
        from ... import db
        groups = {}
        for row in db.query("""SELECT id, generation, engine, session, task_id FROM agent_jobs
                               WHERE topic=? AND started IS NOT NULL
                               AND (task_id IS NOT NULL OR session != '') ORDER BY created, id""", (topic,)):
            key = (row["generation"], row["engine"], row["task_id"] is None, row["task_id"] or row["session"])
            groups.setdefault(key, []).append("managed-" + row["id"])
        return [runs for runs in groups.values() if len(runs) > 1]

    def context(self, thread: int) -> dict:
        """GET /v1/context: the session (from the core) and what this
        conversation's turn events say about its requests, outputs, plan and
        agents (from the store)."""
        store = self.store
        if not store.topic(thread):
            raise NotFound(thread)
        address = self._address(thread)
        info = dict(self._need_core().context(address))
        events = store.recent_turn_events(thread, ("files", "todos", "agent.started", "agent.finished",
                                                   "request", "request.resolved"))
        resolved = {e["data"].get("message") for e in events if e["event"] == "request.resolved"}
        requests = []
        for e in events:
            if e["event"] != "request" or e["data"].get("message") in resolved:
                continue
            m = store.message(e["data"].get("message") or 0)
            if m and m.get("buttons") and not m.get("deleted"):
                requests.append({**e["data"], "turn": e["turn"], "at": e["at"]})
        outputs = [{"path": e["data"].get("path"), "action": e["data"].get("action"), "turn": e["turn"],
                    "at": e["at"], **({"file_id": e["data"]["file_id"]} if e["data"].get("file_id") else {})}
                   for e in events if e["event"] == "files"]
        todos = info.pop("todos", None)
        if todos is None:
            last = [e for e in events if e["event"] == "todos" and not e["data"].get("agent")]
            todos = last[-1]["data"].get("items") or [] if last else []
        last_turn = (info.get("running") or {}).get("turn") or next(
            (e["turn"] for e in reversed(events) if e["event"].startswith("agent.")), None)
        agents: dict = {}
        for e in events:
            if not e["event"].startswith("agent.") or e["turn"] != last_turn and not str(
                    e["data"].get("id")).startswith("managed-"):
                continue
            a = agents.setdefault(e["data"].get("id"), {"id": e["data"].get("id"), "description": "",
                                                        "state": "running"})
            if e["event"] == "agent.started":
                a["description"] = e["data"].get("description") or a["description"]
            else:
                a["state"] = e["data"].get("state") or "done"
                if e["turn"] != last_turn:
                    agents.pop(e["data"].get("id"), None)
        private = bool(info.get("private")) or store.is_private(thread)
        return {**info, "requests": requests, "outputs": outputs[-200:], "todos": todos,
                "agents": list(agents.values()), "queued": store.queued(thread),
                "worker_sessions": [] if private else self._worker_sessions(address.key),
                "topic_files": self._need_core().topic_files(address),
                "private": private}

    def topic_files(self, thread: int, body: dict) -> dict:
        """POST /v1/topic-files: link or unlink a note that new sessions start with."""
        topic = self.store.topic(thread)
        if not topic:
            raise NotFound(thread)
        if topic.get("bot"):
            raise ValueError("That conversation belongs to another bot.")
        return self._need_core().topic_files(self._address(thread), str(body.get("action") or ""),
                                             str(body.get("path") or ""), body.get("force") is True)

    def usage(self, *, cached: bool = False) -> dict:
        return self._need_core().usage(cached=cached)

    def models(self) -> dict:
        return self._need_core().models()

    def session_control(self, thread: int, body: dict) -> dict:
        if not self.store.topic(thread):
            raise NotFound(thread)
        address = self._address(thread)
        if self.store.topic(thread).get("bot"):
            raise ValueError("That conversation belongs to another bot.")
        result = self._need_core().control(address, {k: body.get(k) for k in
                                                      ("engine", "model", "effort", "account", "new", "resume")})
        context = self.context(thread)
        return {"context": context, **({"pending": True} if result.get("pending") else {})}

    def _turn_running(self, thread: int) -> bool:
        core = self.core
        if core is None or not hasattr(core, "running"):
            return False
        try:
            return bool(core.running(self._address(thread).key))
        except Exception:  # noqa: BLE001
            return False

    def send_or_queue(self, thread: int, text: str, *, reply_to=None, files=()) -> dict:
        """POST /v1/send with queue: held while a turn runs, else sent now."""
        if self._turn_running(thread):
            item = self.store.queue_add(thread, text, reply_to=reply_to, files=files)
            if not self._turn_running(thread):
                # The turn ended while this was being queued.
                self._flush_queue(thread)
            return {"queued": item}
        sent = self.receive(thread, text, reply_to=reply_to, files=files)
        return {"message": sent[0], "messages": sent}

    def unqueue(self, item_id: int) -> dict:
        return self.store.queue_remove(item_id)

    _queue_lock = threading.Lock()

    def _flush_when_free(self, thread: int, wait: float = 10.0) -> None:
        deadline = time.monotonic() + wait
        while self._turn_running(thread) and time.monotonic() < deadline and not self._stop.is_set():
            time.sleep(0.05)
        self._flush_queue(thread)

    def _flush_queue(self, thread: int) -> int:
        """Send what was queued in a conversation, oldest first, each as its
        own message, once no turn runs there."""
        with self._queue_lock:
            if self._turn_running(thread):
                return 0
            items = self.store.queue_take(thread)
            for item in items:
                try:
                    self.receive(thread, item["text"], reply_to=item.get("reply_to"), files=item.get("files") or ())
                except Exception as exc:  # noqa: BLE001 -- the next one may still go
                    print(f"app: a queued message was not sent ({type(exc).__name__})", file=sys.stderr, flush=True)
            return len(items)

    def _log(self, direction, method, address, message_id, text, extra=None) -> None:
        try:
            from ... import tglog
            tglog.record(NAME, direction, method, address.chat, address.thread, message_id, ok=True,
                         text=text, extra=extra)
        except Exception:  # noqa: BLE001 -- the log is a record, never a reason to fail
            pass

    # -- the daemon ----------------------------------------------------------------
    def _alert_worker(self):
        while not self._stop.is_set():
            try:
                alert = self.alerts.get(timeout=1)
            except queue.Empty:
                alert = None
            try:
                for late in self.attention.release():
                    if self.store.awaiting(late):
                        self._alert(late)
                if alert is None:
                    continue
                if "clear" in alert:
                    if self.attention.clearing(alert["clear"]):
                        self._push(alert)
                elif not self.attention.hold(alert):
                    self._alert(alert)
            except Exception as exc:  # noqa: BLE001
                print("app: push failed", type(exc).__name__, file=sys.stderr, flush=True)

    def _alert(self, alert: dict) -> None:
        self.attention.sent(alert.get("thread", 0))
        # What has been read, so the phone can take older alerts down with
        # this one even when iOS never woke it for the silent clear.
        self._push(dict(alert, read=self.store.read_marks(), resolved=list(self.attention.resolved)))

    def _push(self, alert: dict) -> None:
        self.pushes.append({"thread": alert.get("thread"), "message_id": (alert.get("info") or {}).get("message_id")})
        for device, token in self.store.push_devices() or [(None, None)]:
            entry = pairing.relay(self.root, device) if device else None
            if not entry:
                apns.deliver(token, alert)
                continue
            try:
                apns.deliver(token, alert, relay=entry)
            except relay.Gone:
                # The phone's token is dead too, so it stops counting as a
                # device that gets alerts until the app registers again.
                if pairing.drop_relay(self.root, device, entry["handle"]):
                    self.store.drop_push_token(device, token)
                print("app: the push relay no longer knows a device; its entry was removed",
                      file=sys.stderr, flush=True)

    def _housekeeping(self):
        swept = 0.0
        while not self._stop.is_set():
            try:
                self.store.announce_pending()
                self.store.flush_clears()
                for thread in self.store.queued_threads():
                    self._flush_queue(thread)
                if time.monotonic() - swept > 30:
                    swept = time.monotonic()
                    self.store.sweep(float(config.get("telegram.log_days", 30) or 0))
            except Exception as exc:  # noqa: BLE001
                print("app: housekeeping failed", type(exc).__name__, file=sys.stderr, flush=True)
            self._stop.wait(1)

    def _image_index(self):
        """Keep the index of viewed images near current, so opening one is a
        lookup. A step opened before its turn comes is indexed on the spot."""
        while not self._stop.wait(60):
            viewed.refresh(self.root)
            if self._stop.wait(900):
                return

    def _import(self):
        try:
            from . import importer
            counts = importer.run(self.store, chat_db=self.root / "chat.db")
            with self.store.lock:
                self.store._set_meta("imported", json.dumps({"at": time.time(), "counts": counts}))
            if counts.get("telegram_messages") or counts.get("telegram_updated") or counts.get("transcript_messages"):
                self.store.event({"type": "resync"}, persist=True)
            print("app: history import", json.dumps(counts), flush=True)
        except Exception as exc:  # noqa: BLE001
            print("app: history import failed", type(exc).__name__, file=sys.stderr, flush=True)

    def start_background(self, *, history: bool | None = None) -> None:
        """Everything but the HTTPS server: alerts, housekeeping, the control
        socket, and (once) the history import."""
        if self._threads_started:
            return
        self._threads_started = True
        store = self.open()
        store.end_all_private()
        store.announce_pending()
        store.inbox_backfill()
        for target in (self._alert_worker, self._housekeeping, self._image_index):
            threading.Thread(target=target, name=f"app-{target.__name__}", daemon=True).start()
        sock = self.root / SOCKET
        try:
            sock.unlink()
        except FileNotFoundError:
            pass
        old = os.umask(0o077)
        try:
            self._control = _Control(str(sock), _ControlHandler)
        finally:
            os.umask(old)
        self._control.surface = self
        threading.Thread(target=self._control.serve_forever, name="app-control", daemon=True).start()
        if history if history is not None else setting("import_history", True):
            threading.Thread(target=self._import, name="app-import", daemon=True).start()

    def make_server(self, host: str, port: int, *, tls: bool = True):
        http = server.AppServer((host, port), server.handler_for(self))
        http.allowed = self.devices
        http.admits = self.admits
        if tls:
            cert, key = self._tls_paths()
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            http.context = context
        return http

    def _renew(self):
        name = setting("cert_name")
        if not name:
            return
        import subprocess
        cert, key = self._tls_paths()
        while not self._stop.wait(86400):
            try:
                subprocess.run(["tailscale", "cert", "--min-validity=336h", "--cert-file", str(cert),
                                "--key-file", str(key), str(name)], check=True, timeout=120)
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(cert, key)
                if self._http is not None:
                    self._http.context = context
            except (OSError, subprocess.SubprocessError, ssl.SSLError):
                print("app: tailnet certificate renewal failed", file=sys.stderr, flush=True)

    def start(self, ingest, core) -> None:
        self.ingest, self.core = ingest, core
        self.start_background()
        if self._http is None:
            self._http = self.make_server(str(setting("host")), int(setting("port", 8471)),
                                          tls=bool(setting("tls", True)))
            threading.Thread(target=self._renew, name="app-cert", daemon=True).start()
            print(f"app: serving on {setting('host')}:{setting('port', 8471)}", flush=True)
        self._http.serve_forever()

    def alive(self) -> bool:
        return not self._stop.is_set()

    def stopping(self) -> bool:
        return self._stop.is_set()

    def stop(self) -> None:
        self._stop.set()
        for srv in (self._http, self._control):
            if srv is not None:
                try:
                    srv.shutdown()
                    srv.server_close()
                except Exception:  # noqa: BLE001
                    pass
        if self._store is not None:
            with self._store.lock:
                self._store.events_cond.notify_all()


class _Absent:
    pass


_ABSENT = _Absent()


def _state_dict(state: Progress) -> dict:
    return {"status": state.status, "elapsed": state.elapsed, "step_count": state.step_count,
            "header": state.header, "lines": list(state.lines), "steps": [],
            "anchor": state.anchor, "thinking": state.thinking, "done": state.done}


SURFACE = AppSurface
