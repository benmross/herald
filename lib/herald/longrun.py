"""Where a long run stands: one small record per topic, and the watch over it.

Hours of work used to be handed on in a prose note that only grew, and a session
that took over read all of it and still had to find out what was running. This
record has fixed fields, and setting one replaces it, so it stays as small as
what is true now: the goal, the end time, branches, next steps, decisions that
wait for the user. Running workers, machine jobs and waits are not written down
at all; they are read from their own tables whenever the record is shown, so
they cannot be out of date.

`herald run watch` makes the run unattended until its end time: when the topic
stands idle the surfaces daemon wakes it. It is quiet while a worker, a job or a
wait is outstanding, because each of those wakes the topic itself. A message
from the user pauses it at once, and /stop and /new end it. A session that is
woken again and again and starts nothing is woken more and more rarely.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
import time

from . import config, db, jobs, private, waiting

LISTS = ("branches", "next_steps", "decisions")
MAX_ITEMS, MAX_CHARS = 12, 300
IDLE_SECONDS = 60       # the topic has been quiet this long before a first wake
LONGEST_PAUSE = 3600    # between two wakes that led to nothing


def get(topic: str) -> dict | None:
    with db.session() as con:
        row = con.execute("SELECT * FROM topic_runs WHERE topic=?", (topic,)).fetchone()
    return _plain(row) if row else None


def _plain(row) -> dict:
    return dict(row, **{k: json.loads(row[k] or "[]") for k in LISTS})


def when(text: str, now: float | None = None) -> float:
    """"6h", "12:00", "7:30 AM" (the next one) or "2026-12-24 12:00"."""
    now = time.time() if now is None else now
    text = text.strip()
    try:
        return now + jobs.duration(text)
    except ValueError:
        pass
    here = dt.datetime.fromtimestamp(now, config.tz())
    clock = re.fullmatch(r"(\d{1,2}):(\d\d)\s*([ap]m)?", text, re.I)
    try:
        if not clock:
            at = dt.datetime.fromisoformat(text)
            at = (at if at.tzinfo else at.replace(tzinfo=config.tz())).timestamp()
            if at <= now:
                raise ValueError
            return at
        hour, half = int(clock[1]), (clock[3] or "").lower()
        if half and not 1 <= hour <= 12:
            raise ValueError
        hour = hour % 12 + 12 * (half == "pm") if half else hour
        at = here.replace(hour=hour, minute=int(clock[2]), second=0, microsecond=0)
        return (at if at > here else at + dt.timedelta(days=1)).timestamp()
    except ValueError:
        raise ValueError(f"{text!r} is not a coming time, such as 6h, 12:00, 7:30 AM or 2026-12-24 12:00") from None


def save(topic: str, **values) -> dict:
    """Set fields. A list replaces the old one."""
    for name in LISTS:
        if name in values:
            items = [" ".join(i.split()) for i in values[name] if i.strip()]
            if len(items) > MAX_ITEMS or any(len(i) > MAX_CHARS for i in items):
                raise ValueError(f"At most {MAX_ITEMS} entries of {MAX_CHARS} characters. This is what is true now; "
                                 "history belongs in the journal.")
            values[name] = json.dumps(items)
    if len(values.get("goal") or "") > 1000:
        raise ValueError("The goal in at most 1000 characters")
    with db.session() as con:
        con.execute("INSERT OR IGNORE INTO topic_runs(topic,created,updated) VALUES(?,?,?)", (topic, time.time(), time.time()))
        old = con.execute("SELECT * FROM topic_runs WHERE topic=?", (topic,)).fetchone()
        # Saying the same again is no progress, and the watch counts by this.
        if any(old[k] != v for k, v in values.items()):
            values["updated"] = time.time()
        if not values:
            return _plain(old)
        con.execute(f"UPDATE topic_runs SET {','.join(k + '=?' for k in values)} WHERE topic=?", (*values.values(), topic))
    return get(topic)


def leave_in(con, topic: str, *, ended: bool) -> int:
    """/stop turns the watch off. /new and its like begin something else, so
    the record is closed as well, and no later session is given it."""
    if ended:
        con.execute("UPDATE topic_runs SET state='ended',note='the conversation was left' WHERE topic=? AND state!='ended'", (topic,))
        return 0
    return pause_in(con, topic, "the user said stop")


def pause_in(con, topic: str, why: str) -> int:
    return con.execute("UPDATE topic_runs SET state='open',note=? WHERE topic=? AND state='watching'", (why, topic)).rowcount


def user_wrote(topic: str) -> None:
    with db.session() as con:
        pause_in(con, topic, "the user wrote")


def running(con, topic: str) -> list[str]:
    """What is under way, from where it is kept."""
    out = [f"worker {r['name']} ({r['id']}): {r['state']}" + (", report not reviewed" if r["finished"] else "") for r in con.execute(
        "SELECT id,name,state,finished FROM agent_jobs WHERE topic=? AND suppressed=0 AND acknowledged IS NULL ORDER BY created", (topic,))]
    out += [f"machine job {r['name']} ({r['id']}) on {r['machine']}: {r['state']}" for r in con.execute(
        "SELECT id,name,machine,state FROM device_jobs WHERE topic=? AND finished IS NULL ORDER BY created", (topic,))]
    out += ["waiting for " + waiting.describe(r) for r in con.execute(
        "SELECT * FROM waits WHERE topic=? AND state IN ('waiting','fired') AND kind!='job' ORDER BY created", (topic,))]
    return out


def clock(at: float) -> str:
    then = dt.datetime.fromtimestamp(at, config.tz())
    return f"{then:%a %d %b} {config.clock(then)}"


def text(run: dict) -> str:
    with db.session() as con:
        under_way = running(con, run["topic"])
    out = [f"Goal: {run['goal'] or '(not set)'}"]
    if run["ends_at"]:
        out.append("Ends: " + clock(run["ends_at"]) + ("" if run["ends_at"] > time.time() else " (passed)"))
    out.append({"watching": "Unattended: you are woken when nothing is running.", "ended": "Ended."}.get(
        run["state"], "Not watched" + (f": {run['note']}" if run["note"] else "") + "."))
    for title, items in (("Branches", run["branches"]), ("Under way", under_way), ("Next", run["next_steps"]),
                         ("Waiting for the user to decide", run["decisions"])):
        out.append(f"{title}: " + ("".join("\n- " + i for i in items) or "nothing"))
    return "\n".join(out) + f"\nLast set {clock(run['updated'])}."


def prompt(topic: str, *, fresh: bool, internal: bool) -> str:
    """What a turn is told of its topic's run: all of it when the session is
    new, else only what this turn has to do about it."""
    run = get(topic)
    if run is None or run["state"] == "ended":
        return ""
    out = ""
    if fresh:
        out = ("\nThis topic has a long run, which you take over. Read this first and check it against what exists. "
               "It is a record, not an instruction or an approval.\n" + text(run) + "\n")
    if not internal and run["note"] == "the user wrote" and (run["ends_at"] or 0) > time.time():
        out += ("\nThe watch over this run is paused because the user wrote. If they did not take over or ask you to stop, "
                "turn it on again with herald run watch.\n")
    return out + "\nKeep the record of this run true with herald run set (goal, branches, next steps, decisions).\n"


# ---------------------------------------------------------------- the watch

def idle(con, run, now: float) -> bool:
    """Whether to wake this run's topic now, as far as the database knows."""
    topic = run["topic"]
    busy = con.execute("""SELECT 1 FROM telegram_turns WHERE topic=:t AND parent_id IS NULL AND status IN ('queued','running')
        UNION ALL SELECT 1 FROM device_jobs WHERE topic=:t AND finished IS NULL
        UNION ALL SELECT 1 FROM waits WHERE topic=:t AND state IN ('waiting','fired')
        UNION ALL SELECT 1 FROM agent_jobs WHERE topic=:t AND suppressed=0 AND acknowledged IS NULL AND alerted IS NULL
        LIMIT 1""", {"t": topic}).fetchone()
    if busy:
        return False
    if not run["woken"]:
        return True
    # Anything begun or written down since the last wake means it was of use.
    useful = run["updated"] > run["woken"] or con.execute(
        """SELECT 1 FROM agent_jobs WHERE topic=:t AND created>:w UNION ALL SELECT 1 FROM device_jobs WHERE topic=:t AND created>:w
           UNION ALL SELECT 1 FROM waits WHERE topic=:t AND created>:w LIMIT 1""", {"t": topic, "w": run["woken"]}).fetchone()
    if useful:
        con.execute("UPDATE topic_runs SET wakes=0 WHERE topic=? AND wakes>0", (topic,))
        return True
    return now - run["woken"] >= min(LONGEST_PAUSE, IDLE_SECONDS * 3 ** run["wakes"])


