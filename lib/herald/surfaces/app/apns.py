"""Alerts for the iPhone through Apple Push Notification service.

The signing key is the secret `apple.apns` ({"id": key id, "key": the .p8
PEM}); it is read at send time through config.secret and never logged. The
team id, app bundle id and APNs host are settings (`surfaces.app.apns`), so
nothing about one person's developer account is in the program.

A device running the public app has no key here to be alerted with: it comes
with a relay entry, and the same payload goes sealed through relay.py instead.

`deliver` is the only thing the surface calls, and tests replace it. A
failure is reported by type only and never retried: an alert is a courtesy,
the message itself is already in the app.
"""
from __future__ import annotations

import re
import sys
import threading
import time

from ... import config
from . import relay as relays

SANDBOX = "https://api.sandbox.push.apple.com"
PRODUCTION = "https://api.push.apple.com"

_lock = threading.Lock()
_auth: tuple | None = None


def settings() -> dict:
    raw = config.get("surfaces.app.apns") or {}
    host = raw.get("host") or "sandbox"
    return {"team": raw.get("team"), "bundle": raw.get("bundle"),
            "host": SANDBOX if host == "sandbox" else PRODUCTION if host == "production" else host}


def _bearer(team: str) -> str | None:
    """A provider token, renewed before Apple's one-hour limit."""
    global _auth
    with _lock:
        config.reload()
        cred = config.secret("apple.apns")
        if not cred or not team:
            return None
        if not _auth or time.time() - _auth[0] > 2500 or cred["id"] != _auth[1]:
            import jwt
            _auth = (time.time(), cred["id"], jwt.encode({"iss": team, "iat": int(time.time())},
                                                         cred["key"], algorithm="ES256",
                                                         headers={"kid": cred["id"]}))
        return _auth[2]


def post(device_token: str, payload: dict, collapse: str | None = None) -> bool:
    if not re.fullmatch("[0-9a-f]{32,512}", device_token or ""):
        return False
    s = settings()
    if not s["bundle"]:
        return False
    try:
        token = _bearer(s["team"])
        if not token:
            return False
        import httpx
        headers = {"authorization": "bearer " + token, "apns-push-type": "alert", "apns-topic": s["bundle"],
                   "apns-expiration": str(int(time.time()) + 3600)}
        if payload["aps"].get("content-available") and "alert" not in payload["aps"]:
            headers.update({"apns-push-type": "background", "apns-priority": "5"})
        if collapse:
            headers["apns-collapse-id"] = collapse[:64]
        with httpx.Client(http2=True, timeout=8, trust_env=False) as client:
            resp = client.post(s["host"] + "/3/device/" + device_token, headers=headers, json=payload)
            return resp.status_code == 200
    except Exception as exc:  # noqa: BLE001 -- an alert is a courtesy
        print("app: notification unavailable", type(exc).__name__, file=sys.stderr, flush=True)
        return False


def _relayed(entry: dict, payload: dict, collapse: str | None) -> bool:
    try:
        return relays.send(entry, payload, collapse)
    except relays.Gone:
        raise
    except Exception as exc:  # noqa: BLE001 -- an alert is a courtesy
        print("app: relayed notification unavailable", type(exc).__name__, file=sys.stderr, flush=True)
        return False


def deliver(token: str | None, alert: dict, relay: dict | None = None) -> bool:
    """One message alert: the conversation as title, the text as body, grouped
    by conversation, with the ids the app needs to open it.

    With `relay` (the device's entry) it goes sealed through that relay, and
    relay.Gone means the caller should forget the entry."""
    if not token:
        return False

    def out(payload, collapse):
        return _relayed(relay, payload, collapse) if relay else post(token, payload, collapse=collapse)
    thread = alert.get("thread", 0)
    if "clear" in alert:
        return out({"aps": {"content-available": 1}, "clear": alert["clear"]}, f"read-{thread}")
    aps = {"alert": {"title": (alert.get("title") or "Herald")[:120], "body": (alert.get("body") or "")[:180]},
           "thread-id": str(thread), "mutable-content": 1,
           # Wakes the app to sync the conversation in the background, so it is
           # current by the time the alert is opened.
           "content-available": 1}
    if alert.get("quiet"):
        aps["interruption-level"] = "passive"
    else:
        aps["sound"] = "default"
    if alert.get("badge") is not None:
        aps["badge"] = int(alert["badge"])
    info = alert.get("info") or {}
    kind = alert.get("kind")
    collapse = f"topic-{thread}" if kind in ("interim", "progress", "reply") else f"m{info['message_id']}"
    body = dict(info, kind=kind, aps=aps)
    for field in ("read", "resolved"):
        if alert.get(field):
            body[field] = alert[field]
    return out(body, collapse)
