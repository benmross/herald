"""The App API: HTTPS on the tailnet for the iPhone and Mac apps.

Every request carries a device token (`Authorization: Bearer`). Only listed
source addresses are served at all (`surfaces.app.devices`, address -> device
name), and the first token a device presents pins its SHA-256 digest in
chat.db; a different token from that address is refused from then on. A
browser request (any `Origin` header) is refused, so a page on the tailnet
cannot ride a cookie or a cached token.

The endpoints and JSON shapes are those of docs/NATIVE.md in the app's
repository, so app 3.0 needs no change. New: `GET /v1/events` returns a
conversation's turn events, and the stream carries them as `turn_event`
(clients ignore types they do not know).

Never log message text, tokens or secrets; failures are logged by type only.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import ssl
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .store import MEMORY_UPLOAD, NotFound, api_chat

MAX_DISK_UPLOAD = 1024 ** 3
MAX_JSON = 1024 ** 2


def log(*parts):
    print("app:", *parts, file=sys.stderr, flush=True)


# ------------------------------------------------------------- device access
def chat_db(root: Path):
    c = sqlite3.connect(str(root / "chat.db"), timeout=10)
    c.execute("CREATE TABLE IF NOT EXISTS devices(name PRIMARY KEY, digest)")
    return c


_auth_lock = threading.Lock()


def authorize(root: Path, ip: str, token: str, devices: dict):
    """The device name for this source address and token, or None. The first
    token a device presents pins its digest."""
    device = (devices or {}).get(ip)
    if not device or not re.fullmatch("[a-f0-9]{64}", token or ""):
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    with _auth_lock:
        c = chat_db(root)
        try:
            with c:
                c.execute("INSERT OR IGNORE INTO devices VALUES (?,?)", (device, digest))
                pinned = c.execute("SELECT digest FROM devices WHERE name=?", (device,)).fetchone()[0]
        finally:
            c.close()
    return device if hmac.compare_digest(pinned, digest) else None


def stream_file(handler, meta, data, path, *, disposition=True):
    size = len(data) if data is not None else os.path.getsize(path)
    start, end = 0, size - 1
    rng = handler.headers.get("Range", "")
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
    status = 200
    if match and size:
        a, b = match.groups()
        if a:
            start, end = int(a), min(int(b), size - 1) if b else size - 1
        elif b:
            start, end = max(0, size - int(b)), size - 1
        if start > end or start >= size:
            handler.send_response(416)
            handler.send_header("Content-Range", f"bytes */{size}")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        status = 206
    handler.send_response(status)
    handler.send_header("Content-Type", meta.get("mime") or "application/octet-stream")
    handler.send_header("Content-Length", str(end - start + 1))
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Cache-Control", "private, max-age=86400")
    if status == 206:
        handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    if disposition:
        handler.send_header("Content-Disposition",
                            "inline; filename*=UTF-8''" + urllib.parse.quote(meta.get("name") or "file"))
    handler.end_headers()
    if data is not None:
        handler.wfile.write(data[start:end + 1])
        return
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as src:
        src.seek(start)
        left = end - start + 1
        while left:
            chunk = src.read(min(left, 1 << 20))
            if not chunk:
                break
            handler.wfile.write(chunk)
            left -= len(chunk)


class Refused(Exception):
    """The core could not accept the message; the app should try again."""


class AppHandler(BaseHTTPRequestHandler):
    surface = None          # the AppSurface serving this API
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status: int, body):
        data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def device(self, query):
        if "Origin" in self.headers:
            return None
        token = self.headers.get("Authorization", "")
        token = token[7:].strip() if token.lower().startswith("bearer ") else self.headers.get("X-Herald", "")
        if not token and self.path.startswith("/v1/file/"):
            token = (query.get("access_token") or [""])[-1]
        s = self.surface
        return authorize(s.root, self.client_address[0], token, s.devices())

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_JSON:
            raise ValueError("too large")
        data = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("object")
        return data

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_PATCH(self):
        self.dispatch("PATCH")

    def dispatch(self, verb: str):
        drained = False
        try:
            self.connection.settimeout(120)
            url = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(url.query)
            device = self.device(query)
            if not device:
                self.close_connection = True
                return self.reply(403, {"error": "forbidden"})
            path = url.path.rstrip("/")
            if verb == "POST" and path == "/v1/upload":
                drained = True
                return self.upload()
            if verb == "GET" and path == "/v1/stream":
                return self.stream(int((query.get("since") or ["0"])[-1] or 0))
            if verb == "GET" and path.startswith("/v1/file/"):
                return self.file(path[len("/v1/file/"):])
            body = self.body() if verb in ("POST", "PATCH") else {}
            drained = True
            self.reply(200, self.route(verb, path, query, body, device))
        except (NotFound, KeyError):
            self.reply(404, {"error": "not found"})
        except Refused:
            self.reply(503, {"error": "Herald could not take that message; send it again."})
        except (ValueError, TypeError, AttributeError) as e:
            if not drained:
                self.close_connection = True
            self.reply(400, {"error": str(e)[:200] if isinstance(e, ValueError) else type(e).__name__})
        except (BrokenPipeError, ConnectionResetError, TimeoutError, ssl.SSLError):
            self.close_connection = True
        except Exception as exc:  # noqa: BLE001
            log("request failed", type(exc).__name__)
            self.close_connection = True
            try:
                self.reply(500, {"error": "internal"})
            except OSError:
                pass

    def route(self, verb, path, query, body, device):
        sf = self.surface
        s = sf.store
        q = lambda k, d=None: (query.get(k) or [d])[-1]  # noqa: E731
        if verb == "GET" and path == "/v1/bootstrap":
            return sf.bootstrap(device)
        if verb == "GET" and path == "/v1/messages":
            def num(k):
                v = q(k)
                return int(v) if v not in (None, "") else None
            return {"messages": s.page(int(q("thread", "0") or 0), before=num("before"), after=num("after"),
                                       limit=num("limit") or 50)}
        if verb == "POST" and path == "/v1/send":
            files = body.get("files") or []
            if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
                raise ValueError("files")
            sent = sf.receive(int(body.get("thread") or 0), str(body.get("text") or ""),
                              reply_to=body.get("reply_to"), files=files)
            return {"message": sent[0], "messages": sent}
        if verb == "POST" and path == "/v1/tap":
            sf.receive_tap(int(body["message_id"]), str(body["data"]))
            return {"ok": True}
        if verb == "POST" and path == "/v1/topics":
            return {"topic": s.create_topic(str(body.get("name") or ""))}
        if verb == "PATCH" and path.startswith("/v1/topics/"):
            thread = int(path.rsplit("/", 1)[1])
            topic = s.patch_topic(thread, body)
            if body.get("name") is not None:
                sf.observe_name(thread, topic["name"])
            return {"topic": topic}
        if verb == "POST" and path == "/v1/read":
            topic = s.mark_read(int(body.get("thread") or 0), int(body["message_id"]))
            return {"ok": True, "unread": topic["unread"]}
        if verb == "POST" and path == "/v1/location":
            lat, lon = float(body["latitude"]), float(body["longitude"])
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("location")
            loc = {"latitude": lat, "longitude": lon}
            if body.get("accuracy") is not None:
                loc["accuracy"] = float(body["accuracy"])
            return {"message": sf.receive(int(body.get("thread") or 0), "", location=loc)[0]}
        if verb == "GET" and path == "/v1/tools":
            return {"tools": sf.tools(int(q("thread", "0") or 0), q("turn", "") or "")}
        if verb == "GET" and path == "/v1/events":
            return {"events": s.turn_events(int(q("thread", "0") or 0), q("turn") or None,
                                            since=int(q("since", "0") or 0))}
        if verb == "GET" and path == "/v1/search":
            return {"messages": s.search(q("q", "") or "")}
        if path == "/v1/settings":
            if verb == "GET":
                return s.settings()
            if verb == "PATCH":
                return s.patch_settings(body)
        if verb == "POST" and path == "/v1/push-token":
            s.save_push_token(device, str(body.get("token") or ""))
            return {"ok": True}
        raise NotFound(path)

    def upload(self):
        s = self.surface.store
        length = int(self.headers.get("Content-Length") or 0)
        name = urllib.parse.unquote(self.headers.get("X-Filename") or "file")
        mime = (self.headers.get("Content-Type") or "application/octet-stream").split(";")[0].strip()
        thread = self.headers.get("X-Thread")
        private = None
        if thread not in (None, ""):
            thread = int(thread)
            if not s.topic(thread):
                raise NotFound(thread)
            private = s.is_private(thread)
        if length <= 0:
            raise ValueError("empty upload")
        if private is False and length > MEMORY_UPLOAD:
            if length > MAX_DISK_UPLOAD:
                self.close_connection = True
                return self.reply(413, {"error": "too large"})
            meta = s.save_stream(self.rfile, length, name, mime)
        else:
            if length > MEMORY_UPLOAD:
                self.close_connection = True
                return self.reply(413, {"error": "too large; send X-Thread for files over 100 MB"})
            data = self.rfile.read(length)
            if len(data) != length:
                raise ValueError("short upload")
            meta = s.save_file(data, name, mime, private=bool(private), pending=private is None)
        self.reply(200, {"file_id": meta["file_id"], "kind": meta["kind"], "name": meta["name"],
                         "size": meta["size"], "mime": meta["mime"]})

    def file(self, file_id):
        meta, data, path = self.surface.store.open_file(urllib.parse.unquote(file_id))
        if not meta or (data is None and not path):
            raise NotFound(file_id)
        stream_file(self, meta, data, path)

    def stream(self, since: int):
        s = self.surface.store
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.connection.settimeout(60)
        self.wfile.write(b"retry: 2000\n\n")
        self.wfile.flush()
        while not self.surface.stopping():
            items = s.events_since(since, timeout=15)
            if items is None:
                since = s.seq
                out = f"id: {since}\ndata: {json.dumps({'type': 'resync', 'seq': since})}\n\n"
            elif not items:
                out = ": keepalive\n\n"
            else:
                out = "".join(f"id: {seq}\ndata: {json.dumps(e, ensure_ascii=False, separators=(',', ':'))}\n\n"
                              for seq, e in items)
                since = items[-1][0]
            self.wfile.write(out.encode())
            self.wfile.flush()


class AppServer(ThreadingHTTPServer):
    """TLS on the tailnet. Connections from addresses not in the device list
    are dropped before TLS, so nothing else on the network gets a handshake."""
    daemon_threads = True
    context = None
    allowed = None          # callable -> {ip: device}

    def verify_request(self, request, address):
        return address[0] in (self.allowed() if self.allowed else {})

    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(15)
        if self.context is None:
            return sock, addr
        return self.context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), addr

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if not isinstance(exc, (ssl.SSLError, ConnectionError, TimeoutError)):
            log("connection failed", type(exc).__name__)


def handler_for(surface):
    return type("BoundAppHandler", (AppHandler,), {"surface": surface})


def api_bootstrap(surface, device: str) -> dict:
    s = surface.store
    with s.lock:
        return {"chat_id": api_chat(s.chat_id), "me": {"id": s.user_id or 0, "device": device},
                "bot": surface.bot_user(), "updates_thread": s.updates_thread or 0, "seq": s.seq,
                "topics": s.topics(), "commands": s.commands(), "settings": s.settings()}
