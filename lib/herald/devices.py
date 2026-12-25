"""The machines a session can work on, what they are doing now, and who has them.

Sessions kept starting heavy work without knowing what else was running: two
sessions on one laptop-class server ran it out of memory on 20 November 2026,
and the user spent messages stopping VMs, simulators and emulators by hand so
that one session's job could run. Before this, nothing told a session which
machines exist, whether they are awake, or that another session already has
the GPU.

`devices.machines` in config.json names each machine:

    "devices": {"machines": {
        "legion": {"ssh": "legion", "os": "linux", "role": "GPU, Linux, Android"},
        "mini":   {"ssh": "user@100.x.y.z", "os": "macos", "role": "Apple builds"}
    }}

This machine is always included as "here" unless one entry sets `"local": true`.
`status()` probes every machine in parallel over SSH (read-only commands, a
short timeout, so an asleep laptop costs a few seconds, not a hang).

The same claims cover work that is not a machine: `repo:<project>/<what>`
(`repo:bubble-wrap/release`). On 3 December 2026 two sessions each built and
published an Android 1.0.4 of the same app within minutes, each missing the
other's changes. A session about to cut a release, publish, or push a shared
branch claims it exclusively first, and the second session is told who holds it.

Leases are advisory records, not locks the kernel enforces: a session about to
start a VM, a simulator, an emulator, a render or a long build claims the
machine, says what it is doing and roughly how much memory it needs, and
releases it when done. Another session sees the claim in `herald devices` and
either shares (non-exclusive claims stack) or waits. Every lease expires, so a
session that dies does not hold a machine forever. A task that ends is a job
instead (jobs.py): it waits its turn and holds a claim only while it runs.
`person` is the one claim that asks nobody: someone is at the machine, and jobs
stop or pause for them until it ends.

GPU wedges. On 3 December 2026 the Legion ran out of memory with two EGL
renders open and the NVIDIA driver wedged: one process sat in `drm_release`
and every later process that opened the GPU (Xvfb, Unreal, renders,
`vulkaninfo`) hung in `drm_open`, unkillable, for two hours. No session knew
until a third one's Unreal hung and it went looking. The Linux probe now lists
processes in uninterruptible sleep (`D`) whose kernel wait channel is a GPU
driver function (`GPU_WCHAN`), with their elapsed time and systemd unit, and
`assess()` calls it a wedge once one has waited longer than
`devices.gpu_wedge_minutes`. Each stuck process gets an owner: a live claim
on that machine whose window covers the process start, else the first
`devices.unit_owners` rule whose pattern matches its unit, else unknown. The
first to wedge (the one in `drm_release`, or the oldest) is the likely cause.

`watch()` runs that every two minutes from herald-gpu-wedge.timer, with one
SSH per watched Linux machine and no model call. On a new incident it
journals it, messages the user once with the machine's `gpu_wedge_fix`
command, and writes one alert per owning session to `$HERALD_HOME/run/alerts/`.
`tools/context_hook.py`, which already runs after every tool call on Claude and
Codex, hands an unread alert addressed to its own session to the model as
added context once and marks it read. It never reboots anything: the fix needs the
user's root tap. The end of an incident is journalled too.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import pathlib
import re
import secrets as _secrets
import socket
import subprocess

from . import config

LEASES = config.HOME / "run" / "device-leases.json"
LOCK = config.HOME / "run" / "device-leases.lock"
WEDGES = config.HOME / "run" / "gpu-wedges.json"
ALERTS = config.HOME / "run" / "alerts"

# The environment variables that name the session a claim or alert belongs to,
# in order. tools/context_hook.py keeps its own copy (it loads nothing from this
# package) and a test holds the two equal. HERALD_TELEGRAM_TOPIC is set by
# think.py for every Telegram turn; CLAUDE_CODE_SESSION_ID and CODEX_THREAD_ID
# are what the two CLIs themselves export. Without the last three a claim made
# from an ordinary session was held by "pid <n>", which no later call matches.
HOLDER_VARS = ("HERALD_SESSION_LABEL", "HERALD_TOPIC", "HERALD_TELEGRAM_TOPIC",
               "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_SESSION_ID",
               "CODEX_THREAD_ID")

# Kernel wait channels that mean "waiting inside a GPU driver".
GPU_WCHAN = ("drm_", "nvidia", "nv_", "amdgpu", "i915")

# Processes in uninterruptible sleep inside a GPU driver, with the cgroup that
# names their unit. awk filters first, so the loop runs only for those (usually
# none) and the probe costs one `ps`.
GPU_PROBE = r"""
ps -eo pid=,stat=,etime=,wchan:32=,args= 2>/dev/null \
 | awk '$2 ~ /^D/ && $4 ~ /^(drm_|nvidia|nv_|amdgpu|i915)/' \
 | while read -r pid st et wc args; do
  cg=$(tail -n 1 /proc/"$pid"/cgroup 2>/dev/null); cg=${cg#*::}
  printf 'gpu_d=%s|%s|%s|%s|%s|%s\n' "$pid" "$st" "$et" "$wc" "$cg" "$args"
done
"""

LINUX_PROBE = r"""
echo "load=$(cut -d' ' -f1-3 /proc/loadavg)"
echo "cpus=$(nproc)"
awk '/MemTotal/{t=$2}/MemAvailable/{a=$2}/SwapTotal/{st=$2}/SwapFree/{sf=$2}END{printf "mem_used_mb=%d\nmem_total_mb=%d\nswap_used_mb=%d\nswap_total_mb=%d\n",(t-a)/1024,t/1024,(st-sf)/1024,st/1024}' /proc/meminfo
df -Pk / | awk 'NR==2{printf "disk_free_gb=%.0f\ndisk_total_gb=%.0f\n",$4/1048576,$2/1048576}'
t=$(cat /sys/class/hwmon/hwmon*/temp*_input 2>/dev/null | sort -n | tail -1)
[ -n "$t" ] && echo "temp_c=$((t/1000))"
if command -v nvidia-smi >/dev/null 2>&1; then
  echo "gpu=$(nvidia-smi --query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu --format=csv,noheader,nounits 2>/dev/null | head -1)"
fi
if command -v virsh >/dev/null 2>&1; then
  echo "vms=$(virsh -c qemu:///system list --name 2>/dev/null | grep . | paste -sd, -)"
fi
if command -v docker >/dev/null 2>&1; then
  echo "containers=$(docker ps --format '{{.Names}}' 2>/dev/null | paste -sd, -)"
fi
pgrep -fa 'qemu-system.*-avd|emulator.*-avd' >/dev/null 2>&1 && echo "android_emulator=running"
ps -eo pcpu=,rss=,comm= --sort=-pcpu | head -3 | awk '{printf "top=%s %s%% %dMB\n",$3,$1,$2/1024}'
""" + GPU_PROBE

MACOS_PROBE = r"""
echo "load=$(sysctl -n vm.loadavg | tr -d '{}' | awk '{print $1,$2,$3}')"
echo "cpus=$(sysctl -n hw.ncpu)"
ps_=$(sysctl -n hw.pagesize); tot=$(sysctl -n hw.memsize)
vm_stat | awk -v ps="$ps_" -v tot="$tot" '
  /Pages active/{a=$3}/Pages wired/{w=$4}/occupied by compressor/{c=$5}
  END{printf "mem_used_mb=%d\nmem_total_mb=%d\n",(a+w+c)*ps/1048576,tot/1048576}'
df -Pk /System/Volumes/Data 2>/dev/null | awk 'NR==2{printf "disk_free_gb=%.0f\ndisk_total_gb=%.0f\n",$4/1048576,$2/1048576}'
b=$(pmset -g batt 2>/dev/null | grep -Eo '[0-9]+%; [a-zA-Z ]+' | head -1); [ -n "$b" ] && echo "battery=$b"
pmset -g therm 2>/dev/null | grep -q 'CPU_Speed_Limit[^0-9]*[1-9]' && echo "thermal=throttled"
n=$(xcrun simctl list devices booted 2>/dev/null | grep -c Booted); [ "$n" -gt 0 ] && echo "simulators_booted=$n"
d=$(xcrun devicectl list devices 2>/dev/null | grep -i ' connected ' | grep -ci physical); [ "${d:-0}" -gt 0 ] && echo "phones_connected=$d"
ps -Aceo pcpu=,rss=,comm= -r | head -3 | awk '{c=$1;r=$2;$1="";$2="";sub(/^ +/,"");printf "top=%s %s%% %dMB\n",$0,c,r/1024}'
"""


# Only what decides whether another job fits.
ROOM_LINUX = r"""
echo "cpus=$(nproc)"
awk '/MemTotal/{t=$2}/MemAvailable/{a=$2}END{printf "mem_used_mb=%d\nmem_total_mb=%d\n",(t-a)/1024,t/1024}' /proc/meminfo
command -v nvidia-smi >/dev/null 2>&1 && echo "gpu=$(timeout 5 nvidia-smi --query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu --format=csv,noheader,nounits 2>/dev/null | head -1)"
true
"""
ROOM_MACOS = "\n".join(MACOS_PROBE.strip().splitlines()[1:6])


def machines() -> dict[str, dict]:
    """Configured machines, plus this one as "here" unless one is marked local."""
    found = dict((config.get("devices.machines", {}) or {}))
    if not any(m.get("local") for m in found.values()):
        found = {"here": {"local": True, "os": "linux",
                          "role": "this machine (" + socket.gethostname() + ")"}, **found}
    return found


def _parse(text: str) -> dict:
    out: dict = {}
    for line in text.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k in ("top", "gpu_d"):
            out.setdefault(k, []).append(v)
        elif v != "":
            out[k] = v
    return out


def probe(name: str, spec: dict, timeout: int = 8, script: str | None = None) -> dict:
    script = script or (MACOS_PROBE if spec.get("os") == "macos" else LINUX_PROBE)
    if spec.get("local"):
        argv = ["bash", "-s"]
    else:
        argv = ["ssh", "-o", f"ConnectTimeout={min(timeout, 6)}", "-o", "BatchMode=yes",
                spec["ssh"], "bash -s"]
    started = dt.datetime.now()
    try:
        r = subprocess.run(argv, input=script, capture_output=True, text=True,
                           timeout=timeout + 4)
    except subprocess.TimeoutExpired:
        return {"name": name, "reachable": False, "error": "timed out", **_meta(spec)}
    if r.returncode != 0 and not r.stdout.strip():
        err = (r.stderr.strip().splitlines() or ["unreachable"])[-1]
        return {"name": name, "reachable": False, "error": err[:160], **_meta(spec)}
    info = _parse(r.stdout)
    info.update({"name": name, "reachable": True, **_meta(spec),
                 "probe_seconds": round((dt.datetime.now() - started).total_seconds(), 1)})
    return info


def _room_file() -> pathlib.Path:
    return LEASES.with_name("device-capacity.json")


def capacity(name: str) -> dict:
    """What a machine has, as last measured: cpus, mem_gb and gpu_gb (0 without a
    card Herald can read, unless `gpu_gb` is configured). Empty if never measured."""
    try:
        found = json.loads(_room_file().read_text()).get(name) or {}
    except (OSError, ValueError):
        found = {}
    said = (machines().get(name) or {}).get("gpu_gb")
    return {**found, "gpu_gb": said} if found and said is not None else found


def room(name: str) -> dict:
    """Measure a machine now. Adds mem_free and gpu_free, in GB, to a probe, and
    remembers its size for `capacity`. The keys are absent if it did not say."""
    spec = machines()[name]
    info = probe(name, spec, script=ROOM_MACOS if spec.get("os") == "macos" else ROOM_LINUX)
    if not info["reachable"]:
        return info
    cap: dict = {"gpu_gb": 0}
    try:
        cap["mem_gb"] = int(info["mem_total_mb"]) / 1024
        info["mem_free"] = cap["mem_gb"] - int(info["mem_used_mb"]) / 1024
    except (KeyError, TypeError, ValueError):
        pass
    try:
        cap["cpus"] = int(info["cpus"])
    except (KeyError, TypeError, ValueError):
        pass
    try:
        used, total = (float(v) / 1024 for v in info["gpu"].split(",")[2:4])
        cap["gpu_gb"], info["gpu_free"] = total, total - used
    except (KeyError, IndexError, TypeError, ValueError):
        cap["gpu_gb"] = capacity(name).get("gpu_gb", 0) if "gpu" in info else 0
    with _locked():
        try:
            known = json.loads(_room_file().read_text())
        except (OSError, ValueError):
            known = {}
        if known.get(name) != cap:
            tmp = _room_file().with_suffix(".tmp")
            tmp.write_text(json.dumps({**known, name: cap}, indent=1))
            os.replace(tmp, _room_file())
    return info


def run(machine: str, script: str, timeout: float = 30) -> dict:
    """Run a bash script on a machine: {"reached", "out", "error", "code"}.

    `reached` is True only if the machine itself answered. ssh reports its own
    failures and the remote command's through one exit status, so the script
    says hello first: a script that then does not even parse is a fault of the
    script and not a machine that is away. The rest is wrapped, so a connection
    cut while it is being sent runs none of it instead of half."""
    spec = machines()[machine]
    argv = ["bash", "-s"] if spec.get("local") else [
        "ssh", "-o", "ConnectTimeout=6", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=3", spec["ssh"], "bash -s"]
    env = config.agent_env()
    for name in ("NOTIFY_SOCKET", "WATCHDOG_PID", "WATCHDOG_USEC", "INVOCATION_ID"):
        env.pop(name, None)
    try:
        r = subprocess.run(argv, input="echo herald-reached\nherald_main() {\n" + script + "\n}\nherald_main\n",
                           capture_output=True, text=True, errors="replace", timeout=timeout, env=env,
                           cwd=str(pathlib.Path.home()))
    except subprocess.TimeoutExpired:
        return {"reached": False, "out": "", "error": "timed out", "code": None}
    except OSError as exc:
        return {"reached": False, "out": "", "error": str(exc), "code": None}
    head, _, out = r.stdout.partition("\n")
    if head != "herald-reached" or (r.returncode == 255 and not spec.get("local")):
        err = (r.stderr.strip().splitlines() or ["unreachable"])[-1]
        return {"reached": False, "out": out, "error": err[:160], "code": r.returncode}
    return {"reached": True, "out": out, "error": r.stderr.strip()[-400:], "code": r.returncode}


def _meta(spec: dict) -> dict:
    return {"role": spec.get("role", ""), "os": spec.get("os", "linux"),
            "ssh": spec.get("ssh", "") if not spec.get("local") else "(local)"}


def status(names: list[str] | None = None) -> list[dict]:
    ms = machines()
    if names:
        ms = {n: s for n, s in ms.items() if n in names}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(ms))) as pool:
        futs = {n: pool.submit(probe, n, s) for n, s in ms.items()}
        results = [futs[n].result() for n in ms]
    held = leases()
    for r in results:
        r["leases"] = [lease for lease in held if lease["machine"] == r["name"]]
        if r.get("reachable") and "gpu_d" in r:
            r["gpu_wedge"] = assess(r["name"], [_gpu_line(v) for v in r["gpu_d"]], held)
    return results


# ---------------------------------------------------------------- leases

@contextlib.contextmanager
def _locked():
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "w") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _load() -> list[dict]:
    try:
        rows = json.loads(LEASES.read_text())
    except (OSError, ValueError):
        return []
    now = _now()
    return [r for r in rows if dt.datetime.fromisoformat(r["expires"]) > now]


def _save(rows: list[dict]) -> None:
    tmp = LEASES.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, indent=1))
    os.replace(tmp, LEASES)


def leases() -> list[dict]:
    with _locked():
        return _load()


def claim(machine: str, what: str, hours: float = 2.0, exclusive: bool = False,
          mem_gb: float | None = None, by: str | None = None,
          with_person: bool = False) -> tuple[dict | None, list[dict]]:
    """Record a claim. Returns (lease, []) or (None, conflicting leases).
    `with_person`: it is part of what the person at the machine is doing."""
    if machine not in machines() and not machine.startswith("repo:"):
        raise KeyError(machine)
    with _locked():
        rows = _load()
        mine = [r for r in rows if r["machine"] == machine and not (with_person and r.get("person"))]
        conflicts = [r for r in mine if r["exclusive"] or exclusive]
        if conflicts:
            return None, conflicts
        lease = {"id": _secrets.token_hex(3), "machine": machine, "what": what,
                 "exclusive": exclusive, "mem_gb": mem_gb,
                 "by": by or _holder(), "started": _now().isoformat(timespec="seconds"),
                 "expires": (_now() + dt.timedelta(hours=hours)).isoformat(timespec="seconds")}
        rows.append(lease)
        _save(rows)
        return lease, []


def person(machine: str, what: str, hours: float) -> dict:
    """Give a machine to a person now, whoever else has claimed it. jobs.follow
    makes the running jobs yield for as long as this claim exists."""
    if machine not in machines():
        raise KeyError(machine)
    with _locked():
        rows = _load()
        old = next((r for r in rows if r["machine"] == machine and r.get("person")), None)
        lease = {"id": old["id"] if old else _secrets.token_hex(3), "machine": machine, "what": what,
                 "exclusive": True, "person": True, "mem_gb": None, "by": _holder(),
                 "started": old["started"] if old else _now().isoformat(timespec="seconds"),
                 "expires": (_now() + dt.timedelta(hours=hours)).isoformat(timespec="seconds")}
        _save([r for r in rows if r is not old] + [lease])
        return lease


def person_at(machine: str) -> dict | None:
    return next((c for c in leases() if c["machine"] == machine and c.get("person")), None)


def hold(machine: str, what: str, by: str, hours: float, *, exclusive: bool = False,
         mem_gb: float | None = None) -> None:
    """Keep the one claim of something that is running, whatever became of its
    record: extend it, or write it again if it expired or was released by hand.
    It cannot conflict; it states what is already so."""
    until = (_now() + dt.timedelta(hours=hours)).isoformat(timespec="seconds")
    with _locked():
        rows = _load()
        mine = next((r for r in rows if r["by"] == by and r["machine"] == machine), None)
        if mine is None:
            rows.append(mine := {"id": _secrets.token_hex(3), "machine": machine, "what": what,
                                 "exclusive": exclusive, "mem_gb": mem_gb, "by": by,
                                 "started": _now().isoformat(timespec="seconds")})
        mine["expires"] = until
        _save(rows)


def release_holder(*by: str, machine: str | None = None) -> None:
    """Drop every claim these holders have, on one machine if given."""
    with _locked():
        rows = _load()
        keep = [r for r in rows if r["by"] not in by or machine not in (None, r["machine"])]
        if len(keep) != len(rows):
            _save(keep)


def release(ident: str, *, requester=None) -> list[dict]:
    """Release by lease id, or every lease on a machine name. Returns what was dropped."""
    with _locked():
        rows = _load()
        gone = [r for r in rows if r["id"] == ident or r["machine"] == ident]
        if requester and any(r.get("assignment") or
                (r["machine"].startswith("repo:") and r["by"] != requester) for r in gone):
            raise ValueError("This claim belongs to another session or managed assignment")
        _save([r for r in rows if r not in gone])
        return gone


def _holder(env: dict | None = None) -> str:
    env = os.environ if env is None else env
    for var in HOLDER_VARS:
        if env.get(var):
            return f"{var.lower()}={env[var][:24]}"
    return f"pid {os.getppid()}"


# ---------------------------------------------------------------- GPU wedges

def _etime(text: str) -> int:
    """ps's etime, [[dd-]hh:]mm:ss, in seconds."""
    days, _, rest = text.strip().rpartition("-")
    parts = [int(p) for p in rest.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    h, m, sec = parts[-3:]
    return int(days or 0) * 86400 + h * 3600 + m * 60 + sec


def unit_of(cgroup: str) -> str:
    """The innermost systemd unit in a cgroup path, or ""."""
    for part in reversed(cgroup.strip().split("/")):
        if part.endswith((".service", ".scope")):
            return part
    return ""


def _gpu_waiting(stat: str, wchan: str) -> bool:
    return stat.startswith("D") and wchan.startswith(GPU_WCHAN)


def _gpu_line(value: str) -> dict:
    """One `gpu_d=` line from the probe: pid|stat|etime|wchan|cgroup|args."""
    pid, stat, et, wchan, cgroup, args = (value.split("|", 5) + [""] * 6)[:6]
    return {"pid": int(pid), "stat": stat, "elapsed": _etime(et), "wchan": wchan,
            "unit": unit_of(cgroup), "args": args.strip()}


def parse_ps(text: str) -> list[dict]:
    """GPU-waiting processes from `ps -eo pid,stat,etime,wchan:32,args` output
    (header optional). The unit is empty: plain ps does not print the cgroup."""
    out = []
    for line in text.splitlines():
        cols = line.split(None, 4)
        if len(cols) < 4 or not cols[0].isdigit():
            continue
        pid, stat, et, wchan = cols[:4]
        if _gpu_waiting(stat, wchan):
            out.append({"pid": int(pid), "stat": stat, "elapsed": _etime(et), "wchan": wchan,
                        "unit": "", "args": cols[4].strip() if len(cols) > 4 else ""})
    return out


def _unit_rules() -> list[dict]:
    return [r for r in (config.get("devices.unit_owners", []) or [])
            if isinstance(r, dict) and r.get("pattern")]


def owner_of(proc: dict, machine: str, held: list[dict], rules: list[dict],
             now: dt.datetime) -> dict:
    """Who a process belongs to: a live claim on its machine whose window covers
    its start, else the first unit rule that matches, else nobody known."""
    start = now - dt.timedelta(seconds=proc["elapsed"])
    covering = [c for c in held if c["machine"] == machine
                and dt.datetime.fromisoformat(c["started"]) <= start
                <= dt.datetime.fromisoformat(c["expires"])]
    if covering:
        c = max(covering, key=lambda c: (c["exclusive"], c["started"]))
        return {"kind": "claim", "holder": c["by"], "name": c["by"], "lease": c["id"],
                "what": c["what"]}
    for rule in rules:
        m = re.search(rule["pattern"], proc.get("unit") or "")
        if m:
            lane = m.groupdict().get("lane")
            return {"kind": "unit", "holder": rule.get("owner") or None,
                    "name": rule.get("name") or rule["pattern"], "lane": lane}
    return {"kind": "unknown", "holder": None, "name": "unknown"}


def assess(machine: str, procs: list[dict], held: list[dict] | None = None,
           now: dt.datetime | None = None, minutes: float | None = None,
           rules: list[dict] | None = None) -> dict | None:
    """A wedge, or None: at least one process waiting in a GPU driver for longer
    than the threshold. The one in drm_release, else the oldest, is the likely
    cause; the rest are victims."""
    now = now or _now()
    minutes = float(config.get("devices.gpu_wedge_minutes", 5) if minutes is None else minutes)
    held = leases() if held is None else held
    rules = _unit_rules() if rules is None else rules
    stuck = [p for p in procs if _gpu_waiting(p["stat"], p["wchan"])
             and p["elapsed"] >= minutes * 60]
    if not stuck:
        return None
    stuck.sort(key=lambda p: (not p["wchan"].startswith("drm_release"), -p["elapsed"]))
    for p in stuck:
        p["owner"] = owner_of(p, machine, held, rules, now)
    longest = max(p["elapsed"] for p in stuck)
    return {"machine": machine, "cause": stuck[0], "victims": stuck[1:],
            "longest_seconds": longest, "threshold_minutes": minutes,
            "since": (now - dt.timedelta(seconds=longest)).isoformat(timespec="seconds")}


def _dur(seconds: int) -> str:
    m = int(seconds) // 60
    return f"{m // 60}h{m % 60:02d}m" if m >= 60 else f"{m}m"


def _who(owner: dict) -> str:
    if owner["kind"] == "claim":
        return f"claim {owner['lease']} \"{owner['what']}\" by {owner['holder']}"
    if owner["kind"] == "unit":
        lane = f", lane {owner['lane']}" if owner.get("lane") else ""
        return f"{owner['name']}{lane}"
    return "owner unknown"


def _proc_line(p: dict) -> str:
    unit = f", unit {p['unit']}" if p.get("unit") else ""
    return (f"pid {p['pid']} {p['args'][:90]} ({p['wchan']} for {_dur(p['elapsed'])}{unit}; "
            f"{_who(p['owner'])})")


def fix_for(machine: str) -> str:
    spec = machines().get(machine, {})
    return spec.get("gpu_wedge_fix") or (
        f"reboot {machine}; a wedged GPU driver does not recover, and a normal reboot "
        f"may hang at unmount, so a hard reset may be needed")


def describe(w: dict, fix: bool = True) -> str:
    """The wedge in a few lines, for the user, a session or `herald devices`."""
    n = 1 + len(w["victims"])
    lines = [f"GPU wedged on {w['machine']}: {n} process{'es' if n != 1 else ''} stuck in the "
             f"GPU driver, the longest for {_dur(w['longest_seconds'])}. They cannot be killed, "
             f"and anything else that opens the GPU there will hang too.",
             f"Likely cause: {_proc_line(w['cause'])}"]
    if w["victims"]:
        lines.append("Stuck after it: " + "; ".join(_proc_line(p) for p in w["victims"][:8])
                     + (f"; and {len(w['victims']) - 8} more" if len(w["victims"]) > 8 else ""))
    if fix:
        lines.append(f"Fix: {fix_for(w['machine'])}")
    return "\n".join(lines)


def _alert_path(holder: str) -> pathlib.Path:
    # tools/context_hook.py derives the same name; a test holds them equal.
    return ALERTS / (hashlib.sha256(holder.encode()).hexdigest()[:20] + ".json")


def alert_session(holder: str, key: str, text: str) -> bool:
    """Leave an alert for one session, once per key. tools/context_hook.py shows
    it to that session after its next tool call and marks it read. Returns whether
    a new alert was written."""
    if not holder or holder.startswith("pid "):
        return False  # a bare pid names no later call; nothing could read it
    ALERTS.mkdir(parents=True, exist_ok=True)
    path = _alert_path(holder)
    cutoff = (_now() - dt.timedelta(days=7)).isoformat(timespec="seconds")
    with open(path, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        try:
            rows = json.loads(f.read() or "[]")
        except ValueError:
            rows = []
        if any(r.get("key") == key for r in rows):
            return False
        rows = [r for r in rows if not r.get("read") or r["read"] > cutoff]
        rows.append({"key": key, "holder": holder, "text": text,
                     "created": _now().isoformat(timespec="seconds"), "read": None})
        f.seek(0)
        f.truncate()
        f.write(json.dumps(rows, indent=1))
    return True


def _watched() -> dict[str, dict]:
    return {n: s for n, s in machines().items()
            if s.get("os", "linux") == "linux" and s.get("gpu_watch", True)}


def _journal(text: str, now: dt.datetime) -> None:
    local = now.astimezone(config.tz())
    path = config.LEDGER / "journal" / f"{local:%Y-%m-%d}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(f"\n## {config.clock(local)}. {text}\n")


def _session_text(w: dict, holder: str) -> str:
    mine = [p for p in [w["cause"], *w["victims"]] if p["owner"].get("holder") == holder]
    yours = "; ".join(f"pid {p['pid']} {p['args'][:80]}" for p in mine)
    return (f"[Herald device alert, from `herald devices watch`] {describe(w, fix=False)}\n"
            f"Yours: {yours}.\n"
            f"Do not start more GPU work on {w['machine']} and do not try to kill these "
            f"processes; they are in the kernel. Tell the user if they are not already "
            f"aware. The fix needs their root tap: {fix_for(w['machine'])}")


def watch(notify: bool = True, names: list[str] | None = None,
          now: dt.datetime | None = None, probe_fn=None) -> list[str]:
    """Look for GPU wedges on every watched Linux machine, once. Returns what
    happened, one line each. Deterministic and cheap: one SSH per machine with
    the GPU section of the probe only."""
    from . import notify as notify_mod  # noqa: PLC0415 -- not needed by status()

    now = now or _now()
    probe_fn = probe_fn or (lambda n, s: probe(n, s, script=GPU_PROBE))
    ms = _watched()
    if names:
        ms = {n: s for n, s in ms.items() if n in names}
    if not ms:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(ms)) as pool:
        futs = {n: pool.submit(probe_fn, n, s) for n, s in ms.items()}
        results = {n: futs[n].result() for n in ms}
    held = leases()
    events = []
    WEDGES.parent.mkdir(parents=True, exist_ok=True)
    with open(WEDGES.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # one watch at a time; claims are not held up
        try:
            state = json.loads(WEDGES.read_text())
        except (OSError, ValueError):
            state = {}
        for name, r in results.items():
            if not r.get("reachable"):
                continue  # rebooting or asleep: neither the start nor the end of anything
            w = assess(name, [_gpu_line(v) for v in r.get("gpu_d", [])], held, now)
            inc = state.get(name)
            if w is None:
                if inc:
                    began = dt.datetime.fromisoformat(inc["since"])
                    _journal(f"GPU wedge on {name} over: no process is stuck in the GPU "
                             f"driver now. It lasted about "
                             f"{_dur((now - began).total_seconds())}.", now)
                    events.append(f"{name}: wedge over")
                    del state[name]
                continue
            if not inc:
                inc = {"since": w["since"], "first_seen": now.isoformat(timespec="seconds"),
                       "cause_pid": w["cause"]["pid"], "alerted": [], "notified": False}
                state[name] = inc
                _journal(f"GPU wedge on {name} detected\n\n" + describe(w), now)
                events.append(f"{name}: wedge began")
            key = f"gpu-wedge:{name}:{inc['since']}"
            for p in [w["cause"], *w["victims"]]:
                holder = p["owner"].get("holder")
                if holder and holder not in inc["alerted"]:
                    if alert_session(holder, key, _session_text(w, holder)):
                        events.append(f"{name}: alerted {holder}")
                    inc["alerted"].append(holder)
            if notify and not inc["notified"]:
                inc["notified"] = notify_mod.push("", describe(w))
                if inc["notified"]:
                    events.append(f"{name}: told the user")
            inc["last_seen"] = now.isoformat(timespec="seconds")
            inc["longest_seconds"] = w["longest_seconds"]
        tmp = WEDGES.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1))
        os.replace(tmp, WEDGES)
    return events


# ---------------------------------------------------------------- display

def _age(iso: str) -> str:
    left = dt.datetime.fromisoformat(iso) - _now()
    mins = int(left.total_seconds() // 60)
    return f"{mins // 60}h{mins % 60:02d}m" if mins >= 60 else f"{max(mins, 0)}m"


def render_repo_claims(held: list[dict]) -> str:
    rows = [h for h in held if h["machine"].startswith("repo:")]
    if not rows:
        return ""
    lines = ["project claims"]
    for lease in rows:
        kind = "EXCLUSIVE" if lease["exclusive"] else "shared"
        lines.append(f"  {lease['machine'][5:]} ({kind}, {_age(lease['expires'])} left, id "
                     f"{lease['id']}): {lease['what']}  [{lease['by']}]")
    return "\n".join(lines)


def render(rows: list[dict]) -> str:
    out = []
    for r in rows:
        head = f"{r['name']}  [{r['ssh']}]  {r['role']}".rstrip()
        if not r["reachable"]:
            out.append(f"{head}\n  UNREACHABLE: {r.get('error', '')}")
            continue
        bits = []
        if "load" in r:
            bits.append(f"load {r['load'].split()[0]}/{r.get('cpus', '?')} cpus")
        if "mem_total_mb" in r:
            used, tot = int(r["mem_used_mb"]) / 1024, int(r["mem_total_mb"]) / 1024
            bits.append(f"mem {used:.1f}/{tot:.0f} GB")
        if "disk_free_gb" in r:
            bits.append(f"disk {r['disk_free_gb']} GB free")
        if "temp_c" in r:
            bits.append(f"{r['temp_c']} C")
        for k in ("battery", "thermal"):
            if k in r:
                bits.append(f"{k} {r[k]}")
        lines = [head, "  " + ", ".join(bits)]
        if "gpu" in r:
            name, util, mused, mtot, temp = [s.strip() for s in (r["gpu"].split(",") + [""] * 5)[:5]]
            lines.append(f"  gpu {name}: {util}% busy, {mused}/{mtot} MB, {temp} C")
        running = []
        if r.get("vms"):
            running.append("VMs " + r["vms"])
        if r.get("android_emulator"):
            running.append("Android emulator")
        if r.get("simulators_booted"):
            running.append(f"{r['simulators_booted']} simulator(s) booted")
        if r.get("phones_connected"):
            running.append(f"{r['phones_connected']} phone(s) connected")
        if r.get("containers"):
            running.append(f"{len(r['containers'].split(','))} containers")
        if running:
            lines.append("  running: " + "; ".join(running))
        if r.get("top"):
            lines.append("  busiest: " + "; ".join(r["top"]))
        if r.get("gpu_wedge"):
            lines += ["  " + ln for ln in describe(r["gpu_wedge"]).splitlines()]
        for lease in r["leases"]:
            kind = "A PERSON IS HERE" if lease.get("person") else "EXCLUSIVE" if lease["exclusive"] else "shared"
            mem = f", ~{lease['mem_gb']:g} GB" if lease.get("mem_gb") else ""
            lines.append(f"  claimed ({kind}{mem}, {_age(lease['expires'])} left, id "
                         f"{lease['id']}): {lease['what']}  [{lease['by']}]")
        out.append("\n".join(lines))
    return "\n\n".join(out)


def reserve_projects(names, ident, what):
    """Take every named resource under the same lock as manual claims, or none."""
    if not names:
        return None
    with _locked():
        rows = _load()
        mine = set()
        for row in rows:
            if row["machine"] in names:
                if row.get("assignment") != ident:
                    return f"{row['machine']} held by {row['what']}"
                mine.add(row["machine"])
        now = _now()
        for name in set(names) - mine:
            rows.append(dict(id=_secrets.token_hex(3), machine=name, what=what,
                by="work-" + ident, assignment=ident, exclusive=True, mem_gb=None,
                started=now.isoformat(), expires=(now + dt.timedelta(hours=2)).isoformat()))
        if len(mine) != len(names):
            _save(rows)
    return None


def refresh_projects(live):
    """Keep parked writers' claims. Reap finished, cancelled or interrupted work."""
    with _locked():
        rows = _load()
        if not any(r.get("assignment") for r in rows):
            return
        for row in rows:
            if row.get("assignment") in live:
                row["expires"] = (_now() + dt.timedelta(hours=2)).isoformat()
        _save([r for r in rows if not r.get("assignment") or r["assignment"] in live])
