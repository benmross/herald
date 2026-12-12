"""The surfaces daemon: one process, the conversation core, every enabled surface.

Run by bin/herald-telegram (the unit keeps its name, so restart, watchdog,
worker-parent and activity logic keep working). Each surface runs its inbound
loop on its own thread and hands events to the core; the core's background
loops (limit continuations, outbox retries, topic names, approval answers,
turn recovery) run once for all of them.

When Telegram is not enabled but has been set up, an optional lifeline polls
the bot so a message sent there is answered with where Herald is now, and
`/telegram` switches back (lib/herald/surfaces/lifeline.py).
"""
from __future__ import annotations

import fcntl
import sys
import threading
import time

from .. import config, surfaces, tgcommands
from .. import private as private_mod
from . import core, limits
from .commands import COMMANDS, ENGINE_COMMANDS_PASSED, command_menu

QUIET_SECONDS = 30   # save state and look for a deferred restart this often


def _start(surface, state) -> None:
    def loop():
        while True:
            try:
                surface.start(core.ingest, core.Core(state))
                return
            except Exception as exc:  # noqa: BLE001 -- one surface must not take the others down
                print(f"{surface.name}: inbound loop failed ({type(exc).__name__}: {exc}); restarting it",
                      file=sys.stderr, flush=True)
                time.sleep(10)
    threading.Thread(target=loop, name=f"surface-{surface.name}", daemon=True).start()


def run() -> int:
    # Prevent a second poller or recovery owner from racing the live daemon.
    config.LOGS.mkdir(parents=True, exist_ok=True)
    singleton = (config.LOGS / 'telegram.lock').open('a')
    try:
        fcntl.flock(singleton, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('Herald surfaces daemon already running', file=sys.stderr)
        return 1

    names = surfaces.enabled()
    running = []
    for name in names:
        try:
            surface = surfaces.get(name)
        except Exception as exc:  # noqa: BLE001
            print(f"{name}: not available ({type(exc).__name__}: {exc})", file=sys.stderr)
            continue
        reason = surface.ready()
        if reason:
            print(f"{name}: not started ({reason})", file=sys.stderr)
            continue
        surface.private = core.is_private
        running.append(surface)

    from ..surfaces import lifeline as lifeline_hook
    lifeline = lifeline_hook.wanted(names)
    if not running and not lifeline:
        print("no surface can start; see surfaces.enabled", file=sys.stderr)
        return 1

    # Load trusted extension code before handling any private conversation.
    extension_commands = tgcommands.commands((*COMMANDS, *ENGINE_COMMANDS_PASSED))

    # A private session's pointer was in the memory of the process this one
    # replaces, so whatever it left behind can no longer be reached.
    swept = private_mod.sweep(core.NAME)
    if swept:
        print(f"deleted {swept} private session(s) left by the last run")

    menu = command_menu(config.get("telegram.command_menu", "short"), extension_commands)
    for surface in running:
        try:
            surface.set_commands(menu)
        except Exception as exc:  # noqa: BLE001 -- the menu is a convenience
            print(f"{surface.name}: command menu not set ({type(exc).__name__}: {exc})")

    state = core.load_state()
    core.state = state
    core._running[:] = running
    threads = state.get("threads", {})
    print(f"herald surfaces up: {', '.join(s.name for s in running) or 'none'}"
          f"{' (+ Telegram lifeline)' if lifeline else ''}; offset {state.get('offset', 0)}, "
          f"{len(threads)} conversation(s)")

    threading.Thread(target=limits._resume_after_limits, args=(state,), daemon=True).start()
    threading.Thread(target=core._retry_deliveries, args=([s.name for s in running],), daemon=True).start()
    threading.Thread(target=core._refresh_topic_names, args=(state,), daemon=True).start()
    core._recover_turns(state)
    threading.Thread(target=core._approval_answers, args=(state,), daemon=True).start()
    for surface in running:
        _start(surface, state)
    if lifeline:
        lifeline_hook.start(running)
    core._notify_service('READY=1\nWATCHDOG=1')

    while True:
        # The watchdog is fed only while every surface's loop is alive, so a
        # wedged poller still gets the process restarted.
        if all(getattr(s, "alive", lambda: True)() for s in running):
            core._notify_service('WATCHDOG=1')
        core._checkpoint(state)
        core._maybe_restart()
        time.sleep(QUIET_SECONDS)
