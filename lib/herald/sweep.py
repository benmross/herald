"""Find what finished work left running, clean up what is safe, ask about the rest.

Sessions are told to stop what they start, and most do, but the ones that
crash, hit a context or usage limit, or are simply abandoned never reach that
step. On 3 December 2026 one look found: preview servers from 20 and 23 November
still serving, three `tailscale serve` ports (one pointing at nothing), two
browser workspaces holding both browser slots, four booted simulators, a
twelve-day-old idle orchestrator session, 8 GB of unused Docker images, a disk
96% full and swap completely full. Nothing had looked.

`run()` is deterministic and costs no model call. It acts on its own only where
the action is reversible and the thing is plainly finished:

- previews from `herald preview` older than `sweep.preview_days` (not --keep)
- `tailscale serve` ports whose local target has nothing listening
- browser workers still running for workspaces already closed
- Docker build cache over `sweep.build_cache_gb`, and dangling images
- Remote Control workers idle more than `sweep.idle_worker_hours` (see below)

Everything that needs judgment is reported instead, with the command to deal
with it: long-running transient units on any Linux machine, VMs, simulators and
emulators running with no live claim, browser workspaces open more than
`sweep.workspace_hours`, other Claude sessions idle more than
`sweep.idle_session_hours`, and machines low on disk or deep in swap. The daily
timer sends one message only when there is something to report, and journals
what it cleaned.

Remote Control workers. A session started from claude.ai or the app in a folder
that `claude remote-control` serves is a conversation stored by Anthropic plus
one local worker process the server starts for it. The worker only runs tools;
when it is gone, opening the conversation or sending it a message makes the
server start a new one, which loads the conversation and carries on. Workers
never exit on their own, so on 6 December 2026 thirteen of them had sat idle for
up to three days holding 2.4 GB and half the server's 32 slots, and the sweep
asked the user to pick which to kill. Stopping one costs nothing the user can
see beyond a few seconds on the next message (verified that day: two dead
workers came back as soon as their conversations were opened, and a SIGTERMed
one stayed idle, not archived), so `idle_workers()` stops them itself, hourly
through `herald sweep --workers`. It only touches a worker whose parent is a
multi-session `claude remote-control` server, whose own record says idle since
the threshold, and which has no child processes (a background command still
running). Sessions Herald starts itself (`claude --bg`, or a terminal session
in tmux) have no server to revive them, so those stay in the report.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import signal
import socket
import subprocess
from pathlib import Path

from . import config, devices, preview

DEFAULTS = {"preview_days": 3, "transient_days": 2, "workspace_hours": 24,
            "idle_session_hours": 24, "idle_worker_hours": 4, "build_cache_gb": 2,
            "disk_free_pct": 15, "swap_pct": 80}

CLAUDE_DIR = Path.home() / ".claude"

# Transient units that belong to Herald's own machinery or to a live session.
OWN_UNITS = ("herald-preview-", "herald-macinstall-drain", "tmux-spawn-", "herald-cycle@",
             "run-oomtest")


def settings() -> dict:
    return {**DEFAULTS, **{k: v for k, v in (config.get("sweep", {}) or {}).items()
                           if not k.startswith("_")}}


def _now() -> dt.datetime:
    return dt.datetime.now().astimezone()


def _sh(argv: list[str], timeout: int = 30, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, **kw)


def _listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


# ---------------------------------------------------------------- automatic

def stale_previews(cfg: dict, act: bool) -> list[str]:
    done = []
    for r in preview._load():
        age = (_now() - dt.datetime.fromisoformat(r["created"])).total_seconds() / 86400
        if r.get("keep") or age < cfg["preview_days"]:
            continue
        if act:
            preview.stop(r["name"])
        done.append(f"stopped preview {r['name']} ({age:.0f} days old, {r['url']})")
    return done


def dead_serve_ports(act: bool) -> list[str]:
    done = []
    managed = {r["https_port"] for r in preview._load()}
    for port, target in preview.served().items():
        if port in managed or not target.startswith("http://127.0.0.1:"):
            continue
        local = int(target.rsplit(":", 1)[1].split("/")[0])
        if _listening(local):
            continue
        if act:
            preview._serve_off(port)
        done.append(f"removed tailnet port {port}, which pointed at {target} with nothing behind it")
    return done


def closed_workspace_workers(act: bool) -> list[str]:
    from . import browser_workspaces as bw  # noqa: PLC0415
    done = []
    for w in bw.all_workspaces():
        if w["state"] != "closed" or w["id"] == "default":
            continue
        unit = f"herald-browser-worker@{w['id']}.service"
        if _sh(["systemctl", "--user", "is-active", unit]).stdout.strip() != "active":
            continue
        if act:
            _sh(["systemctl", "--user", "stop", unit])
        done.append(f"stopped the browser worker for closed workspace {w['id']}")
    return done


def docker_caches(cfg: dict, act: bool) -> list[str]:
    done = []
    try:
        r = _sh(["docker", "system", "df", "--format", "{{json .}}"])
    except (OSError, subprocess.TimeoutExpired):
        return done
    for line in r.stdout.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("Type") == "Build Cache":
            size = row.get("Size", "0B")
            gb = _gb(size)
            if gb >= cfg["build_cache_gb"]:
                if act:
                    _sh(["docker", "builder", "prune", "-a", "-f"], timeout=300)
                done.append(f"cleared {size} of Docker build cache")
    if act:
        out = _sh(["docker", "image", "prune", "-f"], timeout=300).stdout
        freed = next((ln.split(":", 1)[1].strip() for ln in out.splitlines()
                      if ln.startswith("Total reclaimed space") and not ln.endswith(" 0B")), None)
        if freed:
            done.append(f"removed dangling Docker images ({freed})")
    return done


# ---------------------------------------------------------------- Claude workers

def _stat(pid: int) -> list[str] | None:
    """/proc/<pid>/stat fields after the command name: [0] state, [1] ppid, [19] start time."""
    try:
        s = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return s[s.rindex(")") + 2:].split()


def _argv(pid: int) -> list[str]:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0")
    except OSError:
        return []


def _has_children(pid: int) -> bool:
    for d in Path("/proc").iterdir():
        if d.name.isdigit() and (st := _stat(int(d.name))) and st[1] == str(pid):
            return True
    return False


def _rss_mb(pid: int) -> int:
    try:
        return int(Path(f"/proc/{pid}/status").read_text().split("VmRSS:")[1].split()[0]) // 1024
    except (OSError, IndexError, ValueError):
        return 0


def _records() -> list[dict]:
    """Claude Code's own record of each live session process, ~/.claude/sessions/<pid>.json,
    keeping only those whose pid still names the process that wrote the record."""
    out = []
    for f in (CLAUDE_DIR / "sessions").glob("*.json"):
        try:
            r = json.loads(f.read_text())
            pid = int(r["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        st = _stat(pid)
        if st is None or (r.get("procStart") and st[19] != str(r["procStart"])):
            continue
        out.append(r)
    return out


def _served_by_rc_server(pid: int) -> bool:
    """True when the parent is a multi-session `claude remote-control` server, which
    starts a new worker for the conversation when it is next opened."""
    st = _stat(pid)
    if st is None:
        return False
    argv = _argv(int(st[1]))
    if "remote-control" not in argv:
        return False
    mode = next((a.split("=", 1)[1] for a in argv if a.startswith("--spawn=")), None)
    if mode is None and "--spawn" in argv[:-1]:
        mode = argv[argv.index("--spawn") + 1]
    return mode != "session"


_AUTO_NAME = re.compile(r".+-[0-9a-f]{2}")


def session_label(r: dict) -> str:
    """What the user would recognise: the session's own name unless it is an
    auto-generated `<prefix>-<hex>`, else the first thing they asked in it."""
    name = (r.get("name") or "").strip()
    if name and not _AUTO_NAME.fullmatch(name):
        return name
    sid = r.get("sessionId") or ""
    for path in (CLAUDE_DIR / "projects").glob(f"*/{sid}.jsonl") if sid else ():
        try:
            with open(path) as f:
                for line in f:
                    if '"type":"user"' not in line:
                        continue
                    row = json.loads(line)
                    if row.get("type") != "user" or row.get("isSidechain"):
                        continue
                    content = (row.get("message") or {}).get("content")
                    if isinstance(content, str) and content.strip() and not content.startswith("<"):
                        text = " ".join(content.split())
                        return f"“{text[:60]}…”" if len(text) > 60 else f"“{text}”"
        except (OSError, ValueError, AttributeError):
            pass
        break
    return name or "unnamed session"


def _idle_hours(r: dict) -> float | None:
    if r.get("status") != "idle" or not r.get("statusUpdatedAt"):
        return None
    return (dt.datetime.now().timestamp() - r["statusUpdatedAt"] / 1000) / 3600


def idle_workers(cfg: dict, act: bool) -> list[str]:
    done = []
    for r in _records():
        pid = int(r["pid"])
        hours = _idle_hours(r)
        if hours is None or hours < cfg["idle_worker_hours"] or pid == os.getpid():
            continue
        if not _served_by_rc_server(pid) or _has_children(pid):
            continue
        rss = _rss_mb(pid)
        if act:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                continue
        done.append(f"stopped the idle worker of {session_label(r)} (idle {hours:.0f}h, "
                    f"{rss} MB); opening it on claude.ai starts a new one")
    return done


def _gb(size: str) -> float:
    units = {"B": 1e-9, "kB": 1e-6, "KB": 1e-6, "MB": 1e-3, "GB": 1.0, "TB": 1e3}
    for u in sorted(units, key=len, reverse=True):
        if size.endswith(u):
            try:
                return float(size[: -len(u)]) * units[u]
            except ValueError:
                return 0.0
    return 0.0


# ---------------------------------------------------------------- reported

UNITS_SCRIPT = r"""
systemctl --user list-units --type=service,scope --state=running --no-legend --plain 2>/dev/null |
awk '{print $1}' | while read -r u; do
  d=$(systemctl --user show -p Description --value "$u")
  case "$d" in "[systemd-run]"*|"Herald preview"*) ;; *) [ "${u#run-}" = "$u" ] && continue ;; esac
  echo "$u|$(systemctl --user show -p ActiveEnterTimestamp --value "$u")|$d"
