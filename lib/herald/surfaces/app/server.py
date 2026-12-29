"""The App API: HTTPS on the tailnet for the iPhone and Mac apps.

Every request carries a device token (`Authorization: Bearer`) whose SHA-256
is pinned in chat.db (pairing.py). With `surfaces.app.devices` set (address ->
device name), only those addresses are served at all and each pins the first
token it presents; without it, any tailnet address may connect and a device
pairs with a one-time code (`herald app pair`, `POST /v1/pair`). A browser
request (any `Origin` header) is refused, so a page on the tailnet cannot ride
a cookie or a cached token.

The endpoints and JSON shapes of app 3.0 are unchanged. Added for the timeline
client (docs/app.md): turn events (`GET /v1/events`, stream `turn_event`),
pairing, `GET /v1/context`, `/v1/usage`, `/v1/models`, `POST /v1/session`,
the inbox (`GET /v1/inbox`, `PATCH /v1/inbox/<id>`, stream `inbox`), and
queued sends (`queue: true`, `DELETE /v1/queue/<id>`, stream `queue`).
Clients ignore stream types they do not know.

Never log message text, tokens or secrets; failures are logged by type only.
"""
from __future__ import annotations

import json
import os
import re
import ssl
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import pairing, relay, viewed
from .store import MEMORY_UPLOAD, NotFound, api_chat

MAX_DISK_UPLOAD = 1024 ** 3
MAX_JSON = 1024 ** 2


def log(*parts):
    print("app:", *parts, file=sys.stderr, flush=True)


# ------------------------------------------------------------- device access
def chat_db(root: Path):
    return pairing.connect(root)


def dev_builds() -> list[dict]:
    """Development builds on the over-the-air install page (`ios.ota_dir`,
    served at `ios.ota_url`), newest first, each with the itms-services link
    that installs it. The app opens that link itself, so installing needs no
    Safari page, and iOS installs straight from the server without keeping a
    copy of the package on the phone."""
    from ... import config
    import plistlib
    base = str(config.get("ios.ota_url") or "").rstrip("/")
    folder = Path(os.path.expanduser(str(config.get("ios.ota_dir") or "~/ota")))
    if not base or not folder.is_dir():
        return []
    out = []
    for manifest in folder.glob("*.plist"):
        package = manifest.with_suffix(".ipa")
        if not package.exists():
            continue
        try:
            meta = plistlib.loads(manifest.read_bytes())["items"][0]["metadata"]
        except (OSError, ValueError, KeyError, IndexError, plistlib.InvalidFileException):
            continue
        out.append({"name": meta.get("title") or manifest.stem, "bundle": meta.get("bundle-identifier"),
                    "version": meta.get("bundle-version"), "built": package.stat().st_mtime,
                    "size": package.stat().st_size,
                    "install": "itms-services://?action=download-manifest&url="
                               + urllib.parse.quote(f"{base}/{urllib.parse.quote(manifest.name)}", safe=":/")})
    return sorted(out, key=lambda b: -b["built"])


def authorize(root: Path, ip: str, token: str, devices: dict):
    """The device name for this source address and token, or None."""
    return pairing.authorize(root, ip, token, devices)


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


BRIEF = 1500


