"""Install a Mac app build on the user's own Mac, now or as soon as it wakes.

In November 2026 the user asked about thirty-six times for a build to be put on
his MacBook or phone, and sessions each wrote their own copy-and-replace steps.
A laptop with its lid closed is off the tailnet, so an install attempted then
failed and waited for him to say "MacBook is awake". This does the whole job
once, the same way every time: copy the .app from wherever it was built (often
another Mac), quit the running copy, replace it where it is installed (or in
/Applications), clear quarantine, read back the version, and optionally open it.

If the target is unreachable the install is queued, and a transient user timer
retries every five minutes for a day. When a queued install lands, the user gets
one short message saying what is now on the Mac, since nobody is waiting on a
reply when it happens. The queued install copies whatever is at the source path
at that moment, so it is always the newest build.
"""

from __future__ import annotations

import datetime as dt
import json
import shlex
import subprocess

from . import config, devices

QUEUE = config.HOME / "run" / "mac-installs.json"
DRAIN_UNIT = "herald-macinstall-drain"
GIVE_UP_HOURS = 24


def _ssh_target(name: str) -> str | None:
    spec = devices.machines().get(name)
    if spec is None:
        return None
    return None if spec.get("local") else spec.get("ssh")


def reachable(ssh: str) -> bool:
    try:
        r = subprocess.run(["ssh", "-o", "ConnectTimeout=6", "-o", "BatchMode=yes", ssh, "true"],
                           capture_output=True, timeout=15)
    except subprocess.TimeoutExpired:
        return False
    return r.returncode == 0


INSTALL = r"""
set -euo pipefail
name=%(name)s
inc="$HOME/.herald-incoming"
new="$inc/$name"
[ -d "$new" ] || { echo "nothing arrived at $new" >&2; exit 4; }
dest=""
for d in "/Applications/$name" "$HOME/Applications/$name"; do [ -d "$d" ] && dest="$d" && break; done
[ -n "$dest" ] || dest="/Applications/$name"
[ -w "$(dirname "$dest")" ] || dest="$HOME/Applications/$name"
mkdir -p "$(dirname "$dest")"
plist="$new/Contents/Info.plist"
bid=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$plist" 2>/dev/null || true)
exe=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleExecutable' "$plist" 2>/dev/null || true)
was_running=0
if [ -n "$bid" ] && osascript -e "application id \"$bid\" is running" 2>/dev/null | grep -q true; then
  was_running=1
  osascript -e "tell application id \"$bid\" to quit" >/dev/null 2>&1 || true
  for _ in $(seq 1 20); do pgrep -xq "$exe" || break; sleep 0.5; done
  pgrep -xq "$exe" && pkill -x "$exe" || true
fi
if [ -d "$dest" ]; then
  mkdir -p "$HOME/.Trash"
  mv "$dest" "$HOME/.Trash/${name%%.app}-replaced-$(date +%%Y%%m%%d-%%H%%M%%S).app"
fi
mv "$new" "$dest"
xattr -dr com.apple.quarantine "$dest" 2>/dev/null || true
ver=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$dest/Contents/Info.plist" 2>/dev/null || echo "?")
build=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' "$dest/Contents/Info.plist" 2>/dev/null || echo "?")
if [ %(open)s = 1 ] || [ "$was_running" = 1 ]; then open "$dest"; fi
echo "installed=$dest"
echo "version=$ver ($build)"
echo "was_running=$was_running"
"""


