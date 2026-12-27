"""What the surfaces daemon watches so that no model has to: machine jobs and
what conversations and workers wait for, and unattended runs that stand idle.

One thread looks at what is due; each machine is looked at on a thread of its
own, so one that does not answer holds up nothing else.
"""
from __future__ import annotations

from functools import partial
import json
import logging
import threading
import time
import uuid

from .. import activity, agents, db, jobs, longrun, tgturns, think, waiting
from ..surfaces import Address
from . import core, wakes

log = logging.getLogger(__name__)


def record(address, rows, generation):
    """Hand waits over to the turn journal in one commit: from here on the wake
    is an unfinished turn like any other, which a restart resumes and /stop ends.
    None if they are not to be told any more."""
    inbound = core.local_inbound(address, waiting.message(rows), agent_generation=generation,
                                 wake=[r["id"] for r in rows], herald_input=True)
    inbound.uid = "wake:" + rows[0]["id"]
    with db.session() as con:
        con.execute("BEGIN IMMEDIATE")
        for r in rows:
            if not con.execute("UPDATE waits SET state='delivered',turn=? WHERE id=? AND state='fired'",
                               (inbound.uid, r["id"])).rowcount:
                con.rollback()
                return None
        inbound.meta["causes"] = list(wakes.waits(con, rows))
        inbound.meta["turn_ids"] = [tgturns.receive_in(con, inbound, address.key)]
    return inbound


def deliver(state, rows) -> None:
    """Continue the conversation: into the turn that is running, or as the next one."""
    address = Address.from_dict(json.loads(rows[0]["address"]))
    key, generation = address.key, rows[0]["generation"]
    lock = core._lock_for(key)
    acquired = lock.acquire(blocking=False)
    try:
        ts = core.thread_state(state, key)
        if (key != rows[0]["topic"] or ts.get("agent_generation") != generation or core.is_private(key)
                or ts.get("limit_choice") or ts.get("limit_resume")):
            return
        if acquired:
            inbound = record(address, rows, generation)
            if inbound:
                try:
                    core.handle(inbound, state)
                finally:
                    tgturns.acknowledge(inbound)
                    core._checkpoint(state)
            return
        with core._journal_lock:
            root, target = core._running_turns.get(key), think.steering_target(key)
            inbound = record(address, rows, generation) if root and target else None
            if inbound is None:
                return
            slept = think.asleep(key)
            if tgturns.attach(root, inbound.meta["turn_ids"]) and think.steer(key, inbound.text, target=target):
                if slept:
                    wakes.emit(core._live_turns.get(key), inbound.meta)
                return
            # That turn was just closing. Nothing was told, so it is still to tell.
            with db.session() as con:
                con.execute("DELETE FROM telegram_turns WHERE id=?", (inbound.uid,))
                con.execute("UPDATE waits SET state='fired',turn=NULL WHERE turn=?", (inbound.uid,))
    finally:
        if acquired:
            lock.release()


def resume_worker(con, rows) -> bool:
    """A parked worker goes back into the queue with what it waited for."""
    if con.execute("UPDATE agent_jobs SET state='queued',steering=coalesce(steering,'')||? WHERE id=? AND state='waiting' AND retry_at IS NULL",
                   ("\n" + waiting.message(rows), rows[0]["worker"])).rowcount:
        con.executemany("""UPDATE waits SET state='delivered',
            turn=(SELECT 'worker:' || attempt FROM agent_jobs WHERE id=waits.worker)
            WHERE id=?""", [(r["id"],) for r in rows])
        return True
    return False


def look_after(state, topic: str) -> None:
    """One look at an unattended run: end its watch, leave it alone, or wake it."""
    now = time.time()
    lock = core._lock_for(topic)
    if not lock.acquire(blocking=False):
        return  # a turn is running, and what it leaves behind is looked at after it
    try:
        ts = core.thread_state(state, topic)
        with db.session() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM topic_runs WHERE topic=? AND state='watching'", (topic,)).fetchone()
            if row is None:
                return
            if row["ends_at"] <= now or core.is_private(topic):
                longrun.pause_in(con, topic, "its time is over" if row["ends_at"] <= now else "the topic went private")
                return
            if (ts.get("limit_choice") or ts.get("limit_resume") or now - ts.get("last_ts", 0) < longrun.IDLE_SECONDS
                    or not longrun.idle(con, row, now)):
                return
            row = longrun._plain(con.execute("SELECT * FROM topic_runs WHERE topic=?", (topic,)).fetchone())
        text = longrun.message(row)
        inbound = core.local_inbound(Address.from_dict(json.loads(row["address"])), text, wake=[], run=True, herald_input=True,
                                     agent_generation=ts.setdefault("agent_generation", uuid.uuid4().hex))
        inbound.uid = f"run:{topic}:{int(now * 1000)}"
        with db.session() as con:
            # The same commit asks again, for the user may have written just now.
            if not con.execute("UPDATE topic_runs SET woken=?,wakes=wakes+1 WHERE topic=? AND state='watching'", (now, topic)).rowcount:
                return
            inbound.meta["turn_ids"] = [tgturns.receive_in(con, inbound, topic)]
        try:
            core.handle(inbound, state)
        finally:
            tgturns.acknowledge(inbound)
            core._checkpoint(state)
    finally:
        lock.release()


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
        jobs.tidy()
        stopping = jobs.stopping()
        for ident in jobs.due():
            if ident in stopping:
                self._look("stop:" + ident, jobs.follow, ident)
            else:
                self._look("job:" + ident, partial(jobs.follow, hold=True), ident)
        for machine in jobs.waiting_machines():
            self._look("machine:" + machine, jobs.admit, machine)
        with db.session() as con:
            waiting.settle(con)
            due = waiting.due(con)
            told: dict[tuple, list] = {}
            for r in con.execute("SELECT * FROM waits WHERE state='fired' ORDER BY fired").fetchall():
                told.setdefault((r["topic"], r["generation"], r["worker"]), []).append(dict(r))
            resumed = [resume_worker(con, rows) for (_, _, worker), rows in told.items() if worker]
            runs = [r[0] for r in con.execute("SELECT topic FROM topic_runs WHERE state='watching'")]
        if any(resumed):
            agents.changed.set()
        for ident in due:
            self._look("wait:" + ident, waiting.check, ident)
        if activity.restarting:
            return
        for (_, _, worker), rows in told.items():
            if not worker:
                self._look("wake:" + rows[0]["id"], deliver, self.state, rows)
        for topic in runs:
            self._look("run:" + topic, look_after, self.state, topic)
        for key in [k for k, t in self.looking.items() if not t.is_alive()]:
            del self.looking[key]

    def serve(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("watcher tick failed")
            jobs.ended.wait(1)
            jobs.ended.clear()