def brief(event: dict) -> dict:
    """A turn event with long tool text cut short and marked `more`, for a
    client that fetches the rest when a call is opened (GET /v1/tool). Tool
    text is most of what a conversation sends and little of it is ever read."""
    if event.get("event") not in ("tool.started", "tool.finished"):
        return event
    data, cut = dict(event.get("data") or {}), False

    def short(value):
        nonlocal cut
        if isinstance(value, str) and len(value) > BRIEF:
            cut = True
            return value[:BRIEF]
        if isinstance(value, dict):
            return {k: short(v) for k, v in value.items()}
        if isinstance(value, list):
            return [short(v) for v in value]
        return value

    for key in ("input", "output"):
        if key in data:
            data[key] = short(data[key])
    return dict(event, data=dict(data, more=True)) if cut else event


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

    def do_DELETE(self):
        self.dispatch("DELETE")

    def pair(self):
        """POST /v1/pair {code, name, token}: no Authorization header."""
        if "Origin" in self.headers:
            self.close_connection = True
            return self.reply(403, {"error": "forbidden"})
        body = self.body()
        sf = self.surface
        try:
            device = pairing.redeem(sf.root, str(body.get("code") or ""), str(body.get("token") or ""),
                                    body.get("name") or None)
        except pairing.PairError as exc:
            log("pairing refused", exc.status)
            return self.reply(exc.status, {"error": str(exc),
                                           **({"retry_after": exc.retry_after} if exc.retry_after else {})})
        log("paired a device")
        return self.reply(200, {"device": device, "bootstrap": sf.bootstrap(device)})

    def dispatch(self, verb: str):
        drained = False
        try:
            self.connection.settimeout(120)
            url = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(url.query)
            if verb == "POST" and url.path.rstrip("/") == "/v1/pair":
                drained = True
                return self.pair()
            device = self.device(query)
            if not device:
                self.close_connection = True
                return self.reply(403, {"error": "forbidden"})
            path = url.path.rstrip("/")
            if verb == "POST" and path == "/v1/upload":
                drained = True
                return self.upload()
            if verb == "GET" and path == "/v1/stream":
                return self.stream(int((query.get("since") or ["0"])[-1] or 0), short=query.get("brief") == ["1"])
            if verb == "GET" and path.startswith("/v1/file/"):
                return self.file(path[len("/v1/file/"):])
            body = self.body() if verb in ("POST", "PATCH", "DELETE") else {}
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
            if body.get("queue"):
                return sf.send_or_queue(int(body.get("thread") or 0), str(body.get("text") or ""),
                                        reply_to=body.get("reply_to"), files=files)
            sent = sf.receive(int(body.get("thread") or 0), str(body.get("text") or ""),
                              reply_to=body.get("reply_to"), files=files)
            return {"message": sent[0], "messages": sent}
        if verb == "DELETE" and path.startswith("/v1/queue/"):
            return {"ok": True, "removed": sf.unqueue(int(path.rsplit("/", 1)[1]))}
        if verb == "GET" and path == "/v1/agent-messages":
            return sf.agent_messages(int(q("thread", "0") or 0), q("agent", ""))
        if verb == "GET" and path == "/v1/agent-prompt":
            return sf.agent_prompt(int(q("thread", "0") or 0), q("turn", ""), q("agent", ""))
        if verb == "GET" and path == "/v1/context":
            return sf.context(int(q("thread", "0") or 0))
        if verb == "GET" and path == "/v1/topic-files":
            from ... import topicfiles
            return {"available": topicfiles.available()}
        if verb == "POST" and path == "/v1/topic-files":
            return sf.topic_files(int(body.get("thread") or 0), body)
        if verb == "GET" and path == "/v1/usage":
            return sf.usage(cached=q("cached", "") in ("1", "true", "yes"))
        if verb == "GET" and path == "/v1/models":
            return sf.models()
        if verb == "POST" and path == "/v1/background":
            thread, turn, tool = body.get("thread"), body.get("turn"), body.get("tool")
            if type(thread) is not int or not all(isinstance(v, str) and v for v in (turn, tool)):
                raise ValueError("A topic, turn and command are required.")
            if not s.topic(thread):
                raise NotFound(thread)
            return {"backgrounded": sf._need_core().background_command(sf._address(thread), turn, tool)}
        if verb == "POST" and path == "/v1/session":
            return sf.session_control(int(body.get("thread") or 0), body)
        if verb == "GET" and path == "/v1/inbox":
            before = q("before")
            return {"items": s.inbox(int(before) if before not in (None, "") else None,
                                     int(q("limit", "50") or 50)),
                    "needs_you": s.needs_you()}
        if verb == "PATCH" and path.startswith("/v1/inbox/"):
            return {"item": s.patch_inbox(int(path.rsplit("/", 1)[1]), str(body.get("state") or ""),
                                          device=device)}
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
            topic = s.mark_read(int(body.get("thread") or 0), int(body["message_id"]), device=device)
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
        if verb == "GET" and path == "/v1/events" and (q("page") or q("before")):
            before = q("before")
            page = s.turn_events_page(int(q("thread", "0") or 0), int(before) if before else None,
                                      turns=int(q("turns", "8") or 8))
            return dict(page, events=[brief(e) for e in page["events"]]) if q("brief") == "1" else page
        if verb == "GET" and path == "/v1/events":
            events = s.turn_events(int(q("thread", "0") or 0), q("turn") or None, since=int(q("since", "0") or 0))
            return {"events": [brief(e) for e in events] if q("brief") == "1" else events}
        if verb == "GET" and path == "/v1/viewed":
            return {"files": viewed.files(sf.root, int(q("thread", "0") or 0), q("turn", "") or "", q("tool", "") or "")}
        if verb == "GET" and path == "/v1/tool":
            return s.tool_detail(int(q("thread", "0") or 0), q("turn", "") or "", q("tool", "") or "")
        if verb == "GET" and path == "/v1/builds":
            return {"builds": dev_builds()}
        if verb == "GET" and path == "/v1/search":
            return {"messages": s.search(q("q", "") or "")}
        if path == "/v1/settings":
            if verb == "GET":
                return s.settings()
            if verb == "PATCH":
                return s.patch_settings(body)
        if verb == "POST" and path == "/v1/active":
            thread = body.get("thread")
            # A device that gets pushes is the one being spared, never the reason.
            if not s.push_token(device):
                sf.attention.report(device, front=body.get("front") is True,
                                    thread=int(thread) if thread is not None else None)
            return {"ok": True}
        if verb == "POST" and path == "/v1/push-token":
            entry = relay.validate(body["relay"]) if body.get("relay") is not None else None
            s.save_push_token(device, str(body.get("token") or ""))
            pairing.save_relay(sf.root, device, entry)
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
        if file_id.startswith(viewed.PREFIX):
            got = viewed.open_file(self.surface.root, urllib.parse.unquote(file_id))
            if not got:
                raise NotFound(file_id)
            return stream_file(self, got[0], got[1], None)
        meta, data, path = self.surface.store.open_file(urllib.parse.unquote(file_id))
        if not meta or (data is None and not path):
            raise NotFound(file_id)
        stream_file(self, meta, data, path)

    def stream(self, since: int, short: bool = False):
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
                if short:
                    items = [(seq, brief(e)) for seq, e in items]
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

    admits = None           # callable ip -> bool (the surface's rule)

    def verify_request(self, request, address):
        if self.admits is not None:
            return bool(self.admits(address[0]))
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
        out = {"chat_id": api_chat(s.chat_id), "me": {"id": s.user_id or 0, "device": device},
               "bot": surface.bot_user(), "updates_thread": s.updates_thread or None, "seq": s.seq,
               "topics": s.topics(), "commands": s.commands(), "settings": s.settings()}
    surface.add_runtimes(out["topics"])
    return out