done
"""


def transient_units(cfg: dict) -> list[str]:
    out = []
    for name, spec in devices.machines().items():
        if spec.get("os", "linux") != "linux":
            continue
        argv = ["bash", "-s"] if spec.get("local") else \
            ["ssh", "-o", "ConnectTimeout=6", "-o", "BatchMode=yes", spec["ssh"], "bash -s"]
        try:
            r = _sh(argv, input=UNITS_SCRIPT, timeout=40)
        except subprocess.TimeoutExpired:
            continue
        for line in r.stdout.splitlines():
            unit, since, desc = (line.split("|", 2) + ["", ""])[:3]
            if unit.startswith(OWN_UNITS) or not since:
                continue
            try:
                started = dt.datetime.strptime(since.rsplit(" ", 1)[0], "%a %Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            days = (dt.datetime.now() - started).total_seconds() / 86400
            if days >= cfg["transient_days"]:
                where = "" if spec.get("local") else f"ssh {spec['ssh']} "
                out.append(f"{name}: {unit} has run {days:.0f} days ({desc[:90]}). "
                           f"Stop: `{where}systemctl --user stop {unit}`")
    return out


def unclaimed_heavy(status: list[dict]) -> list[str]:
    out = []
    for m in status:
        if not m.get("reachable") or m.get("leases"):
            continue
        if m.get("vms"):
            out.append(f"{m['name']}: VM(s) {m['vms']} running with no claim")
        if m.get("simulators_booted"):
            out.append(f"{m['name']}: {m['simulators_booted']} iPhone simulator(s) booted with no "
                       f"claim (`xcrun simctl shutdown all` if nobody needs them)")
        if m.get("android_emulator"):
            out.append(f"{m['name']}: Android emulator running with no claim")
    return out


def pressure(status: list[dict], cfg: dict) -> list[str]:
    out = []
    for m in status:
        if not m.get("reachable"):
            continue
        free, total = m.get("disk_free_gb"), m.get("disk_total_gb")
        if free and total and int(total) and 100 * int(free) / int(total) < cfg["disk_free_pct"]:
            out.append(f"{m['name']}: disk {free} GB free of {total} GB")
        su, st = m.get("swap_used_mb"), m.get("swap_total_mb")
        if su and st and int(st) and 100 * int(su) / int(st) > cfg["swap_pct"]:
            out.append(f"{m['name']}: swap {int(su) // 1024}/{int(st) // 1024} GB used")
    return out


def idle_workspaces(cfg: dict) -> list[str]:
    from . import browser_workspaces as bw, db  # noqa: PLC0415
    out = []
    for w in bw.all_workspaces():
        if w["id"] == "default" or w["state"] in ("closed",) or (w.get("slot") or 0) < 0:
            continue
        unit = f"herald-browser-worker@{w['id']}.service"
        since = _sh(["systemctl", "--user", "show", "-p", "ActiveEnterTimestamp", "--value",
                     unit]).stdout.strip()
        try:
            started = dt.datetime.strptime(since.rsplit(" ", 1)[0], "%a %Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        hours = (dt.datetime.now() - started).total_seconds() / 3600
        created = dt.datetime.fromisoformat(w["created_at"]).replace(tzinfo=None) \
            if w.get("created_at") else started
        if (dt.datetime.now() - created).total_seconds() / 3600 < cfg["workspace_hours"]:
            continue
        with db.session() as c:
            apps = c.execute(
                "SELECT a.id, a.company FROM application_browser b JOIN applications a "
                "ON a.id=b.app_id WHERE b.workspace=? AND a.status NOT IN "
                "('submitted','rejected','closed','withdrawn')", (w["id"],)).fetchall()
        if apps:
            held = ", ".join(f"{a['company']} (application {a['id']})" for a in apps)
            out.append(f"browser workspace {w['id']} is held open by an unfinished application: "
                       f"{held}")
        else:
            out.append(f"browser workspace {w['id']} has been open {hours:.0f}h with no "
                       f"application. Close: `herald browse workspace {w['id']} --close`")
    return out


def idle_sessions(cfg: dict) -> list[str]:
    from . import think  # noqa: PLC0415
    out = []
    try:
        rows = think.background_sessions(include_done=False)
    except RuntimeError:
        return out
    records = {int(r["pid"]): r for r in _records()}
    for r in rows:
        if r.get("status") != "idle" or not r.get("pid"):
            continue
        pid = int(r["pid"])
        if _served_by_rc_server(pid):
            continue  # idle_workers() stops these hourly; nothing to decide
        rec = records.get(pid, {})
        # Idle since the last turn ended, not since the process started: a
        # session started days ago may have been used an hour ago.
        hours = _idle_hours(rec)
        if hours is None and r.get("startedAt"):
            hours = (dt.datetime.now().timestamp() - r["startedAt"] / 1000) / 3600
        if hours is None or hours < cfg["idle_session_hours"]:
            continue
        label = session_label({**r, **rec})
        out.append(f"Claude session {label} ({r.get('kind')}, in {r.get('cwd')}) has been idle "
                   f"{hours / 24:.0f} days, holding {_rss_mb(pid)} MB. claude.ai cannot restart "
                   f"it, but `/resume {r.get('name')}` can. Stop: `kill {pid}`")
    return out


# ---------------------------------------------------------------- run

def run(act: bool = True) -> dict:
    cfg = settings()
    cleaned: list[str] = []
    for fn in (lambda: stale_previews(cfg, act), lambda: dead_serve_ports(act),
               lambda: closed_workspace_workers(act), lambda: docker_caches(cfg, act),
               lambda: idle_workers(cfg, act)):
        try:
            cleaned += fn()
        except Exception as e:  # noqa: BLE001 -- one failing check must not hide the rest
            cleaned.append(f"(a clean-up step failed: {type(e).__name__}: {e})")
    status = devices.status()
    report: list[str] = []
    for fn in (lambda: transient_units(cfg), lambda: unclaimed_heavy(status),
               lambda: idle_workspaces(cfg), lambda: idle_sessions(cfg),
               lambda: pressure(status, cfg)):
        try:
            report += fn()
        except Exception as e:  # noqa: BLE001
            report.append(f"(a check failed: {type(e).__name__}: {e})")
    return {"cleaned": cleaned, "report": report, "acted": act}


def run_workers(act: bool = True) -> dict:
    """The hourly part: only the Remote Control workers, which need no decision."""
    try:
        cleaned = idle_workers(settings(), act)
    except Exception as e:  # noqa: BLE001
        cleaned = [f"(stopping idle workers failed: {type(e).__name__}: {e})"]
    return {"cleaned": cleaned, "report": [], "acted": act, "workers_only": True}


def message(result: dict) -> str:
    lines = []
    if result["report"]:
        lines.append("The daily sweep found things finished work may have left behind:")
        lines += [f"- {r}" for r in result["report"]]
        lines.append("Tell me which to stop, or that something should stay.")
    if result["cleaned"]:
        lines.append("It also cleaned up:" if result["report"] else
                     "The hourly worker check cleaned up:" if result.get("workers_only") else
                     "The daily sweep cleaned up:")
        lines += [f"- {c}" for c in result["cleaned"]]
    return "\n".join(lines)


def journal(result: dict) -> None:
    if not result["cleaned"] and not result["report"]:
        return
    now = _now()
    path = config.LEDGER / "journal" / f"{now:%Y-%m-%d}.md"
    title = "Idle Remote Control workers stopped" if result.get("workers_only") else "Daily sweep"
    entry = [f"\n## {config.clock(now)}. {title}\n"]
    entry += [f"- Cleaned (amber, reversible): {c}" for c in result["cleaned"]]
    entry += [f"- Reported for the user's decision: {r}" for r in result["report"]]
    with open(path, "a") as f:
        f.write("\n".join(entry) + "\n")
