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
session that dies does not hold a machine forever.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import datetime as dt
import fcntl
import json
import os
import secrets as _secrets
import socket
import subprocess

from . import config

LEASES = config.HOME / "run" / "device-leases.json"
LOCK = config.HOME / "run" / "device-leases.lock"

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
"""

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
        if k == "top":
            out.setdefault("top", []).append(v)
        elif v != "":
            out[k] = v
    return out


def probe(name: str, spec: dict, timeout: int = 8) -> dict:
    script = MACOS_PROBE if spec.get("os") == "macos" else LINUX_PROBE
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
          mem_gb: float | None = None, by: str | None = None) -> tuple[dict | None, list[dict]]:
    """Record a claim. Returns (lease, []) or (None, conflicting leases)."""
    if machine not in machines() and not machine.startswith("repo:"):
        raise KeyError(machine)
    with _locked():
        rows = _load()
        mine = [r for r in rows if r["machine"] == machine]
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


def release(ident: str) -> list[dict]:
    """Release by lease id, or every lease on a machine name. Returns what was dropped."""
    with _locked():
        rows = _load()
        gone = [r for r in rows if r["id"] == ident or r["machine"] == ident]
        _save([r for r in rows if r not in gone])
        return gone


def _holder() -> str:
    for var in ("HERALD_SESSION_LABEL", "HERALD_TOPIC", "CLAUDE_SESSION_ID", "CODEX_SESSION_ID"):
        if os.environ.get(var):
            return f"{var.lower()}={os.environ[var][:24]}"
    return f"pid {os.getppid()}"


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
        for lease in r["leases"]:
            kind = "EXCLUSIVE" if lease["exclusive"] else "shared"
            mem = f", ~{lease['mem_gb']:g} GB" if lease.get("mem_gb") else ""
            lines.append(f"  claimed ({kind}{mem}, {_age(lease['expires'])} left, id "
                         f"{lease['id']}): {lease['what']}  [{lease['by']}]")
        out.append("\n".join(lines))
    return "\n\n".join(out)
