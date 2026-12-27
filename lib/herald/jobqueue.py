"""Which waiting job may start on a machine, and why another may not.

One job at a time per machine was simple and wasteful: on 24 and 25 December
2026 jobs waited 67 hours for 21 hours of running, and builds of half a minute
stood 17 minutes behind work that needed something else. Jobs now run side by
side as far as memory, cores and the graphics card allow.

Everything here is a pure reading of rows, claims and what a machine has, so the
daemon that starts jobs and the command that explains them cannot disagree.

- **Needs.** A job that names none counts as `devices.job_mem_gb` and
  `devices.job_cores`. On a machine with a graphics card it also counts as using
  the whole card: a wrong guess then costs time and not a crashed render.
- **Order.** Jobs of one session keep their order and do not overlap, because
  sessions submit a build and then its test. `--any-order` lifts that.
- **Priority.** `--priority high` is for work that others wait for: it goes
  before everything else and holds the door at once. What the same session
  submitted before it ranks as high, since it has to run first. Low goes last,
  until it has waited an hour.
- **Short first**, until a job is overdue: it has waited for its own length, and
  at least `devices.job_patience_minutes`. Overdue jobs come before the others,
  oldest first.
- **No starving.** An overdue job that waits for running work holds the door:
  another starts only if it should end before the work that job is waiting for.
- **Alone.** `--exclusive` jobs, exclusive claims and a person at the machine.
"""
from __future__ import annotations

import json
import math
import statistics
import time
from dataclasses import dataclass

from . import config

ACTIVE = ("starting", "running", "cancelling")
UNKNOWN_LENGTH = 600
WHOLE = math.inf


@dataclass
class Wait:
    kind: str              # person, claim, busy, order, turn or own
    reason: str
    until: float | None = None


def setting(name, default):
    return float(config.get("devices." + name, default))


def candidates(job) -> list[str]:
    """The machines a job may run on. Once started it belongs to one."""
    if job["state"] == "queued" and job.get("machines"):
        return json.loads(job["machines"])
    return [job["machine"]]


def lane(job) -> str:
    return job["task_id"] or job["topic"] or job["holder"] or job["id"]


def length(job) -> float:
    """How long it should take: said, learnt from earlier runs, or a guess."""
    return max(1, job.get("about_s") or min(UNKNOWN_LENGTH, job["limit_s"]))


def learnt(con, name: str) -> int | None:
    took = [r[0] for r in con.execute("""SELECT finished-started FROM device_jobs WHERE name=? AND state='done'
                                         AND started IS NOT NULL ORDER BY finished DESC LIMIT 5""", (name,))]
    return max(1, round(statistics.median(took))) if took else None


def card(job, cap: dict) -> float:
    """GB of card memory it needs; WHOLE if it shares the card with nobody."""
    said = job.get("gpu_gb")
    if said is None:
        return WHOLE if cap.get("gpu_gb") else 0
    return WHOLE if said < 0 else said


def cores(job, cap: dict) -> float:
    return min(job.get("cores") or setting("job_cores", 2), cap.get("cpus") or WHOLE)


def memory(job) -> float:
    return job["mem_gb"] if job["mem_gb"] is not None else setting("job_mem_gb", 2)


def ends(job, now: float) -> float:
    return max(now, (job["started"] or job["launched"] or now) + length(job))


def promised(running: list[dict]) -> float:
    """GB that stay free once every running job has taken what it asked for. A
    job that has just started has not taken it yet, so free memory alone lies."""
    order = sorted(running, key=lambda r: r["launched"] or 0)
    left = WHOLE
    for i, r in enumerate(order):
        if r.get("mem_free") is not None:
            left = min(left, r["mem_free"] - sum(memory(o) for o in order[i:]))
    return left