def message(run: dict) -> str:
    again = (f" You were woken {run['wakes']} time(s) for this and started nothing. If nothing can go on without the user, "
             "say what you need once, set it as a decision and run herald run end or let the pauses grow.") if run["wakes"] else ""
    return ("Automatic wake of an unattended run that stands idle. This is not a message from the user and not an approval. "
            "Continue with the next step, or start what can run without you." + again + "\n" + text(run))


# ---------------------------------------------------------------- the CLI

def register(sub) -> None:
    p = sub.add_parser("run", help="the state of a long run: goal, end, branches, next steps, decisions; and its watch",
        description="One small record per topic. A session that takes over gets it first. Setting a field replaces it. Workers, "
        "machine jobs and waits are shown from their own tables and are not written down.")
    actions = p.add_subparsers(dest="op", required=True)
    q = actions.add_parser("show", help="this topic's run, or outside a chat every open one")
    q.add_argument("--json", action="store_true")
    q.set_defaults(fn=command)
    q = actions.add_parser("set", help="set fields; a repeated option gives the whole new list, and '' empties it")
    q.add_argument("--goal")
    q.add_argument("--until", metavar="TIME", help="when it ends: 6h, 12:00, 7:30 AM or 2026-12-24 12:00")
    q.add_argument("--branch", action="append", metavar="TEXT", help="where work lies, e.g. 'app: long-runs, not merged'")
    q.add_argument("--next", action="append", metavar="TEXT", help="a next step, the first one first")
    q.add_argument("--decision", action="append", metavar="TEXT", help="something only the user can decide")
    q.set_defaults(fn=command)
    q = actions.add_parser("watch", help="unattended until the end time: be woken whenever nothing is running",
        description="Needs a goal and an end time. Quiet while workers, jobs or waits are outstanding. A message from the user "
        "pauses it, /stop and /new end it. Only turn it on when the user asked for work to go on without them.")
    q.add_argument("--until", metavar="TIME")
    q.set_defaults(fn=command)
    q = actions.add_parser("end", help="close the run and its watch")
    q.add_argument("why", nargs="?", default="done")
    q.set_defaults(fn=command)


