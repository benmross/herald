"""What the surfaces daemon watches so that no model has to: machine jobs.

One thread looks at what is due; each machine is looked at on a thread of its
own, so one that does not answer holds up nothing else.
"""
from __future__ import annotations

import logging
import threading
import time

from .. import jobs

log = logging.getLogger(__name__)


class Watcher:
    def __init__(self, state):
        self.state = state
        self.looking: dict[str, threading.Thread] = {}

    def _look(self, key: str, target, *args) -> None:
        """Run one check on its own thread, unless the last one is still out."""
        if key in self.looking and self.looking[key].is_alive():
            return

        def run():
            try:
                target(*args)
            except Exception:  # noqa: BLE001 -- one broken row must not end the watching
                log.exception("check of %s failed", key)

        self.looking[key] = threading.Thread(target=run, name="look-" + key, daemon=True)
        self.looking[key].start()

    def tick(self) -> None:
        for machine in jobs.waiting_machines():
            self._look("machine:" + machine, jobs.step, machine)

    def serve(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("watcher tick failed")
            time.sleep(1)
