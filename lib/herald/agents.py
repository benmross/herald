"""Managed delegation. The job itself is the outbox until its parent reviews it."""
from __future__ import annotations

import contextlib
import json
import math
import os
from pathlib import Path
import subprocess
import threading
import time
import uuid

from . import capacity, claude_accounts, codex_accounts, config, db, private, think, usage, waiting

changed = threading.Event()


@contextlib.contextmanager
def scope(value):
    token = think.agent_scope.set(value)
    try:
        yield
    finally:
        think.agent_scope.reset(token)


def defaults(engine):
    prefix = f"engines.{engine}."
    return (config.get(prefix + "default_subagent_model") or config.get(prefix + "model"),
            config.get(prefix + "default_subagent_reasoning_effort") or config.get(prefix + "effort") or "auto")


def instruction():
    if not config.get("engines.delegation.enabled", True):
        return ""
    options = ", ".join(f"{e} {m or 'default'} {f}" for e in config.enabled_engines()
                        for m, f in [defaults(e)])
    return (f"\nManaged workers ({config.get('engines.delegation.max_workers', 3)} slots, defaults: {options}). "
            "For permitted independent work use herald agent start --name NAME --engine ENGINE "
            "[--model ID --effort LEVEL] 'brief'. Prefer --engine auto for interchangeable work. "
            "Use herald agent models for exact choices. Default read-only. For writes add --write --cwd DIR "
            "with separate ownership. Never duplicate work with native agents. "
            "Reuse a worker with herald agent followup ID 'message' (live or finished) or "
            "herald agent resume ID [message] after it stops. Use the returned ID for the next report. "
            "To wait for a machine job, unit, process or log line run herald wait and end the turn; no model polls. "
            "Do other work first. When only workers remain run herald agent yield 'objective and next steps' "
            "then end this turn with a brief progress update. Don't poll. Reports wake you automatically. "
            "Review each report and run herald agent ack ID [ID ...] before the final answer.\n")


def select_engine():
    """Choose only on an explicit auto request. Do not retry on another engine."""
    scores = {}
    with db.session() as con:
        assigned = dict(con.execute("SELECT engine,count(*) FROM agent_jobs WHERE state IN ('running','queued') GROUP BY engine"))
    for e in config.enabled_engines():
        try:
            if e == "claude" and claude_accounts.enabled():
                model = defaults(e)[0]
                row = claude_accounts.select(None, model)
                score = capacity.claude(row, model, claude_accounts.reserved(row))
            elif e == "codex" and codex_accounts.enabled():
                score = capacity.codex(codex_accounts.select())
            else:
                with db.session() as con:
                    snap = usage._saved(con, "snapshot", e)
                    status = usage._saved(con, "status", e)
                if status and not status.get("ok"):
                    continue
                if not snap or not 0 <= time.time() - snap["sampled_at"] <= config.get("usage.max_age_minutes", 45)*60:
                    continue
                windows = [(w["used_percent"], w["resets_at"]) for w in snap["windows"]]
                if not windows or any(not math.isfinite(used) or not 0 <= used < 100 or
                                      (end is None and used != 0) or
                                      (end is not None and (not math.isfinite(end) or end <= time.time()))
                                      for used, end in windows):
                    continue
                if e == "kiro" and not any(w.get("credits_total", 0) > w.get("credits_used", 0)
                                           and w.get("resets_at") for w in snap["windows"]):
                    continue
                score = capacity.urgency(windows)
            if score >= 0:
                scores[e] = score / (1 + assigned.get(e, 0))
        except (ValueError, TypeError, KeyError, OSError, RuntimeError, subprocess.SubprocessError):
            continue
    if not scores:
        raise ValueError("No fresh verified capacity for automatic selection. Choose an engine explicitly.")
    return max(scores, key=scores.get)


def resolve(engine, model, effort):
    if engine == "auto":
        if model or effort:
            raise ValueError("Select an engine for a specific model or effort")
        engine = select_engine()
    engine = think.resolve_engine(engine)
    default_model, default_effort = defaults(engine)
    model = model or default_model
    level = effort or default_effort
    if model or effort:
        rows = think.available_models(engine)
        row = next((r for r in rows if r["model"] == model), None)
        if model and not row:
            raise ValueError("Unknown model. See herald agent models --engine " + engine)
        if row and level != "auto" and level not in row.get("efforts", []):
            if effort:
                raise ValueError("Effort unavailable for this model. See herald agent models.")
            level = "auto"
    think.normalize_effort(level)
    return engine, model, level