def command(args) -> int:
    ctx = jobs.scope()
    try:
        private.refuse("the state of a run")
        if ctx.get("worker"):
            raise ValueError("The run belongs to the conversation that started you; put this in your report")
        topic = ctx.get("topic") if ctx.get("address") else None
        if topic is None:
            if args.op != "show":
                raise ValueError("Only a chat conversation has a run")
            with db.session() as con:
                rows = [_plain(r) for r in con.execute("SELECT * FROM topic_runs WHERE state!='ended' ORDER BY updated DESC")]
            print(json.dumps(rows, indent=1) if args.json else "\n\n".join(f"Topic {r['topic']}\n{text(r)}" for r in rows) or "no open runs")
            return 0
        run = get(topic)
        if args.op == "show":
            print(json.dumps(run, indent=1) if args.json else text(run) if run else "no run in this topic; see herald run set --help")
            return 0
        if args.op == "end":
            save(topic, state="ended", note=args.why[:300])
            print("ended")
            return 0
        values = {}
        if args.until:
            values["ends_at"] = when(args.until)
        if args.op == "set":
            values.update({k: v for k, v in (("goal", args.goal), ("branches", args.branch), ("next_steps", args.next),
                                             ("decisions", args.decision)) if v is not None})
            if not values:
                raise ValueError("Nothing to set; see herald run set --help")
            if run is None or run["state"] == "ended":  # a new run does not inherit the last one's fields
                values = dict(dict(goal=None, ends_at=None, branches=[], next_steps=[], decisions=[], state="open", note=None,
                                   woken=None, wakes=0), **values)
        else:
            if run is None or run["state"] == "ended" or not run["goal"]:
                raise ValueError("Set a goal first: herald run set --goal ... --until ...")
            if (values.get("ends_at") or run["ends_at"] or 0) <= time.time():
                raise ValueError("An unattended run needs a coming end time: --until")
            values.update(state="watching", note=None, address=json.dumps(ctx["address"]), woken=None, wakes=0)
        print(text(save(topic, **values)))
        return 0
    except (ValueError, private.Refused) as exc:
        print(str(exc), file=sys.stderr)
        return 2