def _busy(job, running: list[dict], cap: dict) -> tuple[str, list[dict]] | None:
    """What running work denies this job, and which work."""
    if not running:
        return None
    if job["exclusive"]:
        return "it needs the machine to itself", running
    alone = [r for r in running if r["exclusive"]]
    if alone:
        return "that has the machine to itself", alone
    need = card(job, cap)
    users = [r for r in running if card(r, cap)]
    if need and users:
        total, taken = cap.get("gpu_gb"), sum(card(r, cap) for r in users)
        if math.isinf(need + taken) or not total:
            return "both use the graphics card", users
        if need + taken > total:
            return f"needs {need:g} GB of the graphics card, {total - taken:.1f} left", users
    if cap.get("cpus"):
        left = cap["cpus"] - sum(cores(r, cap) for r in running)
        if cores(job, cap) > left:
            return f"needs {cores(job, cap):g} cores, {max(0, left):g} left", running
    left = promised(running)
    if memory(job) > left:
        return f"needs {memory(job):g} GB of memory, {max(0, left):.1f} left", running
    return None


def _names(rows) -> str:
    return ", ".join(r["name"] for r in rows[:3]) + (f" and {len(rows) - 3} more" if len(rows) > 3 else "")


def _blocked(job, running, held, cap, now) -> Wait | None:
    person = next((c for c in held if c.get("person")), None)
    if person and not job.get("with_person"):
        return Wait("person", f"a person has the machine: {person['what']}")
    claims = [c for c in held if not c.get("person") and not c["by"].startswith("job-")
              and (c["exclusive"] or job["exclusive"])]
    if claims:
        return Wait("claim", "behind a claim: " + "; ".join(c["what"] for c in claims)[:200])
    busy = _busy(job, running, cap)
    if not busy:
        return None
    why, whose = busy
    until, left = now, sorted(running, key=lambda r: ends(r, now))
    while left and _busy(job, left, cap):
        until = ends(left.pop(0), now)
    return Wait("busy", f"behind {_names(whose)}: {why}", until)


def ranked(job, queued: list[dict], now: float) -> int:
    """Its priority, or that of a later job of its session that waits for it."""
    own = job.get("priority") or 0
    if own < 0 and now - job["created"] > 3600:
        own = 0
    return max([own, *((r.get("priority") or 0) for r in queued if not r.get("any_order")
                       and lane(r) == lane(job) and r["created"] > job["created"])])


def plan(machine: str, rows: list[dict], held: list[dict], cap: dict, now: float | None = None) -> list[tuple[dict, Wait | None]]:
    """The jobs waiting for a machine in the order they are considered, each with
    what it waits for. None means that nothing known here is in its way."""
    now = now or time.time()
    held = [c for c in held if c["machine"] == machine]
    running = [r for r in rows if r["state"] in ACTIVE and r["machine"] == machine]
    queued = [r for r in rows if r["state"] == "queued" and machine in candidates(r)]
    patience = setting("job_patience_minutes", 5) * 60
    overdue = {r["id"] for r in queued if now - r["created"] > max(patience, length(r))}
    rank = {r["id"]: ranked(r, queued, now) for r in queued}
    queued.sort(key=lambda r: (-rank[r["id"]], *((0, 0, r["created"]) if r["id"] in overdue else (1, length(r), r["created"]))))
    door, out, until = None, [], {r["id"]: ends(r, now) for r in running}
    for job in queued:
        earlier = [] if job.get("any_order") else [
            r for r in running + queued if lane(r) == lane(job) and r["created"] < job["created"]]
        if earlier:
            wait = Wait("order", f"behind {_names(earlier)}, submitted before it by the same session",
                        max((until[r["id"]] for r in earlier if r["id"] in until), default=None)
                        if all(r in running for r in earlier) else None)
        else:
            wait = _blocked(job, running, held, cap, now)
        if wait is None and door and now + length(job) > door[0]:
            wait = Wait("turn", f"{door[1]} {door[2]} and goes first", door[0])
        elif wait and wait.kind == "busy" and not door and (job["id"] in overdue or rank[job["id"]] > 0):
            door = (wait.until or now, job["name"], "has high priority" if rank[job["id"]] > 0 else "has waited longer")
        if wait is None and (job["next_at"] or 0) > now and job["note"]:
            wait = Wait("own", job["note"])
        out.append((job, wait))
    return out
