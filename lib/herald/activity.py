"""Who is actively mid-turn, right now, across Herald's conversational surfaces.

Restarting a service out from under a live turn kills it before its reply goes
out. Telegram's send() only happens after the turn's subprocess exits, so a
`systemctl restart` issued while that turn is still running kills the very
process that was going to deliver the answer -- silently, with nothing left to
explain why the user never heard back.

The design this exists for: a session that just edited Herald's own code never
restarts anything itself. It calls `herald restart --defer`, which only ever
writes a request file (see `request_restart` / `pending_restart`) -- always
safe, even from inside the live turn asking for it. `bin/herald-telegram`'s
own dispatcher is what actually watches for that request and acts on it, and
it only ever checks *after* a turn's Turn has already exited, never from
inside one -- so there is no "am I my own blocker" question to answer here.

One JSON file per active turn, named by key, under `logs/active/`. Writing and
deleting a uniquely-named file has no interleaving hazard even across several
turns running as separate threads -- there is no shared file two turns could
corrupt by writing at once, and no lock to forget to release.
"""

from __future__ import annotations

import json
import os
import time

from . import config

ACTIVE_DIR = config.LOGS / "active"
RESTART_REQUEST = config.LOGS / "restart_request.json"
restarting = False
RESTART_GRACE = 300
RESUME_WORKER = "resuming after bridge restart"
PAUSED = "HERALD_PAUSED_FOR_RESTART"


def expired(request):
    return bool(request and "requested_at" in request and
                time.time() - request["requested_at"] >= RESTART_GRACE)


class Turn:
    """Context manager: mark `key` (on `service`) active for one turn."""

    def __init__(self, service: str, key: str):
        self.service = service
        self.key = key
        safe = "".join(c if c.isalnum() or c in "-_:" else "_"
                       for c in f"{service}:{key}")
        self.path = ACTIVE_DIR / f"{safe}.json"

    def __enter__(self) -> "Turn":
        ACTIVE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "service": self.service, "key": self.key,
            "pid": os.getpid(), "started": time.time(),
        }))
        os.replace(tmp, self.path)
        return self

    def __exit__(self, *exc) -> bool:
        self.path.unlink(missing_ok=True)
        return False


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, just owned by someone else -- still alive
    return True


def active() -> list[dict]:
    """Every turn currently in flight, minus stale entries -- a Turn whose
    registering process died without reaching `__exit__` (a crash, a `kill
    -9`) leaves its file behind, so a dead pid is treated as not active and
    cleaned up here rather than blocking a restart forever.
    """
    if not ACTIVE_DIR.exists():
        return []
    out = []
    for path in sorted(ACTIVE_DIR.glob("*.json")):
        try:
            info = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not _pid_alive(info.get("pid")):
            path.unlink(missing_ok=True)
            continue
        out.append(info)
    return out


def request_restart(units: list[str], reason: str, *, soon: bool = False, patient: bool = False) -> None:
    """Ask for a restart without performing one.

    Safe to call from inside a live turn -- it only ever writes a file. By
    default it waits until no chat turn and no worker runs, and none of them
    notices it. `soon` asks running workers to pause at a safe point and, after
    `RESTART_GRACE`, interrupts those that have not; with `patient` too it waits
    for all of them. A later request can hurry an earlier one, never slow it
    down, and keeps its deadline.
    """
    RESTART_REQUEST.parent.mkdir(parents=True, exist_ok=True)
    before = pending_restart() or {}
    patient = (soon and patient) or bool(before.get("patient"))
    soon = soon or patient or "requested_at" in before
    how = ({"patient": True} if patient else {"requested_at": before.get("requested_at", time.time())} if soon
           else {"when_idle": True})
    tmp = RESTART_REQUEST.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"units": units, "reason": reason, **how}))
    os.replace(tmp, RESTART_REQUEST)


def pausing() -> dict | None:
    """The pending restart, if running workers are to pause for it."""
    request = pending_restart()
    return None if not request or request.get("when_idle") else request


def pending_restart() -> dict | None:
    if not RESTART_REQUEST.exists():
        return None
    try:
        return json.loads(RESTART_REQUEST.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def clear_restart_request() -> None:
    RESTART_REQUEST.unlink(missing_ok=True)


def checkpoint_workers(seen=None):
    """Ask steerable workers to end at a safe boundary, without stopping a command.

    Use an ordinary process wait so a bridge predating this option can drain too.
    A queued message cannot grant authority. The writer chooses its safe point.
    """
    from . import agents, db, think
    live = {t["key"]: t["pid"] for t in active() if t["service"] == "telegram"}
    asked = 0
    with db.session() as con:
        con.execute("BEGIN IMMEDIATE")
        for row in con.execute("""SELECT id,writable,policy,attempt FROM agent_jobs WHERE state='running'
                AND suppressed=0 AND session IS NOT NULL AND engine IN ('claude','codex')""").fetchall():
            pid = live.get("agent-" + row["id"])
            attempt = (row["id"], row["attempt"])
            if not pid or (seen is not None and attempt in seen):
                continue
            command = f"herald wait process {int(pid)}"
            text = ("\nHerald maintenance: a bridge reload is pending. At your next safe boundary, "
                    "finish any in-flight edit or foreground command. If finished, report normally. "
                    "If already waiting for a job, end your turn with that wait. Otherwise, if unfinished, "
                    "save a short checkpoint and run " + command +
                    " --then 'Bridge reloaded. Check partial changes and existing jobs before continuing the assignment.' "
                    "Then end your turn if the wait was saved. Do not stop machine jobs. No new permissions.")
            if not agents.unrestricted(row):
                if seen is None:  # an older bridge cannot park readers
                    continue
                command = PAUSED
                text = ("\nHerald maintenance: a reload is pending. If finished, report normally. "
                        "Otherwise pause at a safe boundary by replying exactly " + PAUSED)
            if seen is not None:
                # Maintenance belongs only to this process. Never persist it as
                # a follow-up that would tell a restarted worker to pause again.
                key = "agent-" + row["id"]
                if not think.asleep(key) and think.steer(key, text):
                    seen.add(attempt)
                    asked += 1
                continue
            asked += con.execute("""UPDATE agent_jobs SET steering=coalesce(steering,'')||?
                WHERE id=? AND instr(coalesce(steering,''),?)=0""", (text, row["id"], command)).rowcount
    return asked
