"""A way back to Telegram while Herald runs on another surface.

When Telegram is not an enabled surface, nothing polls its bot, so a message
sent there would vanish. If Telegram was set up (its token exists) and
`surfaces.telegram.lifeline` is on (by default it is, once Telegram has been
used), the daemon polls the bot itself: `/telegram` from the owner puts
Telegram back (enabled and primary) and restarts the daemon once no turn is
running; anything else gets a one-line pointer to where Herald is now.

Root approvals are not this bot's business: herald-rootd keeps its own.
"""
from __future__ import annotations

import sys
import threading
import time

from .. import activity, config, tgapi

POINTER = ("Herald runs in {where} now. If that isn't working, send /telegram "
           "here to switch back to Telegram.")
LABELS = {"app": "the Herald app"}
QUIET = 600   # at most one pointer per chat this often


def wanted(enabled: list[str]) -> bool:
    if "telegram" in enabled or not config.secret("telegram.bot_token"):
        return False
    setting = config.get("surfaces.telegram.lifeline")
    if setting is None:
        # On by default only where Telegram was actually used.
        return bool(config.secret("telegram.chat_id") or config.secret("telegram.user_id"))
    return bool(setting)


def switch_back() -> None:
    """Make Telegram an enabled surface again, and the primary one."""
    config.reload()
    enabled = [n for n in (config.get("surfaces.enabled") or []) if n != "telegram"]
    config.set_users({"surfaces.enabled": ["telegram", *enabled], "surfaces.primary": "telegram"})
    activity.request_restart(["herald-telegram.service"], "switched back to Telegram from its lifeline", soon=True)


def handle(update: dict, where: str, told: dict) -> bool:
    """Answer one update. True when it switched Herald back."""
    msg = update.get("message") or {}
    owner = config.secret("telegram.user_id")
    if not owner or (msg.get("from") or {}).get("id") != owner:
        return False
    chat = (msg.get("chat") or {}).get("id")
    thread = msg.get("message_thread_id")
    extra = {"message_thread_id": thread} if thread else {}
    if (msg.get("text") or "").strip().split("@")[0].lower() == "/telegram":
        tgapi.call("sendMessage", chat_id=chat, text="Switching Herald back to Telegram. "
                   "Send your message again in a few seconds.", **extra)
        print("lifeline: switching back to Telegram", flush=True)
        switch_back()
        return True
    if time.monotonic() - told.get(chat, -QUIET) >= QUIET:
        told[chat] = time.monotonic()
        tgapi.call("sendMessage", chat_id=chat, text=POINTER.format(where=where), **extra)
    return False


def run(running=()) -> None:
    names = [s.name for s in running]
    where = LABELS.get(names[0], names[0]) if names else "another surface"
    offset, told = None, {}
    while True:
        try:
            params = {"timeout": 50, "allowed_updates": ["message"]}
            if offset is not None:
                params["offset"] = offset
            resp = tgapi.call("getUpdates", http_timeout=70, **params)
            if not resp or not resp.get("ok"):
                time.sleep(15)
                continue
            for update in resp.get("result") or []:
                offset = update["update_id"] + 1
                if handle(update, where, told):
                    # Acknowledge it so the restarted Telegram surface does not see it again.
                    tgapi.call("getUpdates", offset=offset, timeout=0)
                    return
        except Exception as exc:  # noqa: BLE001 -- keep the way back alive
            print(f"lifeline: {type(exc).__name__}", file=sys.stderr, flush=True)
            time.sleep(15)


def start(running=()) -> None:
    threading.Thread(target=run, args=(running,), name="telegram-lifeline", daemon=True).start()
