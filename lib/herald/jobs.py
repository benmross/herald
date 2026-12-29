"""Jobs on a machine: commands that end, run when there is room for them.

A claim (devices.py) is for continuous use: a session says it is on a machine
and lets go when it is done. A task that ends needs more. On the night of
24 December 2026 workers built locks, a queue and a stop rule of their own in
shell scripts on one GPU machine, and sat in model turns to wait for each
other. A job is that, once, for every machine in `devices.machines`:

- It waits behind the machine's exclusive claims and until memory, cores and
  the graphics card have room for it (jobqueue.py says when and in what order),
  and holds a claim of its own only while it runs.
- It runs on the machine, detached, under a runner (`RUNNER`) that enforces the
  time limit and the stop rule itself. The end of a turn, a dropped connection
  and a restart of the surfaces daemon change nothing about it.
- Its log stays on the machine. The end of it, the exit code and the duration
  are stored here when it ends.
- A machine that does not answer is waited for. Nothing is concluded from
  silence: a job ends only when the machine itself says how.

A person comes first. While `devices.person` holds a machine, jobs there that
use the graphics card are stopped and queued again, because a stopped process
still holds the card's memory; the rest are paused where they stand. `follow`
reads that from the claim on every look, so ending the claim, or letting it
expire, puts everything back.

The surfaces daemon is the only one that starts and follows jobs
(conversation/waits.py). The CLI writes rows. A job is started at most once per
attempt: its directory on the machine is made with `mkdir`, so a start that was
sent twice, because the answer to the first got lost, finds it and does nothing.

`--stop-when` is a command that exits 0 while the person needs the machine and
1 while they do not. Anything else means the command itself is broken; after
`BROKEN` such answers in a row the job ends as failed and says so, because a
stop rule that does not work must not look like a free machine.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import math
import os
import pathlib
import re
import shlex
import threading
import time
import uuid

from . import config, db, devices, jobqueue, private
from .jobqueue import ACTIVE

ENDED = ("done", "failed", "timeout", "cancelled", "stopped", "lost")
BROKEN = 3             # broken answers of a check in a row before it counts
STARTING_GRACE = 30    # seconds a started job may take to show its runner
KEEP_DAYS = 30         # a finished job's directory stays this long on its machine
TAIL_BYTES = 4000

#: Runs on the job's machine, in bash 3.2 (macOS) as well. `$1` is the job's
#: directory. Its last act is always `result`: "<why> <exit code> <epoch>".
#: Set when a job ends, so that whoever waits for it is told at once.
ended = threading.Event()
HELD = 6  # looks held on one machine at a time

RUNNER = r"""
d=$1; cd "$d" || exit 1
trap '' HUP
echo $$ > runner.tmp && mv runner.tmp runner
date +%s > started
limit=$(cat limit); job=; bad=0
finish() { echo "$1 $2 $(date +%s)" > result.tmp && mv result.tmp result; exit 0; }
tree() {
  ps -eo pid=,ppid= | awk -v root="$1" '{kids[$2]=kids[$2]" "$1}
    function walk(p,  n,a,i){print p; n=split(kids[p],a," "); for(i=1;i<=n;i++) walk(a[i])} END{walk(root)}'
}
marked() {  # what left the tree still carries the name it was started with
  if [ -d /proc/self ]; then grep -lsxz "HERALD_JOB_RUN=$d" /proc/[0-9]*/environ 2>/dev/null | cut -d/ -f3
  else ps -Eww -Axo pid=,command= 2>/dev/null | awk -v m="HERALD_JOB_RUN=$d" 'index($0, m) && !/awk -v m=/{print $1}'; fi
}
freeze() { all=$(tree "$job"); kill "-$1" -- "-$job" 2>/dev/null; kill "-$1" $all 2>/dev/null; }
stop_all() {
  [ -n "$job" ] || return
  # Listed first: once a parent is gone its children are nobody's.
  all="$(tree "$job") $(marked)"
  kill -TERM -- "-$job" 2>/dev/null; kill -TERM $all 2>/dev/null
  # A paused process takes the signal only once it goes on.
  kill -CONT -- "-$job" 2>/dev/null; kill -CONT $all 2>/dev/null
  i=0; while [ $i -lt 50 ]; do
    left=; for p in $all; do kill -0 "$p" 2>/dev/null && left=1; done
    kill -0 -- "-$job" 2>/dev/null && left=1
    [ -n "$left" ] || return
    sleep 0.2; i=$((i+1))
  done
  kill -KILL -- "-$job" 2>/dev/null; kill -KILL $all 2>/dev/null
}
trap 'stop_all; if [ -f cancel ]; then finish cancelled -; else finish lost -; fi' TERM INT
needed() {
  set -m; bash "$d/check" > check.out 2>&1 < /dev/null & c=$!; set +m
  i=0; while kill -0 $c 2>/dev/null && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done
  if kill -0 $c 2>/dev/null; then kill -KILL -- -$c 2>/dev/null; wait $c 2>/dev/null; rc=timeout
  else wait $c; rc=$?; fi
  case $rc in 0) return 0;; 1) bad=0; return 1;; esac
  bad=$((bad+1)); echo "$rc" > check.rc
  [ $bad -lt BROKEN ] || { stop_all; finish check-broken -; }
  return 1
}
if [ -f check ]; then
  needed && finish needed -
  while [ $bad -gt 0 ]; do sleep 1; needed && finish needed -; done