def install(app: str, source: str | None, target: str, open_after: bool = False) -> dict:
    """Copy `app` (a .app path on `source`, or here) to `target` and install it.

    Raises RuntimeError with a readable reason on failure."""
    ssh = _ssh_target(target)
    if not ssh:
        raise RuntimeError(f"{target} is not a remote machine in devices.machines")
    app = app.rstrip("/")
    if not app.endswith(".app"):
        raise RuntimeError(f"{app}: expected a .app bundle")
    parent, name = app.rsplit("/", 1) if "/" in app else (".", app)
    pack = f"tar -C {shlex.quote(parent)} -cf - {shlex.quote(name)}"
    if source and source not in devices.machines():
        raise RuntimeError(f"{source} is not a machine in devices.machines")
    from_ssh = _ssh_target(source) if source else None
    src = (["ssh", "-o", "ConnectTimeout=8", "-o", "BatchMode=yes", from_ssh, pack]
           if from_ssh else ["bash", "-c", pack])
    unpack = ("rm -rf ~/.herald-incoming && mkdir -p ~/.herald-incoming && "
              "tar -C ~/.herald-incoming -xf -")
    sender = subprocess.Popen(src, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    recv = subprocess.run(["ssh", "-o", "ConnectTimeout=8", "-o", "BatchMode=yes", ssh, unpack],
                          stdin=sender.stdout, capture_output=True, text=True, timeout=1800)
    sender.stdout.close()
    sent_err = sender.stderr.read().decode(errors="replace")
    if sender.wait() != 0 or recv.returncode != 0:
        raise RuntimeError("copy failed: " + (sent_err or recv.stderr).strip()[-300:])
    script = INSTALL % {"name": shlex.quote(name), "open": 1 if open_after else 0}
    r = subprocess.run(["ssh", "-o", "ConnectTimeout=8", "-o", "BatchMode=yes", ssh, "bash -s"],
                       input=script, capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        raise RuntimeError("install failed: " + r.stderr.strip()[-300:])
    out = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    return {"app": name, "target": target, **out}


# ---------------------------------------------------------------- queue

def _load() -> list[dict]:
    try:
        return json.loads(QUEUE.read_text())
    except (OSError, ValueError):
        return []


def _save(rows: list[dict]) -> None:
    QUEUE.parent.mkdir(parents=True, exist_ok=True)
    QUEUE.write_text(json.dumps(rows, indent=1))


def enqueue(app: str, source: str | None, target: str, open_after: bool, note: str) -> None:
    rows = [r for r in _load() if not (r["app"] == app and r["target"] == target)]
    rows.append({"app": app, "source": source, "target": target, "open": open_after,
                 "note": note, "queued": dt.datetime.now().astimezone().isoformat(timespec="seconds")})
    _save(rows)
    _ensure_timer()


def _ensure_timer() -> None:
    active = subprocess.run(["systemctl", "--user", "is-active", DRAIN_UNIT + ".timer"],
                            capture_output=True, text=True).stdout.strip() == "active"
    if active:
        return
    subprocess.run(["systemctl", "--user", "reset-failed", DRAIN_UNIT + ".timer",
                    DRAIN_UNIT + ".service"], capture_output=True)
    subprocess.run(["systemd-run", "--user", f"--unit={DRAIN_UNIT}", "--on-active=5min",
                    "--on-unit-active=5min", "--description=Herald queued Mac installs",
                    config.python(), str(config.ROOT / "bin" / "herald"), "macinstall", "--drain"],
                   check=True, capture_output=True)


def drain() -> list[str]:
    """Try every queued install whose target is awake. Returns what happened."""
    from . import notify  # noqa: PLC0415

    rows, keep, said = _load(), [], []
    now = dt.datetime.now().astimezone()
    for r in rows:
        age = now - dt.datetime.fromisoformat(r["queued"])
        ssh = _ssh_target(r["target"])
        if age > dt.timedelta(hours=GIVE_UP_HOURS):
            said.append(f"gave up on {r['app']}: {r['target']} unreachable for a day")
            continue
        if not ssh or not reachable(ssh):
            keep.append(r)
            continue
        try:
            res = install(r["app"], r["source"], r["target"], r["open"])
        except RuntimeError as e:
            r["last_error"] = str(e)
            keep.append(r)
            said.append(f"{r['app']}: {e}")
            continue
        app = res["app"].removesuffix(".app")
        msg = f"{app} {res.get('version', '')} is now on your {r['target']}."
        if r.get("note"):
            msg += " " + r["note"]
        notify.push("", msg)
        said.append(msg)
    _save(keep)
    if not keep:
        subprocess.run(["systemctl", "--user", "stop", DRAIN_UNIT + ".timer"], capture_output=True)
    return said