def outstanding(topic, generation, root=None):
    """A follow-up or fresh native session must still know about parked work."""
    if not generation:
        return []
    with db.session() as con:
        return [dict(r) for r in con.execute("""SELECT id,name,state,checkpoint FROM agent_jobs
            WHERE topic=? AND generation=? AND acknowledged IS NULL AND suppressed=0
            AND (? IS NULL OR reviewed IS NOT ?) ORDER BY created""", (topic, generation, root, root))]


def start(ctx, args):
    if not config.get("engines.delegation.enabled", True):
        raise ValueError("Managed delegation disabled")
    if args.write and (not config.get("engines.delegation.allow_writes", True) or not args.cwd):
        raise ValueError("Writes require delegation.allow_writes and an explicit --cwd")
    cwd = Path(args.cwd or os.getcwd()).resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError("Expected a directory")
    brief = Path(args.brief_file).read_text() if args.brief_file else args.brief
    if not brief or not brief.strip():
        raise ValueError("Supply a brief or --brief-file")
    device = getattr(args, "device", None)
    if device:
        from . import devices
        if not args.write or device not in devices.machines():
            raise ValueError("An exclusive device claim requires --write and a configured machine")
    engine, model, effort = resolve(args.engine, args.model, args.effort)
    job = uuid.uuid4().hex[:16]
    key = args.key or ctx.get("root", ctx["turn"]) + "/" + args.name
    with db.session() as con:
        con.execute("BEGIN IMMEDIATE")
        if ctx.get("root") and not con.execute(
                "SELECT 1 FROM telegram_turns WHERE id=? AND topic=? AND status='running'",
                (ctx["root"], ctx["topic"])).fetchone():
            raise ValueError("The requesting turn ended")
        con.execute("""INSERT INTO agent_jobs
            (id,topic,generation,address,parent_turn,assignment,name,brief,cwd,writable,engine,model,effort,created,device)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(topic,generation,assignment) DO NOTHING""",
            (job, ctx["topic"], ctx["generation"], json.dumps(ctx["address"]) if ctx.get("address") else None,
             ctx["turn"], key, args.name, brief, str(cwd), args.write, engine, model, effort, time.time(), device))
        row = con.execute("SELECT * FROM agent_jobs WHERE topic=? AND generation=? AND assignment=?",
                          (ctx["topic"], ctx["generation"], key)).fetchone()
        if (row["brief"], row["cwd"], row["writable"], row["device"]) != (brief, str(cwd), args.write, device) or (
                args.engine != "auto" and (row["engine"], row["model"], row["effort"]) != (engine, model, effort)):
            raise ValueError("Assignment key reused for different work. Choose another --key.")
        return dict(row)