fi
[ -f cancel ] && finish cancelled -
cwd=$(cat cwd); case $cwd in "~") cwd=$HOME;; "~/"*) cwd=$HOME/${cwd#"~/"};; esac
SECONDS=0; held=
set -m
( export HERALD_JOB_RUN="$d"; cd "${cwd:-$HOME}" && exec bash "$d/command" ) >> log 2>&1 < /dev/null &
job=$!
set +m
while kill -0 $job 2>/dev/null; do
  [ -f cancel ] && { stop_all; finish cancelled -; }
  [ $SECONDS -ge "$limit" ] && { stop_all; finish timeout -; }
  [ -f check ] && needed && { stop_all; finish needed -; }
  if [ -f pause ]; then
    [ -n "$held" ] || held=$SECONDS
    freeze STOP; sleep 1; SECONDS=$held   # the time limit stands still too
  elif [ -n "$held" ]; then held=; freeze CONT
  else i=0; while [ $i -lt 4 ] && kill -0 $job 2>/dev/null; do sleep 0.25; i=$((i+1)); done; fi
done
wait $job; code=$?
stop_all   # what it left running belongs to it, and the next job is waiting
finish exit $code
""".replace("BROKEN", str(BROKEN))

COMMON = r"""
trap '' HUP PIPE
umask 077
root="${XDG_STATE_HOME:-$HOME/.local/state}/herald-jobs"; d="$root/$JOB"; unit="herald-job-$JOB"
[ -n "${XDG_RUNTIME_DIR:-}" ] || export XDG_RUNTIME_DIR="/run/user/$(id -u)"
alive() { p=$(cat "$d/runner" 2>/dev/null) && [ -n "$p" ] && ps -ww -o args= -p "$p" 2>/dev/null | grep -qF "$d"; }
report() {
  # Asked first: a runner that ends between the two questions has left its result.
  up=; alive && up=1
  echo "now=$(date +%s)"; echo "log=$d/log"
  [ -f "$d/started" ] && echo "started=$(cat "$d/started")"
  if [ -f "$d/result" ]; then echo "result=$(cat "$d/result")"
    [ -f "$d/check.rc" ] && echo "check=$(cat "$d/check.rc"): $(head -c 300 "$d/check.out" 2>/dev/null | tr '\n' ' ')"
  elif [ ! -d "$d" ]; then echo "missing=1"
  elif [ -n "$up" ]; then echo "alive=1"
  elif [ -f "$d/runner" ]; then echo "gone=1"; fi
  echo "tail="; tail -c "$BYTES" "$d/log" 2>/dev/null
}
"""

#: How a running job is looked at: the look carries whether it is to stand still.
LOOK = r"""
if [ -n "$PAUSE" ]; then [ -d "$d" ] && : > "$d/pause"; else rm -f "$d/pause"; fi
# Stay for a while and answer the moment it ends, or is paused or cancelled.
until=$((SECONDS+HOLD))
while [ $SECONDS -lt $until ] && [ ! -f "$d/result" ] && [ ! -f "$d/pause" ] && [ ! -f "$d/cancel" ] \
  && [ -f "$d/runner" ] && kill -0 "$(cat "$d/runner")" 2>/dev/null; do sleep 0.3; done
report
"""

START = r"""
if mkdir -p "$root" && mkdir "$d" 2>/dev/null; then
  find "$root" -mindepth 1 -maxdepth 1 -type d -mtime +"$KEEP" -exec rm -rf {} + 2>/dev/null
  printf '%s' "$RUNNER" > "$d/runner.sh"; printf '%s\n' "$COMMAND" > "$d/command"
  printf '%s' "$CWD" > "$d/cwd"; printf '%s' "$LIMIT" > "$d/limit"; : > "$d/log"
  [ -z "$CHECK" ] || printf '%s\n' "$CHECK" > "$d/check"
  # A user unit outlives the connection only where the user manager does.
  if [ -z "${HERALD_JOBS_PLAIN:-}" ] && command -v systemd-run >/dev/null 2>&1 \
     && systemctl --user show-environment >/dev/null 2>&1 \
     && { [ -n "$LOCAL" ] || [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" = yes ]; } \
     && systemd-run --user --quiet --collect --unit="$unit" -p TimeoutStopSec=20 \
          --setenv=PATH="$PATH" bash "$d/runner.sh" "$d" >/dev/null 2>"$d/launch"; then :
  elif command -v setsid >/dev/null 2>&1; then
    setsid bash "$d/runner.sh" "$d" </dev/null >/dev/null 2>&1 &
  else
    perl -MPOSIX -e 'fork and exit; setsid(); exec @ARGV' bash "$d/runner.sh" "$d" </dev/null >/dev/null 2>&1
  fi
  i=0; while [ ! -f "$d/runner" ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done
fi
report
"""

CANCEL = r"""
if mkdir -p "$root" && mkdir "$d" 2>/dev/null; then
  echo "cancelled - $(date +%s)" > "$d/result"   # a start still on its way finds this
else
  : > "$d/cancel"
  i=0; while [ ! -f "$d/result" ] && alive && [ $i -lt 100 ]; do sleep 0.2; i=$((i+1)); done
  if [ ! -f "$d/result" ]; then
    systemctl --user kill -s KILL "$unit" 2>/dev/null
    alive && kill -KILL "$(cat "$d/runner")" 2>/dev/null
    echo "cancelled - $(date +%s)" > "$d/result"
  fi
fi
report
"""

CHECK = r"""
out=$(mktemp); set -m; bash -c "$CHECK" > "$out" 2>&1 < /dev/null & c=$!; set +m
i=0; while kill -0 $c 2>/dev/null && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done
if kill -0 $c 2>/dev/null; then kill -KILL -- -$c 2>/dev/null; rc=timeout; else wait $c; rc=$?; fi
echo "check=$rc"; echo "said=$(head -c 300 "$out" | tr '\n' ' ')"; rm -f "$out"
"""


# ---------------------------------------------------------------- the CLI side

def duration(text) -> int:
    """Seconds in "90", "90s", "15m", "2h" or "1h30m"."""
    text = str(text).strip().lower()
    if text.isdigit():
        return int(text)
    if not re.fullmatch(r"(\d+d)?(\d+h)?(\d+m)?(\d+s)?", text) or not text:
        raise ValueError(f"{text!r} is not a duration, such as 90s, 15m, 2h or 1h30m")
    return sum(int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[u] for n, u in re.findall(r"(\d+)([dhms])", text))


def guard(command: str, cwd: str | None = None) -> None:
    """The check every shell command of a session passes, for one that will run
    later or elsewhere: the hook sees only `herald ...`. Raises with its reason."""
    spec = importlib.util.spec_from_file_location("herald_guard", config.ROOT / "tools" / "guard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    allowed, reason = module.decide({"tool_name": "Bash", "tool_input": {"command": command},
                                     "cwd": cwd if cwd and os.path.isdir(cwd) else os.getcwd()})
    if not allowed:
        raise ValueError(reason)


def suited(needs: str, ctx: dict, mem_gb=None, cores=None, gpu_gb=None) -> list[str]:
    """The machines that have all of "linux,gpu,xcode". A machine offers its os,
    `gpu` if it has a card, and what its `has` lists in devices.machines. This
    machine and one with `jobs: false` are for other things."""
    wanted = {n.strip().casefold() for n in needs.split(",") if n.strip()}
    if gpu_gb:
        wanted.add("gpu")
    offers = {}
    for name, spec in devices.machines().items():
        if spec.get("local") or spec.get("jobs") is False:
            continue
        cap = devices.capacity(name)
        offers[name] = {spec.get("os", "linux"), *(str(h).casefold() for h in spec.get("has") or ()), *(["gpu"] if cap.get("gpu_gb") else [])}
        if (mem_gb and cap.get("mem_gb", math.inf) < mem_gb) or (cores and cap.get("cpus", math.inf) < cores):
            del offers[name]
    found = [name for name, has in offers.items() if wanted <= has]
    if ctx.get("worker"):
        with db.session() as con:
            row = con.execute("SELECT job_machines FROM agent_jobs WHERE id=?", (ctx["worker"],)).fetchone()
        if row and row[0] is not None:
            found = [name for name in found if name in json.loads(row[0])]
    if not found:
        raise ValueError(f"No machine you may use has {', '.join(sorted(wanted)) or 'room for that'}. They offer: "
                         + "; ".join(f"{n}: {', '.join(sorted(h))}" for n, h in offers.items()))
    return found


def submit(machine: str, name: str, command: str, *, ctx: dict | None = None, cwd: str | None = None,
           limit: int | None = None, check: str | None = None, again: bool = False, free_for: int = 0,
           exclusive: bool = False, mem_gb: float | None = None, wake: str | None = None,
           gpu_gb: float | None = None, cores: float | None = None, about: int | None = None,
           any_order: bool = False, with_person: bool = False, once: bool = False,
           needs: str | None = None, priority: int = 0) -> dict:
    """Queue a command for a machine, or for the first free one of several
    ("a,b"). Returns the row. `wake` (what to do next, or "") continues this
    conversation or worker when the job has ended. `gpu_gb` is -1 for the whole
    card, 0 for none and None if nobody said."""
    private.refuse("a machine job")
    ctx = ctx or {}
    if ctx.get("readonly"):
        raise ValueError("A read-only worker cannot run jobs")
    places = (suited(needs or "", ctx, mem_gb, cores, gpu_gb) if machine == "any" else
              list(dict.fromkeys(m.strip() for m in machine.split(",") if m.strip())))
    if needs and machine != "any":
        raise ValueError("--needs goes with the machine `any`")
    for place in places or [machine]:
        if place not in devices.machines():
            raise ValueError(f"no machine called {place}; see `herald devices`")
    machine = places[0]
    local = any(devices.machines()[m].get("local") for m in places)
    if mem_gb is not None and (not math.isfinite(mem_gb) or mem_gb <= 0):
        raise ValueError("--mem needs a positive finite number of GB")
    if cores is not None and (not math.isfinite(cores) or cores <= 0):
        raise ValueError("--cores needs a positive number")
    if gpu_gb is not None and gpu_gb != -1 and (not math.isfinite(gpu_gb) or gpu_gb < 0):
        raise ValueError("--gpu needs a number of GB, or nothing for the whole card")
    if about is not None and about <= 0:
        raise ValueError("--about must be positive")
    if not command.strip() or not name.strip():
        raise ValueError("a job needs a name and a command")
    if (again or free_for) and not check:
        raise ValueError("--again and --free-for go with --stop-when")
    if limit is None:
        limit = int(float(config.get("devices.job_limit_hours", 4)) * 3600)
    if limit <= 0:
        raise ValueError("the time limit must be positive")
    if cwd is None and local and len(places) == 1:
        cwd = os.getcwd()
    guard(command, cwd if local else None)
    if check:
        guard(check)
    from . import waiting
    if wake is not None:
        waiting.owner(ctx)  # refuses before anything is queued
    row = dict(id=uuid.uuid4().hex[:8], machine=machine, name=name.strip(), command=command, cwd=cwd or "",
               limit_s=limit, check_cmd=check, again=int(again), free_for=int(free_for), exclusive=int(exclusive),
               machines=json.dumps(places) if len(places) > 1 else None, gpu_gb=gpu_gb, cores=cores, about_s=about,
               any_order=int(any_order), with_person=int(with_person), once=int(once),
               priority=priority, mem_gb=mem_gb, topic=ctx.get("topic"), holder=devices._holder(), created=time.time())
    with db.session() as con:
        if ctx.get("worker"):
            con.execute("BEGIN IMMEDIATE")
            for place in places:
                owner = worker_owner(con, ctx["worker"], place)
            row.update(topic=owner["topic"], task_id=owner["task_id"])
        row["about_s"] = about or jobqueue.learnt(con, row["name"])
        con.execute(f"INSERT INTO device_jobs ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                    tuple(row.values()))
    if wake is not None:
        waiting.add(ctx, "job", row["id"], then=wake or None)
    return get(row["id"])


def get(ident: str) -> dict:
    with db.session() as con:
        rows = con.execute("SELECT * FROM device_jobs WHERE id=? OR name=? ORDER BY id=? DESC, created DESC LIMIT 1",
                           (ident, ident, ident)).fetchall()
    if not rows:
        raise ValueError(f"no job {ident}; see `herald devices jobs --all`")
    return dict(rows[0])


def listing(machine: str | None = None, *, ended: int = 0) -> list[dict]:
    """Every job still to end, oldest first, after the last `ended` finished ones."""
    with db.session() as con:
        where, args = ("AND machine=?", (machine,)) if machine else ("", ())
        live = [r for r in map(dict, con.execute("SELECT * FROM device_jobs WHERE finished IS NULL ORDER BY created"))
                if machine is None or machine in jobqueue.candidates(r)]
        past = con.execute(f"SELECT * FROM device_jobs WHERE finished IS NOT NULL {where} "
                           "ORDER BY finished DESC LIMIT ?", (*args, ended)).fetchall()
    return [dict(r) for r in (*reversed(past), *live)]


def worker_owner(con, worker, machine):
    from . import agents
    owner = con.execute("""SELECT topic,task_id,job_machines,writable,policy FROM agent_jobs
        WHERE id=? AND state='running' AND suppressed=0""", (worker,)).fetchone()
    if not owner or not agents.unrestricted(owner) or (owner["job_machines"] is not None and machine not in json.loads(owner["job_machines"])):
        raise ValueError("This worker cannot manage queued jobs on that machine")
    return owner


def cancel(ident: str, *, ctx=None) -> dict:
    """A waiting job ends here. A running one is stopped on its machine by the
    daemon, as soon as that machine answers."""
    private.refuse("a machine job")
    job = get(ident)
    with db.session() as con:
        if ctx and ctx.get("worker"):
            con.execute("BEGIN IMMEDIATE")
            owner = worker_owner(con, ctx["worker"], job["machine"])
            if not job["task_id"] or owner["task_id"] != job["task_id"]:
                raise ValueError("Workers can cancel only their own assignment's jobs")
        con.execute("UPDATE device_jobs SET state='cancelled',finished=?,note=NULL WHERE id=? AND state='queued'",
                    (time.time(), job["id"]))
        con.execute("UPDATE device_jobs SET state='cancelling',yielded=NULL,next_at=0 WHERE id=? AND state IN (?,?,?)",
                    (job["id"], *ACTIVE))
    return get(job["id"])


def fetch_log(job: dict, lines: int) -> str | None:
    """The end of the log as it is on the machine now; None if it cannot be read."""
    if not job["attempt"]:
        return None
    answer = devices.run(job["machine"], _script(job, "report", BYTES=max(2000, lines * 200)), timeout=20)
    if not answer["reached"]:
        return None
    return "\n".join(_read(answer["out"])["tail"].splitlines()[-lines:])


# ---------------------------------------------------------------- the daemon side

def _script(job: dict, body: str, **extra) -> str:
    values = {"JOB": f"{job['id']}-{job['attempt']}", "BYTES": TAIL_BYTES, **extra}
    return "\n".join(f"{k}={shlex.quote(str(v))}" for k, v in values.items()) + COMMON + body


def _read(out: str) -> dict:
    head, _, tail = out.partition("\ntail=\n")
    found = dict(line.split("=", 1) for line in head.splitlines() if "=" in line)
    found["tail"] = tail
    return found


def _set(job: dict, **values) -> bool:
    """Write to a job that has not ended. False if it had, or was cancelled meanwhile."""
    guard_state = values.pop("_from", None)
    with db.session() as con:
        done = con.execute(f"UPDATE device_jobs SET {','.join(k + '=?' for k in values)} WHERE id=? AND finished IS NULL"
                           + (" AND state=?" if guard_state else ""),
                           (*values.values(), job["id"], *([guard_state] if guard_state else []))).rowcount
    if done:
        job.update(values)
    return bool(done)


def _holder(job: dict) -> str:
    return "job-" + job["id"]


def _end(job: dict, state: str, found: dict, *, code=None, note=None, at: float | None = None) -> None:
    now = time.time()
    if state == "cancelled" and job["state"] == "cancelling" and get(job["id"])["yielded"]:
        if not job["once"]:
            _again(job, found, "stopped for a person at the machine; runs again from its start")
            return
        state, note = "stopped", "a person needed the machine, and it was not to run twice"
    if _set(job, state=state, exit_code=code, finished=at or now, note=note, tail=found.get("tail", ""),
            log=found.get("log") or job["log"]):
        devices.release_holder(_holder(job))
        ended.set()


def _again(job: dict, found: dict, note: str, pause: float = 0) -> None:
    """Back into the queue, with the age it had."""
    _set(job, state="queued", started=None, free_since=None, yielded=None, mem_free=None,
         next_at=time.time() + pause, tail=found.get("tail", ""), log=found.get("log") or job["log"], note=note)
    devices.release_holder(_holder(job))


def _away(job: dict, why: str) -> None:
    """The machine did not answer. The job stays exactly what it was."""
    since = job["away_since"] or time.time()
    _set(job, away_since=since, next_at=time.time() + min(120, max(15, (time.time() - since) / 4)),
         note=f"{job['machine']} is not answering: {why}")


def _absorb(job: dict, found: dict, note: str | None = None, *, held: bool = False) -> None:
    """What the machine says about the job it was given."""
    now = time.time()
    # Both ends are measured on the machine's clock and placed on this one.
    local = lambda epoch: now - max(0, int(found["now"]) - int(epoch))  # noqa: E731
    started = local(found["started"]) if found.get("started") else job["started"]
    if started and (not job["started"] or "result" in found):  # one answer, so one clock, for how long it took
        _set(job, started=started)
    if "result" in found:
        why, code, at = found["result"].split()
        at = local(at)
        if why == "exit":
            _end(job, "done" if code == "0" else "failed", found, code=int(code), at=at)
        elif why == "needed" and job["again"] and job["state"] != "cancelling":
            _again(job, found, "stopped because the machine was needed; runs again from its start", 15)
        elif why == "needed":
            _end(job, "stopped", found, note="the machine was needed", at=at)
        elif why == "check-broken":
            _end(job, "failed", found, note=f"the --stop-when command does not work: {found.get('check', '')}", at=at)
        elif why == "timeout":
            _end(job, "timeout", found, note=f"stopped at its limit of {span(job['limit_s'])}", at=at)
        elif why == "cancelled":
            _end(job, "cancelled", found, at=at)
        else:
            _end(job, "lost", found, note="the machine ended it, at a shutdown or by hand", at=at)
    elif "gone" in found or "missing" in found or ("alive" not in found and now - job["launched"] > STARTING_GRACE):
        _end(job, "lost", found, note="its runner is gone and left no result: the machine restarted, or it was killed")
    else:
        # The claim says what is true, so it is renewed for as long as it is.
        devices.hold(job["machine"], job["name"], _holder(job), job["limit_s"] / 3600 + 0.5,
                     exclusive=bool(job["exclusive"]), mem_gb=job["mem_gb"])
        pause = 2 if devices.machines().get(job["machine"], {}).get("local") else float(
            config.get("devices.job_poll_seconds", 10))
        if held or job["state"] == "starting":
            pause = 0  # the next look stays there, so it can begin at once
        _set(job, _from="starting", state="running")
        _set(job, away_since=None, note=note, next_at=now + pause, tail=found["tail"], log=found["log"])


def _check_free(job: dict, machine: str) -> bool:
    """Whether a waiting job may begin under its stop rule."""
    answer = devices.run(machine, f"CHECK={shlex.quote(job['check_cmd'])}\n" + CHECK, timeout=25)
    now = time.time()
    if not answer["reached"]:
        if job["machines"]:
            _hold_off(job, machine, f"not answering: {answer['error']}", 30)
        else:
            _away(job, answer["error"])
        return False
    found = _read(answer["out"])
    code = found.get("check")
    if code == "0":
        _set(job, free_since=None, broken=0, away_since=None)
        _hold_off(job, machine, "waiting: the machine is needed", 15)
        return False
    if code != "1":
        job["broken"] = (job["broken"] or 0) + 1
        why = f"the --stop-when command does not work: exit {code}: {found.get('said', '')}"
        if job["broken"] >= BROKEN:
            _end(job, "failed", {}, note=why)
        else:
            _set(job, broken=job["broken"], next_at=now + 5, note=why)
        return False
    since = job["free_since"] or now
    _set(job, free_since=since, broken=0, away_since=None)
    if now - since < job["free_for"]:
        _set(job, next_at=now + 10, note=f"waiting until the machine has been free for {span(job['free_for'])}")
        return False
    return True


def stopping() -> set[str]:
    """Jobs to be stopped, which must not wait behind a look held on them."""
    with db.session() as con:
        return {r[0] for r in con.execute("SELECT id FROM device_jobs WHERE finished IS NULL AND state='cancelling'")}


def due() -> list[str]:
    """The jobs on a machine that are to be looked at now."""
    with db.session() as con:
        return [r[0] for r in con.execute("SELECT id FROM device_jobs WHERE finished IS NULL AND state IN (?,?,?) "
                                          "AND coalesce(next_at,0)<=?", (*ACTIVE, time.time()))]


def waiting_machines() -> list[str]:
    """The machines some queued job could run on."""
    with db.session() as con:
        rows = con.execute("SELECT DISTINCT state,machine,machines FROM device_jobs WHERE state='queued'").fetchall()
    return sorted({m for r in rows for m in jobqueue.candidates(dict(r))})


def tidy() -> None:
    """Drop the claims of jobs that have ended, whatever interrupted their end."""
    held = {c["by"] for c in devices.leases() if c["by"].startswith("job-")}
    if held:
        with db.session() as con:
            over = [h for h in held if con.execute("SELECT 1 FROM device_jobs WHERE id=? AND finished IS NOT NULL",
                                                   (h[4:],)).fetchone()]
        if over:
            devices.release_holder(*over)


def _tell(job: dict, person: dict, text: str) -> None:
    devices.alert_session(job["holder"] or "", f"person:{person['id']}:{job['id']}",
                          f"[Herald device alert] A person has {job['machine']} now ({person['what']}). Your job "
                          f"{job['name']} ({job['id']}) {text} You need not do anything.")


def follow(ident: str, *, hold: bool = False) -> None:
    """One look at one job that is on its machine. With `hold` the look stays
    there until the job ends, for as long as the next look would have taken."""
    job = get(ident)
    now = time.time()
    if job["state"] not in ACTIVE or (job["next_at"] or 0) > now or job["machine"] not in devices.machines():
        return
    machine, note, pause = job["machine"], None, ""
    person = None if job["with_person"] else devices.person_at(machine)
    if person and job["state"] != "cancelling":
        if jobqueue.card(job, devices.capacity(machine)):
            if not _set(job, _from=job["state"], state="cancelling", yielded=1):
                return
            _tell(job, person, "was stopped, as it uses the graphics card. " + (
                "It was submitted with --once and will not run again." if job["once"]
                else "It runs again from its start afterwards."))
        else:
            pause, note = "1", f"paused, a person has the machine: {person['what']}"
            _tell(job, person, "is paused and goes on afterwards.")
    if job["state"] == "cancelling":
        body, extra = CANCEL, {}
    elif job["state"] == "starting":
        body, extra = START, dict(RUNNER=RUNNER, COMMAND=job["command"], CWD=job["cwd"], LIMIT=job["limit_s"],
                                  CHECK=job["check_cmd"] or "", KEEP=KEEP_DAYS,
                                  LOCAL="1" if devices.machines()[machine].get("local") else "")
    else:
        # A held look is an open connection, and a machine takes only so many.
        beside = sum(r["state"] in ACTIVE and r["machine"] == machine for r in listing(machine))
        stay = min(20, int(float(config.get("devices.job_poll_seconds", 10)))) if hold and not pause and beside <= HELD else 0
        body, extra = LOOK, {"PAUSE": pause, "HOLD": stay}
    answer = devices.run(machine, _script(job, body, **extra), timeout=45)
    if not answer["reached"]:
        return _away(job, answer["error"])
    found = _read(answer["out"])
    if "now" not in found:
        return _away(job, "the answer was cut off")
    if job["state"] == "starting":
        job["launched"] = now
    elif job["state"] == "running":
        # Somebody may have stopped it, or sent it back to the queue, during a held look.
        latest = get(ident)
        if (latest["state"], latest["attempt"]) != (job["state"], job["attempt"]):
            return
    _absorb(job, found, note, held=bool(extra.get("HOLD")))


#: Machines of pooled jobs that did not answer or had no room, until when. Such
#: a job must not wait for one of them while another is free.
_quiet: dict[str, float] = {}


def _hold_off(job: dict, machine: str, note: str, seconds: float) -> None:
    if job["machines"]:
        _quiet[machine] = time.time() + seconds
        _set(job, _from="queued", note=f"{machine}: {note}")
    else:
        _set(job, _from="queued", next_at=time.time() + seconds, note=note)


def _never(job: dict, machine: str, note: str) -> None:
    """This machine can never run it."""
    left = [m for m in jobqueue.candidates(job) if m != machine]
    if left and job["machines"]:
        _set(job, _from="queued", machines=json.dumps(left), machine=left[0])
    else:
        _end(job, "failed", {}, note=note)


def _room(job: dict, machine: str, sample: dict, others: bool) -> bool:
    """Whether what was just measured leaves room for it."""
    cap, free, said = devices.capacity(machine), sample.get("mem_free"), job["mem_gb"]
    need = jobqueue.memory(job)
    if said is not None:
        if free is None:
            _never(job, machine, "cannot verify available memory")
            return False
        if cap["mem_gb"] < said:
            _never(job, machine, f"requested memory exceeds {cap['mem_gb']:.1f} GB installed")
            return False
    # A job that named no need, and is alone, is not refused for a guess.
    if free is not None and free < need and (said is not None or others):
        _hold_off(job, machine, f"waiting for {need:g} GB, {free:.1f} GB available", 15)
        return False
    card = jobqueue.card(job, cap)
    if not math.isinf(card) and card and cap.get("gpu_gb"):
        if card > cap["gpu_gb"]:
            _never(job, machine, f"requested card memory exceeds {cap['gpu_gb']:.1f} GB")
            return False
        if sample.get("gpu_free", card) < card:
            _hold_off(job, machine, f"waiting for {card:g} GB of the graphics card, {sample['gpu_free']:.1f} GB available", 15)
            return False
    return True


def admit(machine: str) -> None:
    """Start every waiting job this machine has room for. One caller per machine
    at a time; two machines may want the same pooled job, and one of them gets it."""
    if machine not in devices.machines():
        for job in listing(machine):
            if job["state"] == "queued":
                _never(job, machine, f"{machine} is no longer in devices.machines")
        return
    if _quiet.get(machine, 0) > time.time():
        return
    rows = listing(machine)
    # A crash between a claim and its start leaves the claim of a queued job.
    devices.release_holder(*(_holder(r) for r in rows if r["state"] == "queued"), machine=machine)
    sample, tried = None, set()
    while True:
        rows = listing(machine)
        order = jobqueue.plan(machine, rows, devices.leases(), devices.capacity(machine))
        job = next((j for j, wait in order if wait is None and j["id"] not in tried
                    and (j["next_at"] or 0) <= time.time()), None)
        if job is None:
            return
        if sample is None:
            sample = devices.room(machine)
            if not sample["reachable"]:
                why = sample.get("error", "it could not be measured")
                return _hold_off(job, machine, f"not answering: {why}", 30) if job["machines"] else _away(job, why)
            continue  # what it has may just have been learnt
        tried.add(job["id"])
        if job["check_cmd"] and not _check_free(job, machine):
            continue
        if not _room(job, machine, sample, any(r["state"] in ACTIVE and r["machine"] == machine for r in rows)):
            continue
        lease, conflicts = devices.claim(machine, job["name"], hours=job["limit_s"] / 3600 + 0.5,
                                         exclusive=bool(job["exclusive"]), mem_gb=job["mem_gb"], by=_holder(job),
                                         with_person=bool(job["with_person"]))
        if not lease:
            _hold_off(job, machine, "waiting behind a claim: " + "; ".join(c["what"] for c in conflicts)[:200], 2)
            continue
        # Saved before anything is sent: after a crash here the same start is sent again.
        if not _set(job, _from="queued", state="starting", machine=machine, attempt=job["attempt"] + 1,
                    launched=time.time(), next_at=0, note=None, mem_free=sample.get("mem_free")):
            devices.release(lease["id"])


def step(machine: str) -> None:
    """One look at a machine and all it runs, in this thread."""
    def look():
        for ident in due():
            if get(ident)["machine"] == machine:
                follow(ident)
    look()
    admit(machine)
    look()


def give_to_person(machine: str, what: str, hours: float, keep=(), wait: float = 45) -> list[str]:
    """Clear a machine for a person. Returns what became of its jobs."""
    private.refuse("a machine claim")
    if scope().get("readonly"):
        raise ValueError("A read-only worker cannot clear a machine")
    if machine not in devices.machines():
        raise ValueError(f"no machine called {machine}; see `herald devices`")
    if not math.isfinite(hours) or hours <= 0:
        raise ValueError("--for must be positive")
    keep = [get(k)["id"] for k in keep]
    with db.session() as con:
        con.executemany("UPDATE device_jobs SET with_person=1 WHERE id=?", [(k,) for k in keep])
    lease = devices.person(machine, what, hours)
    for c in devices.leases():
        if c["machine"] == machine and not c.get("person") and not c["by"].startswith("job-") and c["by"] != lease["by"]:
            devices.alert_session(c["by"], f"person:{lease['id']}", f"[Herald device alert] A person has {machine} now "
                                  f"({what}). You claimed it for: {c['what']}. Stop or pause what you run there until "
                                  "`herald devices` no longer shows them.")
    with db.session() as con:
        con.execute("UPDATE device_jobs SET next_at=0 WHERE machine=? AND state IN (?,?,?)", (machine, *ACTIVE))
    end = time.time() + wait
    while True:
        mine = [r for r in listing(machine) if r["state"] in ACTIVE and r["machine"] == machine]
        late = [r for r in mine if not r["with_person"] and not (r["note"] or "").startswith("paused")]
        if not late or time.time() >= end:
            return [("STILL THERE  " if r in late else "") + line(r) for r in mine]
        time.sleep(0.5)


def person_left(machine: str) -> bool:
    private.refuse("a machine claim")
    if scope().get("readonly"):
        raise ValueError("A read-only worker cannot release a machine")
    lease = devices.person_at(machine)
    if lease:
        devices.release(lease["id"])
        with db.session() as con:
            con.execute("UPDATE device_jobs SET next_at=0 WHERE machine=? AND finished IS NULL AND note LIKE '%person%'", (machine,))
    return bool(lease)


# ---------------------------------------------------------------- display

def span(seconds) -> str:
    s = int(seconds or 0)
    if s < 60:
        return f"{s}s"
    return f"{s // 60}m{s % 60:02d}s" if s < 3600 else f"{s // 3600}h{s % 3600 // 60:02d}m"


def reasons(rows: list[dict]) -> dict[str, str]:
    """Why each waiting job waits, and for about how long."""
    said: dict[str, list[str]] = {}
    held, now = devices.leases(), time.time()
    for machine in sorted({m for r in rows if r["state"] == "queued" for m in jobqueue.candidates(r)}):
        for job, wait in jobqueue.plan(machine, listing(machine), held, devices.capacity(machine), now):
            text = wait.reason if wait else "starting"
            if wait and wait.until is not None:
                left = wait.until - now
                text += f"; about {span(left)}" if left >= 1 else "; should end any moment"
            said.setdefault(job["id"], []).append((f"{machine}: " if job["machines"] else "") + text)
    return {ident: " | ".join(texts) for ident, texts in said.items()}


def described(rows: list[dict]) -> list[str]:
    why = reasons(rows)
    return [line(r, why.get(r["id"])) for r in rows]


def totals(days: int, now: float | None = None) -> list[str]:
    """Hours waited and run, by the day a job was submitted, newest last."""
    now = now or time.time()
    with db.session() as con:
        rows = con.execute("SELECT machine,created,started,finished FROM device_jobs WHERE created>=?",
                           (now - (days + 1) * 86400,)).fetchall()
    zone, found = config.tz(), {}
    today = dt.datetime.fromtimestamp(now, zone).date()
    for r in rows:
        day = dt.datetime.fromtimestamp(r["created"], zone).date()
        if (today - day).days < days:
            end = r["finished"] or now
            sums = found.setdefault((day, r["machine"]), [0, 0.0, 0.0])
            sums[0] += 1
            sums[1] += max(0, (r["started"] or end) - r["created"])
            sums[2] += max(0, end - r["started"]) if r["started"] else 0
    return [f"{'today' if day == today else f'{day:%a %d %b}'}  {machine}: {n} job{'s' if n != 1 else ''}, "
            f"waited {span(waited)}, ran {span(ran)}" for (day, machine), (n, waited, ran) in sorted(found.items())]


def needs(job: dict) -> str:
    gpu = job["gpu_gb"]
    return ", ".join(filter(None, (
        f"{job['mem_gb']:g} GB" if job["mem_gb"] else None, f"{job['cores']:g} cores" if job["cores"] else None,
        None if gpu is None else "no graphics card" if gpu == 0 else "the whole graphics card" if gpu < 0
        else f"{gpu:g} GB of the graphics card", "alone" if job["exclusive"] else None,
        {1: "high priority", -1: "low priority"}.get(job.get("priority") or 0),
        f"about {span(job['about_s'])}" if job["about_s"] else None))) or "nothing said"


def line(job: dict, why: str | None = None) -> str:
    end = job["finished"] or time.time()
    took = f", {span(end - job['started'])}" if job["started"] else ""
    code = f", exit {job['exit_code']}" if job["exit_code"] is not None else ""
    why = why or job["note"]
    note = f". {why}" if why else ""
    if job["state"] == "queued":
        took = f" for {span(time.time() - job['created'])}"
    return f"{job['id']}  {' or '.join(jobqueue.candidates(job))}  {job['name']}: {job['state']}{code}{took}{note}"


def show(job: dict, lines: int = 30) -> str:
    out = [*described([job]), "needs: " + needs(job), "command: " + job["command"], f"limit {span(job['limit_s'])}"
           + (f", stops when `{job['check_cmd']}`" if job["check_cmd"] else "")
           + (", then runs again" if job["again"] else "")]
    if job["log"]:
        out.append(f"log on {job['machine']}: {job['log']}")
    live = None if job["finished"] and job["tail"] is not None and lines <= 30 else fetch_log(job, lines)
    text = live if live is not None else "\n".join((job["tail"] or "").splitlines()[-lines:])
    if live is None and not job["finished"] and job["attempt"]:
        out.append("The machine is not answering; this is the last saved end of the log.")
    return "\n".join(out) + ("\n--- end of the log\n" + text if text else "")


def scope() -> dict:
    """Who is asking: the managed parent or worker this process runs in, or nobody."""
    try:
        return json.loads(os.environ.get("HERALD_AGENT_SCOPE") or "{}")
    except ValueError:
        return {}


def register(dv_sub) -> None:
    """The job operations of `herald devices`."""
    s = dv_sub.add_parser("submit", help="queue a command that ends on a machine; it runs there on its own",
        description="Queue a command that ends. It starts beside other jobs as soon as memory, cores and the "
        "graphics card have room, short jobs first, so say what it needs. Jobs of one session keep their order unless "
        "--any-order. It runs detached from this session and holds a claim only while it runs. Needs the surfaces daemon. "
        "The command passes the same guard as any other.")
    s.add_argument("machine", help="where; several as a,b take the first with room, and any takes the first that has what --needs says")
    s.add_argument("--needs", metavar="LIST", help="with any: linux, macos, gpu, or a tool that devices.machines lists under has")
    s.add_argument("--priority", choices=("high", "normal", "low"), default="normal", help="high if other work waits for this one: "
                   "it goes first. low for what can wait")
    s.add_argument("name", help="what it is, in a few words")
    s.add_argument("command", nargs="?", help="one shell command line, quoted; or use --file")
    s.add_argument("--file", help="a local bash script to run there instead")
    s.add_argument("--cwd", help="directory on that machine (default: here for this machine, home elsewhere)")
    s.add_argument("--limit", help="stop it after this long, e.g. 45m or 6h (default devices.job_limit_hours)")
    s.add_argument("--exclusive", action="store_true", help="run alone: wait for every job and shared claim, and keep others off. "
                   "Only for measuring time or a person's use")
    s.add_argument("--mem", type=float, help="GB of memory it needs at most (default devices.job_mem_gb)")
    s.add_argument("--cores", type=float, help="processor cores it keeps busy (default devices.job_cores)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--gpu", type=float, nargs="?", const=-1.0, metavar="GB", help="it uses the graphics card: this much of its "
                   "memory, or all of it. Assumed on a machine with a card unless --no-gpu")
    g.add_argument("--no-gpu", action="store_true", help="it does not touch the graphics card, so it runs beside work that does")
    s.add_argument("--about", metavar="TIME", help="how long it should take, e.g. 1m (default: learnt from earlier jobs of this name)")
    s.add_argument("--any-order", action="store_true", help="it does not depend on this session's earlier jobs and may run beside them")
    s.add_argument("--with-person", action="store_true", help="part of what the person at the machine is doing: it runs during `herald devices person`")
    s.add_argument("--once", action="store_true", help="never start it a second time after it was stopped for a person")
    s.add_argument("--stop-when", dest="check", metavar="COMMAND", help="checked on that machine every second or two: exit 0 means the "
                   "machine is needed now, so the job stops or does not begin; 1 means free; anything else is a broken check")
    s.add_argument("--again", action="store_true", help="after --stop-when stopped it, run it again from its start later")
    s.add_argument("--free-for", metavar="TIME", default="0", help="begin only after --stop-when has said free for this long")
    s.add_argument("--wake", nargs="?", const="", metavar="NEXT", help="when it ends, continue this conversation or worker, with its "
                   "exit code and the end of its log, and NEXT as your own note on what to do then")
    j = dv_sub.add_parser("jobs", help="jobs waiting and running, and the last few that ended")
    j.add_argument("machine", nargs="?")
    j.add_argument("--all", action="store_true", help="the last 50 that ended instead of 5")
    j.add_argument("--days", type=int, default=1, help="sums of waiting and running for this many days (default 1)")
    j.add_argument("--json", action="store_true")
    h = dv_sub.add_parser("person", help="someone is using the machine now, such as in a headset: clear it for them",
        description="Holds the machine for a person at once. Running jobs that use the graphics card stop and run again "
        "afterwards; the others pause. Their sessions are told. Ends with --done or after --for.")
    h.add_argument("machine")
    h.add_argument("what", nargs="?", default="in use by a person", help="what they are doing")
    h.add_argument("--for", dest="hours", default="3h", metavar="TIME", help="at most this long (default 3h)")
    h.add_argument("--keep", action="append", default=[], metavar="JOB", help="a job they are using, which runs on (repeatable)")
    h.add_argument("--done", action="store_true", help="they have finished: everything goes on")
    o = dv_sub.add_parser("job", help="one job, with the end of its log")
    o.add_argument("ident", help="its id, or its name for the newest with that name")
    o.add_argument("--lines", type=int, default=30)
    c = dv_sub.add_parser("cancel", help="drop a waiting job, or stop a running one with everything it started")
    c.add_argument("ident")


def command(args) -> int:
    if args.op == "person":
        if args.done:
            print(f"{args.machine} is free again; its jobs go on" if person_left(args.machine) else f"nobody had {args.machine}")
            return 0
        rows = give_to_person(args.machine, args.what, duration(args.hours) / 3600, args.keep)
        print("\n".join([f"{args.machine} is held: {args.what}. End it with `herald devices person {args.machine} --done`.", *rows]))
        return 1 if any(r.startswith("STILL THERE") for r in rows) else 0
    if args.op == "submit":
        if bool(args.command) == bool(args.file):
            raise ValueError("give one quoted command line, or --file")
        text = args.command or pathlib.Path(args.file).read_text()
        job = submit(args.machine, args.name, text, ctx=scope(), cwd=args.cwd,
                     limit=duration(args.limit) if args.limit else None, check=args.check, again=args.again,
                     free_for=duration(args.free_for), exclusive=args.exclusive, mem_gb=args.mem, wake=args.wake,
                     gpu_gb=0.0 if args.no_gpu else args.gpu, cores=args.cores, any_order=args.any_order,
                     about=duration(args.about) if args.about else None, with_person=args.with_person, once=args.once,
                     needs=args.needs, priority={"high": 1, "normal": 0, "low": -1}[args.priority])
        why = reasons([job]).get(job["id"], "starting")
        guess = job["gpu_gb"] is None and any(devices.capacity(m).get("gpu_gb") for m in jobqueue.candidates(job))
        print(f"queued {job['id']} on {' or '.join(jobqueue.candidates(job))}"
              + (f", {why}" if why != "starting" else "")
              + f". See `herald devices job {job['id']}`."
              + (" It wakes you when it ends; do not poll it." if args.wake is not None else "")
              + (" It counts as using the whole graphics card; say --no-gpu or --gpu GB if it does not." if guess else ""))
        return 0
    if args.op == "jobs":
        rows = listing(args.machine, ended=50 if args.all else 5)
        if args.json:
            why = reasons(rows)
            print(json.dumps([{**r, "waits_for": why.get(r["id"])} for r in rows], indent=1))
        else:
            sums = [t for t in totals(max(1, args.days)) if not args.machine or f"  {args.machine}:" in t]
            print("\n".join(described(rows) + sums) or "no jobs")
        return 0
    if args.op == "job":
        print(show(get(args.ident), args.lines))
        return 0
    job = cancel(args.ident, ctx=scope())
    print(line(job))
    return 0
