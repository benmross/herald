"""Compatibility: the Telegram-only outbox of v0.6.0 and earlier.

Durable delivery is one outbox for every surface now (lib/herald/outbox.py,
table `outbox`), and migration 0015 moved anything left in `telegram_outbox`
into it. This module keeps the old names working for code outside the
program that imported them (an extension or a local script): a raw Bot API
call queued here becomes a `bot` job for the Telegram surface, which carries
it out exactly as before (same method, parameters and plain-text fallback).
New code should use `outbox` and the surfaces instead.
"""
from __future__ import annotations

from . import outbox

_METHODS = ("sendMessage", "editMessageText")


def _job(method: str, params: dict, fallback: str | None) -> tuple[dict, str | None]:
    if method not in _METHODS:
        raise ValueError("Only text messages and progress edits may be queued")
    chat, thread = params.get("chat_id"), params.get("message_thread_id")
    topic = f"{chat}:{thread or 'main'}" if method == "sendMessage" and chat is not None else None
    return {"method": method, "params": dict(params), "fallback": fallback}, topic


def enqueue(method: str, params: dict, *, fallback: str | None = None,
            session_id: str | None = None, key: str | None = None) -> int:
    payload, topic = _job(method, params, fallback)
    return outbox.enqueue("telegram", "bot", payload, topic=topic, session_id=session_id, key=key)


def enqueue_in(con, method: str, params: dict, *, fallback: str | None = None,
               session_id: str | None = None, key: str | None = None) -> int:
    payload, topic = _job(method, params, fallback)
    return outbox.enqueue_in(con, "telegram", "bot", payload, topic=topic, session_id=session_id, key=key)


def deliver(identifier: int, api=None) -> dict | None:
    """Carry out one queued job now. `api` is accepted and ignored: the
    Telegram surface owns the transport. Returns {"ok": True} when it landed."""
    refs = outbox.deliver(identifier)
    return None if refs is None else {"ok": True, "result": True}


def retry(api=None) -> None:
    outbox.retry(names=["telegram"])
