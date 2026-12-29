"""Alerts for the public app, sealed here and passed on by a push relay.

Apple accepts an app's alerts only from whoever holds that app's signing key,
and a published app's key cannot be handed to everyone who runs Herald. So the
app registers with a relay that holds the key (`relay/`), and gives this server
the relay's address, a handle, a send secret and a key the relay never sees.
What the relay carries is that key's ciphertext, padded to one of three sizes,
behind the fixed words "Herald: New message"; the app's notification extension
opens it on the phone.

The address comes from a device, so it is treated as untrusted: a public https
host name only, checked against what it resolves to at each send, connected to
at exactly the address that was checked, and never redirected.

Nothing here logs or raises a handle, secret, key or payload.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import struct
import threading
import time
import urllib.parse

SIZES = (512, 1024, 2048)           # Apple's limit is 4096 for the whole push
TIMEOUT = 8
LONGEST_WAIT = 86400                # the relay's own limits reset daily

_HOST = re.compile(r"(?=.{4,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")

_lock = threading.Lock()
_quiet_until: dict[str, float] = {}     # handle -> when the relay will listen again


class Gone(Exception):
    """The relay no longer has this device; its entry is useless."""


class Refused(Exception):
    """The relay's name does not lead to a public address."""


def _unbase64(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


def _base64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def validate(raw) -> dict:
    """The entry a device sent, cleaned, or ValueError naming the bad field."""
    if not isinstance(raw, dict) or not all(isinstance(raw.get(k), str) for k in ("url", "handle", "secret", "key")):
        raise ValueError("relay")
    try:
        url = urllib.parse.urlsplit(raw["url"])
        port = url.port
    except ValueError:
        raise ValueError("relay url") from None
    # A name, never an address: a public relay has a certificate for one.
    # urlsplit drops tabs and newlines, so what it read may not be what was sent.
    if (re.search(r"[^!-~]", raw["url"]) or url.scheme != "https" or port not in (None, 443) or url.path not in ("", "/") or url.query or url.fragment
            or "@" in url.netloc or not _HOST.fullmatch(url.hostname or "")):
        raise ValueError("relay url")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", raw["handle"]):
        raise ValueError("relay handle")
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", raw["secret"]):
        raise ValueError("relay secret")
    try:
        ok = len(_unbase64(raw["key"].rstrip("="))) == 32
    except (binascii.Error, ValueError):
        ok = False
    if not ok:
        raise ValueError("relay key")
    return {"url": "https://" + url.hostname, "handle": raw["handle"], "secret": raw["secret"],
            "key": raw["key"].rstrip("=")}


# ------------------------------------------------------------------- sealing
def _encode(payload: dict) -> bytes:
    # A lone surrogate in a message must not cost the alert.
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace")


def _fit(payload: dict) -> bytes:
    """The payload as JSON, cut down only if it is over the largest size. The
    text is cut first, then the lists that take older alerts down."""
    room = SIZES[-1] - 4
    data = _encode(payload)
    if len(data) <= room:
        return data
    payload = json.loads(json.dumps(payload))
    alert = payload["aps"].get("alert") or {}

    def text(field, n):
        if len(alert.get(field) or "") > n:
            alert[field] = alert[field][:n - 1].rstrip() + "…"

    def clear():
        if isinstance(payload.get("clear"), dict):
            payload["clear"]["resolved"] = (payload["clear"].get("resolved") or [])[-20:]

    for cut in (lambda: text("body", 100), clear, lambda: payload.pop("resolved", None),
                lambda: payload.pop("read", None), lambda: (text("body", 40), text("title", 40))):
        cut()
        data = _encode(payload)
        if len(data) <= room:
            return data
    raise ValueError("payload")


def seal(key: str, handle: str, payload: dict, *, nonce: bytes | None = None) -> str:
    """The box: nonce, AES-256-GCM ciphertext and tag, bound to the handle.
    `nonce` is given only to make the published test vector."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    data = _fit(payload)
    size = next(s for s in SIZES if s >= len(data) + 4)
    plain = (struct.pack(">I", len(data)) + data).ljust(size, b"\0")
    nonce = nonce or os.urandom(12)
    return _base64(nonce + AESGCM(_unbase64(key)).encrypt(nonce, plain, b"herald-push-v1|" + handle.encode()))


def collapse_id(key: str, name: str) -> str:
    """Apple's id for replacing an alert, without telling the relay which
    conversation or message it is."""
    return hmac.new(_unbase64(key), b"collapse|" + name.encode(), hashlib.sha256).hexdigest()[:32]


# ------------------------------------------------------------------- sending
def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:
        # Forms of IPv6 that carry an IPv4 address, which is what gets reached.
        inner = ip.ipv4_mapped or ip.sixtofour or (ipaddress.ip_address(int(ip) & 0xFFFFFFFF) if ip in _NAT64 else None)
        ip = inner or ip
    return ip.is_global and not ip.is_multicast


def _connect(host: str) -> http.client.HTTPConnection:
    """TLS to `host` at an address that was just checked. Resolving again on
    connecting would let a name change its answer in between."""
    found = [info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
    if not found or not all(_public(a) for a in found):
        raise Refused
    failed: OSError = OSError("no address")
    for address in found[:3]:
        try:
            plain = socket.create_connection((address, 443), timeout=TIMEOUT)
        except OSError as exc:
            failed = exc
            continue
        try:
            conn = http.client.HTTPSConnection(host, timeout=TIMEOUT)
            conn.sock = ssl.create_default_context().wrap_socket(plain, server_hostname=host)
            return conn
        except BaseException:
            plain.close()
            raise
    raise failed


def _hang_up(conn: http.client.HTTPConnection) -> None:
    try:
        if conn.sock:
            conn.sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _post(entry: dict, body: dict) -> tuple[int, str | None]:
    """(status, Retry-After). The answer's body is never read, and a redirect
    is just another status."""
    conn = _connect(entry["url"].removeprefix("https://"))
    # A timeout covers one read; this covers an answer that arrives a byte at
    # a time, which would hold up every other device's alerts.
    limit = threading.Timer(TIMEOUT + 2, _hang_up, [conn])
    limit.daemon = True
    limit.start()
    try:
        conn.request("POST", "/v1/send", body=json.dumps(body).encode(),
                     headers={"Authorization": "Bearer " + entry["secret"], "Content-Type": "application/json"})
        resp = conn.getresponse()
        return resp.status, resp.getheader("Retry-After")
    finally:
        limit.cancel()
        conn.close()


def send(entry: dict, payload: dict, collapse: str | None = None) -> bool:
    """Seal one APNs payload and hand it to the relay. False if it did not go;
    Gone if this entry never will. Other failures raise, for apns.deliver."""
    handle = entry["handle"]
    with _lock:
        if _quiet_until.get(handle, 0) > time.monotonic():
            return False
        _quiet_until.pop(handle, None)
    aps = payload["aps"]
    body = {"handle": handle, "kind": "alert" if "alert" in aps else "background",
            "quiet": aps.get("interruption-level") == "passive", "box": seal(entry["key"], handle, payload)}
    if collapse:
        body["collapse"] = collapse_id(entry["key"], collapse)
    status, wait = _post(entry, body)
    if status == 410:
        raise Gone
    if status in (429, 503):
        seconds = int(wait) if re.fullmatch(r"\d{1,9}", wait or "") else 60
        with _lock:
            _quiet_until[handle] = time.monotonic() + min(max(seconds, 1), LONGEST_WAIT)
    return status == 200
