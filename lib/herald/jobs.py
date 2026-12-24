"""Jobs on a machine: commands that end, run one after another.

A claim (devices.py) is for continuous use: a session says it is on a machine
and lets go when it is done. A task that ends needs more. On the night of
24 December 2026 workers built locks, a queue and a stop rule of their own in
shell scripts on one GPU machine, and sat in model turns to wait for each
other. A job is that, once, for every machine in `devices.machines`:

- It waits behind the machine's exclusive claims and every earlier job there,
  and holds a claim of its own only while it runs.
- It runs on the machine, detached, under a runner (`RUNNER`) that enforces the
  time limit and the stop rule itself. The end of a turn, a dropped connection
  and a restart of the surfaces daemon change nothing about it.
- Its log stays on the machine. The end of it, the exit code and the duration
  are stored here when it ends.
- A machine that does not answer is waited for. Nothing is concluded from
  silence: a job ends only when the machine itself says how.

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

import importlib.util
import json
import math
import os
import pathlib
import re
import shlex
import time
import uuid

from . import config, db, devices, private

ENDED = ("done", "failed", "timeout", "cancelled", "stopped", "lost")
ACTIVE = ("starting", "running", "cancelling")
BROKEN = 3             # broken answers of a check in a row before it counts
STARTING_GRACE = 30    # seconds a started job may take to show its runner
KEEP_DAYS = 30         # a finished job's directory stays this long on its machine
TAIL_BYTES = 4000

#: Runs on the job's machine, in bash 3.2 (macOS) as well. `$1` is the job's
#: directory. Its last act is always `result`: "<why> <exit code> <epoch>".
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
stop_all() {
  [ -n "$job" ] || return
  # Listed first: once a parent is gone its children are nobody's.
  all=$(tree "$job")
  kill -TERM -- "-$job" 2>/dev/null; kill -TERM $all 2>/dev/null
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
SECONDS=0
set -m
( cd "${cwd:-$HOME}" && exec bash "$d/command" ) >> log 2>&1 < /dev/null &
job=$!
set +m
while kill -0 $job 2>/dev/null; do
  [ -f cancel ] && { stop_all; finish cancelled -; }
  [ $SECONDS -ge "$limit" ] && { stop_all; finish timeout -; }
  [ -f check ] && needed && { stop_all; finish needed -; }
  sleep 1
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


def submit(machine: str, name: str, command: str, *, ctx: dict | None = None, cwd: str | None = None,
           limit: int | None = None, check: str | None = None, again: bool = False, free_for: int = 0,
           exclusive: bool = False, mem_gb: float | None = None, wake: str | None = None) -> dict:
    """Queue a command for a machine. Returns the row. `wake` (what to do next,
    or "") continues this conversation or worker when the job has ended."""
    private.refuse("a machine job")
    ctx = ctx or {}
    if ctx.get("readonly"):
        raise ValueError("A read-only worker cannot run jobs")
    spec = devices.machines().get(machine)
    if spec is None:
        raise ValueError(f"no machine called {machine}; see `herald devices`")
    if mem_gb is not None and (not math.isfinite(mem_gb) or mem_gb <= 0):
        raise ValueError("--mem needs a positive finite number of GB")
    if not command.strip() or not name.strip():
        raise ValueError("a job needs a name and a command")
    if (again or free_for) and not check:
        raise ValueError("--again and --free-for go with --stop-when")
    if limit is None:
        limit = int(float(config.get("devices.job_limit_hours", 4)) * 3600)
    if limit <= 0:
        raise ValueError("the time limit must be positive")
    if cwd is None and spec.get("local"):
        cwd = os.getcwd()
    guard(command, cwd if spec.get("local") else None)
    if check:
        guard(check)
    from . import waiting
    if wake is not None:
        waiting.owner(ctx)  # refuses before anything is queued
    row = dict(id=uuid.uuid4().hex[:8], machine=machine, name=name.strip(), command=command, cwd=cwd or "",
               limit_s=limit, check_cmd=check, again=int(again), free_for=int(free_for), exclusive=int(exclusive),
               mem_gb=mem_gb, topic=ctx.get("topic"), holder=devices._holder(), created=time.time())
    with db.session() as con:
        if ctx.get("worker"):
            con.execute("BEGIN IMMEDIATE")
            owner = worker_owner(con, ctx["worker"], machine)
            row.update(topic=owner["topic"], task_id=owner["task_id"])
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
        live = con.execute(f"SELECT * FROM device_jobs WHERE finished IS NULL {where} ORDER BY created", args).fetchall()
        past = con.execute(f"SELECT * FROM device_jobs WHERE finished IS NOT NULL {where} "
                           "ORDER BY finished DESC LIMIT ?", (*args, ended)).fetchall()
    return [dict(r) for r in (*reversed(past), *live)]


def worker_owner(con, worker, machine):
    owner = con.execute("""SELECT topic,task_id,job_machines FROM agent_jobs
        WHERE id=? AND writable=1 AND state='running' AND suppressed=0""", (worker,)).fetchone()
    if not owner or (owner["job_machines"] is not None and machine not in json.loads(owner["job_machines"])):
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
        con.execute("UPDATE device_jobs SET state='cancelling',next_at=0 WHERE id=? AND state IN ('starting','running')",
                    (job["id"],))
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
    if _set(job, state=state, exit_code=code, finished=at or now, note=note, tail=found.get("tail", ""),
            log=found.get("log") or job["log"]):
        devices.release_holder(_holder(job))


def _away(job: dict, why: str) -> None:
    """The machine did not answer. The job stays exactly what it was."""
    since = job["away_since"] or time.time()
    _set(job, away_since=since, next_at=time.time() + min(120, max(15, (time.time() - since) / 4)),
         note=f"{job['machine']} is not answering: {why}")


def _absorb(job: dict, found: dict) -> None:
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
            _set(job, state="queued", started=None, free_since=None, next_at=now + 15, tail=found["tail"],
                 log=found["log"], note="stopped because the machine was needed; runs again from its start")
            devices.release_holder(_holder(job))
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
        _set(job, _from="starting", state="running")
        _set(job, away_since=None, note=None, next_at=now + pause, tail=found["tail"], log=found["log"])


def _check_free(job: dict) -> bool:
    """Whether a waiting job may begin under its stop rule."""
    answer = devices.run(job["machine"], f"CHECK={shlex.quote(job['check_cmd'])}\n" + CHECK, timeout=25)
    now = time.time()
    if not answer["reached"]:
        _away(job, answer["error"])
        return False
    found = _read(answer["out"])
    code = found.get("check")
    if code == "0":
        _set(job, free_since=None, broken=0, away_since=None, next_at=now + 15, note="waiting: the machine is needed")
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


def step(machine: str) -> None:
    """One look at one machine: follow the job that is there, or begin the next."""
    rows = listing(machine)
    now = time.time()
    # Another job's process may still be there while this one is being stopped,
    # so everything that is not merely waiting comes first.
    job = next((r for r in rows if r["state"] in ACTIVE), None) or (rows[0] if rows else None)
    if job is None or (job["next_at"] or 0) > now:
        return
    if machine not in devices.machines():
        if job["state"] == "queued":
            _end(job, "failed", {}, note=f"{machine} is no longer in devices.machines")
        return
    if job["state"] == "queued":
        if job["check_cmd"] and not _check_free(job):
            return
        if job["mem_gb"] is not None:
            sample = devices.probe(machine, devices.machines()[machine])
            if not sample["reachable"]:
                return _away(job, sample.get("error", "memory probe failed"))
            try:
                total = int(sample["mem_total_mb"]) / 1024
                free = total - int(sample["mem_used_mb"]) / 1024
            except (KeyError, TypeError, ValueError):
                _end(job, "failed", {}, note="cannot verify available memory")
                return
            if total < job["mem_gb"]:
                _end(job, "failed", {}, note=f"requested memory exceeds {total:.1f} GB installed")
                return
            if free < job["mem_gb"]:
                _set(job, next_at=now + 15, note=f"waiting for {job['mem_gb']:g} GB, {free:.1f} GB available")
                return
        lease, conflicts = devices.claim(machine, job["name"], hours=job["limit_s"] / 3600 + 0.5,
                                         exclusive=bool(job["exclusive"]), mem_gb=job["mem_gb"], by=_holder(job))
        if not lease:
            _set(job, next_at=now + 5, note="waiting behind a claim: " + "; ".join(c["what"] for c in conflicts)[:200])
            return
        # Saved before anything is sent: after a crash here the same start is sent again.
        if not _set(job, _from="queued", state="starting", attempt=job["attempt"] + 1, launched=now, note=None):
            devices.release(lease["id"])
            return
    if job["state"] == "cancelling":
        body, extra = CANCEL, {}
    elif job["state"] == "starting":
        body, extra = START, dict(RUNNER=RUNNER, COMMAND=job["command"], CWD=job["cwd"], LIMIT=job["limit_s"],
                                  CHECK=job["check_cmd"] or "", KEEP=KEEP_DAYS,
                                  LOCAL="1" if devices.machines()[machine].get("local") else "")
    else:
        body, extra = "report", {}
    answer = devices.run(machine, _script(job, body, **extra), timeout=45)
    if not answer["reached"]:
        return _away(job, answer["error"])
    found = _read(answer["out"])
    if "now" not in found:
        return _away(job, "the answer was cut off")
    if job["state"] == "starting":
        job["launched"] = now
    _absorb(job, found)


def waiting_machines() -> list[str]:
    with db.session() as con:
        return [r[0] for r in con.execute("SELECT DISTINCT machine FROM device_jobs WHERE finished IS NULL "
                                          "AND coalesce(next_at,0)<=?", (time.time(),))]


# ---------------------------------------------------------------- display

def span(seconds) -> str:
    s = int(seconds or 0)
    if s < 60:
        return f"{s}s"
    return f"{s // 60}m{s % 60:02d}s" if s < 3600 else f"{s // 3600}h{s % 3600 // 60:02d}m"


def line(job: dict) -> str:
    end = job["finished"] or time.time()
    took = f", {span(end - job['started'])}" if job["started"] else ""
    code = f", exit {job['exit_code']}" if job["exit_code"] is not None else ""
    note = f". {job['note']}" if job["note"] else ""
    return f"{job['id']}  {job['machine']}  {job['name']}: {job['state']}{code}{took}{note}"


def show(job: dict, lines: int = 30) -> str:
    out = [line(job), "command: " + job["command"], f"limit {span(job['limit_s'])}"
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
        description="Queue a command that ends. It waits behind the machine's exclusive claims and earlier jobs, "
        "runs there detached from this session, and holds a claim only while it runs. Needs the surfaces daemon. "
        "The command passes the same guard as any other.")
    s.add_argument("machine")
    s.add_argument("name", help="what it is, in a few words")
    s.add_argument("command", nargs="?", help="one shell command line, quoted; or use --file")
    s.add_argument("--file", help="a local bash script to run there instead")
    s.add_argument("--cwd", help="directory on that machine (default: here for this machine, home elsewhere)")
    s.add_argument("--limit", help="stop it after this long, e.g. 45m or 6h (default devices.job_limit_hours)")
    s.add_argument("--exclusive", action="store_true", help="also wait for shared claims, and keep every other claim off")
    s.add_argument("--mem", type=float, help="wait until this many GB are available before starting")
    s.add_argument("--stop-when", dest="check", metavar="COMMAND", help="checked on that machine every second or two: exit 0 means the "
                   "machine is needed now, so the job stops or does not begin; 1 means free; anything else is a broken check")
    s.add_argument("--again", action="store_true", help="after --stop-when stopped it, run it again from its start later")
    s.add_argument("--free-for", metavar="TIME", default="0", help="begin only after --stop-when has said free for this long")
    s.add_argument("--wake", nargs="?", const="", metavar="NEXT", help="when it ends, continue this conversation or worker, with its "
                   "exit code and the end of its log, and NEXT as your own note on what to do then")
    j = dv_sub.add_parser("jobs", help="jobs waiting and running, and the last few that ended")
    j.add_argument("machine", nargs="?")
    j.add_argument("--all", action="store_true", help="the last 50 that ended instead of 5")
    j.add_argument("--json", action="store_true")
    o = dv_sub.add_parser("job", help="one job, with the end of its log")
    o.add_argument("ident", help="its id, or its name for the newest with that name")
    o.add_argument("--lines", type=int, default=30)
    c = dv_sub.add_parser("cancel", help="drop a waiting job, or stop a running one with everything it started")
    c.add_argument("ident")


def command(args) -> int:
    if args.op == "submit":
        if bool(args.command) == bool(args.file):
            raise ValueError("give one quoted command line, or --file")
        text = args.command or pathlib.Path(args.file).read_text()
        job = submit(args.machine, args.name, text, ctx=scope(), cwd=args.cwd,
                     limit=duration(args.limit) if args.limit else None, check=args.check, again=args.again,
                     free_for=duration(args.free_for), exclusive=args.exclusive, mem_gb=args.mem, wake=args.wake)
        ahead = [r for r in listing(args.machine) if r["created"] < job["created"]]
        print(f"queued {job['id']} on {job['machine']}"
              + (f" behind {len(ahead)} earlier job(s)" if ahead else "")
              + f". See `herald devices job {job['id']}`."
              + (" It wakes you when it ends; do not poll it." if args.wake is not None else ""))
        return 0
    if args.op == "jobs":
        rows = listing(args.machine, ended=50 if args.all else 5)
        print(json.dumps(rows, indent=1) if args.json else "\n".join(map(line, rows)) or "no jobs")
        return 0
    if args.op == "job":
        print(show(get(args.ident), args.lines))
        return 0
    job = cancel(args.ident, ctx=scope())
    print(line(job))
    return 0
