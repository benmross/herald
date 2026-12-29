"""Whether the person is using Herald on a computer, and the phone alerts held
back meanwhile.

The Mac app reports `POST /v1/active` while someone is at it: `front` when
Herald is the app in use, which holds every alert, and `thread` for the
conversation its window shows, which holds that one even with another app in
front. A held alert is dropped once its message is read anywhere, and goes to
the phone if the computer is left with it unread. Nothing is lost by holding.

Kept in memory only: a report outlives its last renewal by a minute or so, and
a daemon that restarts simply alerts as usual until the next one.
"""
from __future__ import annotations

import collections
import threading
import time

LEASE = 75.0    # the app renews every 25 s; a closed lid just stops renewing
GRACE = 60.0    # after leaving, so a glance at another app sends nothing
EVERYTHING = "*"


class Attention:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._leases: dict = {}         # (device, scope) -> until
        self._held: dict = {}           # key -> alert, oldest first
        self._cleared: set = set()      # threads with nothing left on the phone
        self.resolved = collections.deque(maxlen=20)    # requests answered lately

    def report(self, device: str, *, front: bool, thread: int | None) -> None:
        now = self._clock()
        scopes = ({EVERYTHING} if front else set()) | ({thread} if thread is not None else set())
        with self._lock:
            for key, until in list(self._leases.items()):
                if until <= now:
                    del self._leases[key]
                elif key[0] == device and key[1] not in scopes:
                    self._leases[key] = min(until, now + GRACE)
            for scope in scopes:
                self._leases[(device, scope)] = now + LEASE

    def _covers(self, thread) -> bool:
        now = self._clock()
        return any(until > now and scope in (EVERYTHING, thread) for (_, scope), until in self._leases.items())

    def hold(self, alert: dict) -> bool:
        """Keep this alert back if its conversation has the person's attention."""
        thread = alert.get("thread", 0)
        with self._lock:
            if not self._covers(thread):
                return False
            # One per conversation, as on the lock screen, except those that
            # stand for a message of their own.
            running = alert.get("kind") in ("interim", "progress", "reply")
            key = (thread, None if running else (alert.get("info") or {}).get("message_id"))
            earlier = self._held.pop(key, None)
            if earlier and not earlier.get("quiet"):
                alert = dict(alert, quiet=False)
            self._held[key] = alert
            return True

    def release(self) -> list[dict]:
        """Held alerts whose conversation is no longer being watched."""
        with self._lock:
            due = [k for k, a in self._held.items() if not self._covers(a.get("thread", 0))]
            return [self._held.pop(k) for k in due]

    def sent(self, thread) -> None:
        with self._lock:
            self._cleared.discard(thread)

    def clearing(self, clear: dict) -> bool:
        """Whether this clear is worth a push. iOS allows an app only a few
        silent pushes an hour, so one that has nothing to remove costs one
        that does."""
        with self._lock:
            self.resolved.extend(clear.get("resolved") or [])
            if clear["thread"] in self._cleared:
                return False
            self._cleared.add(clear["thread"])
            return True