def _continue(con, ctx, row, args):
    """A new report on the same native session. Never overwrite a previous report."""
    if not config.get("engines.delegation.enabled", True):
        raise ValueError("Managed delegation disabled")
    if row["writable"] and not config.get("engines.delegation.allow_writes", True):
        raise ValueError("Worker writes disabled")
    if ctx.get("root") and not con.execute(
            "SELECT 1 FROM telegram_turns WHERE id=? AND topic=? AND status='running'",
            (ctx["root"], ctx["topic"])).fetchone():
        raise ValueError("The requesting turn ended")
    if not row["finished"]:
        raise ValueError("Worker is still active. Use followup to steer it or wait for cancellation.")
    if not row["session"] and row["started"]:
        raise ValueError("No saved worker session. Inspect partial work before making another assignment.")
    if str(Path(row["cwd"]).resolve(strict=True)) != row["cwd"] or not Path(row["cwd"]).is_dir():
        raise ValueError("The worker directory changed")
    message = (args.message or "").strip()
    if not message and args.operation == "followup":
        raise ValueError("Supply a follow-up message")
    brief = message or "Continue the unfinished assignment. Check previous actions before repeating any work."
    if not row["session"]:  # Cancelled before the first launch.
        brief = row["brief"] + "\n" + brief
    key = "resume/" + row["id"] + "/" + (args.key or ctx.get("root") or ctx["turn"])
    previous = con.execute("SELECT * FROM agent_jobs WHERE topic=? AND generation=? AND assignment=?",
                           (ctx["topic"], ctx["generation"], key)).fetchone()
    if previous:
        if previous["brief"] != brief or any(previous[k] != row[k] for k in
                ("engine", "model", "effort", "cwd", "writable", "device", "name")):
            raise ValueError("Follow-up key reused for different work. Choose another --key.")
        return previous
    if row["session"]:
        active = con.execute("""SELECT id FROM agent_jobs WHERE engine=? AND session=?
            AND state IN ('queued','running','waiting','cancelling')""", (row["engine"], row["session"])).fetchone()
        if active:
            raise ValueError("That session is already active. Use herald agent status for its current ID.")
    job = uuid.uuid4().hex[:16]
    con.execute("""INSERT INTO agent_jobs
        (id,topic,generation,address,parent_turn,assignment,name,brief,cwd,writable,engine,model,effort,created,device,session)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (job, ctx["topic"], ctx["generation"], json.dumps(ctx["address"]) if ctx.get("address") else None,
         ctx["turn"], key, row["name"], brief, row["cwd"], row["writable"], row["engine"], row["model"],
         row["effort"], time.time(), row["device"], row["session"]))
    return con.execute("SELECT * FROM agent_jobs WHERE id=?", (job,)).fetchone()


def register(sub):
    parser = sub.add_parser("agent", help="run and collect durable background workers")
    parser.set_defaults(fn=command)
    actions = parser.add_subparsers(dest="operation", required=True)
    models = actions.add_parser("models", help="list enabled models and thinking levels")
    models.add_argument("--engine", choices=think.ENGINES)
    launch = actions.add_parser("start", help="queue a worker with the surfaces daemon and return immediately")
    launch.add_argument("--engine", choices=[*think.ENGINES, "auto"], help="default is the configured engine")
    launch.add_argument("--name", required=True)
    launch.add_argument("--key", help="unique assignment within conversation, default turn/name")
    launch.add_argument("--model")
    launch.add_argument("--effort", "--thinking", help="native reasoning level or auto")
    launch.add_argument("--cwd")
    launch.add_argument("--device", help="queue until an exclusive machine claim is available")
    access = launch.add_mutually_exclusive_group()
    access.add_argument("--write", action="store_true", help="allow edits in an exclusively assigned working directory")
    access.add_argument("--read-only", action="store_true", help="default")
    brief = launch.add_mutually_exclusive_group(required=True)
    brief.add_argument("--brief-file")
    brief.add_argument("brief", nargs="?")
    for name, help_text in (("resume", "continue a stopped worker with its saved session"),
                            ("followup", "steer an active worker or continue its saved session")):
        action = actions.add_parser(name, help=help_text, description=help_text + ". "
            "The original scope, permissions and engine stay fixed. A continuation returns a new report ID.")
        action.add_argument("id", help="assignment ID from herald agent status")
        action.add_argument("message", nargs="?" if name == "resume" else None)
        action.add_argument("--key", help="deduplicate a continuation across parent turns")
    actions.add_parser("status", help="show this conversation's workers, or the terminal inbox")
    actions.add_parser("yield", help="save a checkpoint, then end the parent turn").add_argument("checkpoint")
    actions.add_parser("ack", help="mark reviewed reports for acknowledgement on successful turn").add_argument("ids", nargs="+")
    for name, help_text in (("result", "read a full report"), ("cancel", "stop a worker"),
                            ("steer", "give a queued or live worker new instructions")):
        action = actions.add_parser(name, help=help_text)
        action.add_argument("id")
        if name == "steer":
            action.add_argument("message")


def command(args):
    private.refuse("delegation")
    try:
        ctx = json.loads(os.environ.get("HERALD_AGENT_SCOPE", "{}"))
        if ctx.get("worker"):
            raise ValueError("Nested delegation is disabled")
        if args.operation == "models":
            for engine in [args.engine] if args.engine else config.enabled_engines():
                for row in think.available_models(engine):
                    levels = []
                    for level in row.get("efforts", []):
                        try:
                            think.normalize_effort(level)
                            levels.append(level)
                        except ValueError:
                            continue
                    print(engine, row["model"], *levels)
            return 0
        if not ctx:
            if os.environ.get("HERALD_TOPIC"):
                raise ValueError("No managed parent context. Restart the bridge before delegating.")
            ctx = dict(topic="terminal", generation="terminal", turn=uuid.uuid4().hex)
        if args.operation == "start":
            rows = [start(ctx, args)]
            if not ctx.get("address"):
                print("Terminal inbox only. Requires running surfaces daemon. Read with herald agent result ID.")
        else:
            rows = operate(ctx, args)
        for row in rows:
            print(json.dumps({k: row[k] for k in ("id", "name", "state", "engine", "model", "effort",
                                                  "created", "finished", "acknowledged")}))
            if args.operation == "result":
                print(row["report"] or "No report yet")
        return 0
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(str(exc))
        return 2


def operate(ctx, args):
    op = args.operation
    where = "topic=? AND generation=? AND suppressed=0"
    if op in ("resume", "followup", "status", "result"):
        # /stop suppresses wakes. Only a new explicit request may resume work.
        where = "topic=? AND generation=?"
    who = (ctx["topic"], ctx["generation"])
    with db.session() as con:
        if op == "status":
            return con.execute(f"SELECT * FROM agent_jobs WHERE {where} ORDER BY created DESC", who).fetchall()
        con.execute("BEGIN IMMEDIATE")
        if op == "yield":
            if not ctx.get("address"):
                raise ValueError("Only managed chat parents can yield")
            rows = con.execute(f"UPDATE agent_jobs SET checkpoint=? WHERE {where} AND acknowledged IS NULL AND reviewed IS NULL",
                               (args.checkpoint, *who))
            if not rows.rowcount:
                raise ValueError("No outstanding work to wait for")
            print("Checkpoint saved. End this turn now. Reports will return automatically.")
            return []
        rows = []
        for job in args.ids if op == "ack" else [args.id]:
            row = con.execute(f"SELECT * FROM agent_jobs WHERE {where} AND id=?", (*who, job)).fetchone()
            if not row:
                raise ValueError("Unknown assignment in this conversation")
            if op == "resume" or (op == "followup" and row["finished"]):
                rows.append(_continue(con, ctx, row, args))
                continue
            if op == "ack" and row["acknowledged"] is None:
                if not row["finished"]:
                    raise ValueError("Worker has not finished")
                con.execute("UPDATE agent_jobs SET reviewed=?,acknowledged=? WHERE id=?",
                            (ctx.get("root", ctx["turn"]), None if ctx.get("address") else time.time(), job))
            elif op == "cancel":
                cancel(con, "id=?", (job,))
            elif op in ("steer", "followup"):
                if row["suppressed"] or not args.message.strip():
                    raise ValueError("A live worker and nonempty message are required")
                if row["state"] not in ("queued", "waiting") and (row["state"] != "running" or row["engine"] == "kiro"):
                    raise ValueError("Worker cannot accept live steering")
                con.execute("UPDATE agent_jobs SET steering=coalesce(steering,'')||? WHERE id=?",
                            ("\n" + args.message, job))
                # One that ended its turn to wait goes on now; what it waits for stays saved.
                con.execute("UPDATE agent_jobs SET state='queued' WHERE id=? AND state='waiting'", (job,))
                print("Queued. Any undelivered instruction will appear in the report.")
            rows.append(con.execute("SELECT * FROM agent_jobs WHERE id=?", (job,)).fetchone())
        return rows


def cancel(con, where, params):
    con.execute(f"""UPDATE agent_jobs SET state='cancelled',finished=?,
                    report=coalesce(report||char(10),'')||CASE WHEN started IS NULL THEN 'Cancelled before launch'
                    ELSE 'Cancelled while it waited' END
                    WHERE state IN ('queued','waiting') AND {where}""", (time.time(), *params))
    con.execute(f"UPDATE agent_jobs SET state='cancelling' WHERE state='running' AND {where}", params)


def abandon(topic, ts, *, retire=True):
    generation = ts.pop("agent_generation", None) if retire else ts.get("agent_generation")
    if not generation:
        return False
    with db.session() as con:
        params = (topic, generation)
        where = "topic=? AND generation=? AND acknowledged IS NULL AND suppressed=0"
        cancel(con, where, params)
        count = con.execute(f"UPDATE agent_jobs SET suppressed=1 WHERE {where}", params).rowcount
        count += waiting.drop_in(con, topic, generation)
    changed.set()
    return bool(count)
