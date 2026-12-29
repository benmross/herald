"""Tailnet previews that are known to load before anyone is sent the link.

The user asked for "a preview link" or "a tailnet preview" about thirty times in
November 2026, and some of the links did not work when opened: a hostname only
the server knew (10 November), a Vite dev server refusing the tailnet hostname
with "Blocked request" (24 November), a page that loaded blank (12 November).
Each cost a round trip from a phone. Previews also outlived their purpose: a
week later a dozen preview servers and `tailscale serve` ports from finished
work were still running.

`start` serves a directory (or exposes a port something already listens on)
through `tailscale serve` on HTTPS, records it, and runs `check`. `check` opens
the URL in headless Chromium the way the user's browser would, pinned to this
machine's tailnet address because a server often cannot resolve its own
MagicDNS name, and fails on an HTTP error, a dev server's host-check page, a
blank page, or console errors. Only a passing URL should be sent. `list` shows
every preview and every `tailscale serve` port with its age, so stale ones are
visible; `stop` takes one down.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
import socket
import subprocess

from . import config

RECORD = config.HOME / "run" / "previews.json"
SHOTS = config.HOME / "run" / "previews"
HTTPS_PORTS = range(8470, 8500)
LOCAL_PORTS = range(8870, 8900)
BLOCKED = re.compile(r"Blocked request|is not allowed\. To allow this host|Invalid Host header",
                     re.I)


def _tailscale_json(*args: str) -> dict:
    r = subprocess.run(["tailscale", *args, "--json"], capture_output=True, text=True,
                       timeout=15)
    return json.loads(r.stdout or "{}")


def identity() -> tuple[str, str]:
    """This machine's MagicDNS name and IPv4 tailnet address."""
    st = _tailscale_json("status")
    me = st.get("Self", {})
    ip = next((a for a in me.get("TailscaleIPs", []) if "." in a), "")
    return me.get("DNSName", "").rstrip("."), ip


def served() -> dict[int, str]:
    """HTTPS port -> local proxy target for every `tailscale serve` entry."""
    st = _tailscale_json("serve", "status")
    out = {}
    for hostport, web in (st.get("Web") or {}).items():
        port = int(hostport.rsplit(":", 1)[1])
        handlers = web.get("Handlers") or {}
        root = handlers.get("/") or next(iter(handlers.values()), {})
        out[port] = root.get("Proxy") or root.get("Path") or root.get("Text") or "?"
    return out


def _load() -> list[dict]:
    try:
        return json.loads(RECORD.read_text())
    except (OSError, ValueError):
        return []


def _save(rows: list[dict]) -> None:
    RECORD.parent.mkdir(parents=True, exist_ok=True)
    RECORD.write_text(json.dumps(rows, indent=1))


def _free_local() -> int:
    for port in LOCAL_PORTS:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("no free local port in %s-%s" % (LOCAL_PORTS[0], LOCAL_PORTS[-1]))


def _free_https() -> int:
    # The app's API listens on the tailnet address itself, so `tailscale serve`
    # does not list it. A preview took its port for two minutes on 29 Dec 2026.
    taken = set(served()) | {r["https_port"] for r in _load()} | {int(config.get("surfaces.app.port") or 8471)}
    for port in HTTPS_PORTS:
        if port not in taken:
            return port
    raise RuntimeError("no free tailnet HTTPS port; `herald preview list` and stop old ones")


def _unit(name: str) -> str:
    return "herald-preview-" + re.sub(r"[^A-Za-z0-9_.-]", "-", name)


def start(source: str, name: str, keep: bool = False) -> dict:
    """Serve a directory, or expose a local port, on the tailnet. Does not check."""
    rows = [r for r in _load() if r["name"] != name]
    existing = next((r for r in _load() if r["name"] == name), None)
    if existing:
        stop(name)
    unit = None
    path = pathlib.Path(source).expanduser()
    if path.is_dir():
        local = _free_local()
        unit = _unit(name)
        subprocess.run(["systemctl", "--user", "reset-failed", unit + ".service"],
                       capture_output=True)
        subprocess.run(["systemd-run", "--user", "--collect", f"--unit={unit}",
                        f"--description=Herald preview {name}",
                        "/usr/bin/python3", "-m", "http.server", str(local),
                        "--bind", "127.0.0.1", "--directory", str(path.resolve())],
                       check=True, capture_output=True, text=True)
        target = f"http://127.0.0.1:{local}"
    elif re.fullmatch(r"\d+", source):
        local = int(source)
        target = f"http://127.0.0.1:{local}"
    elif re.fullmatch(r"https?://[^/]+(:\d+)?/?", source):
        target = source.rstrip("/")
        local = int(target.rsplit(":", 1)[1]) if re.search(r":\d+$", target) else 80
    else:
        raise ValueError(f"{source}: not a directory, a port, or a local http URL")
    https_port = _free_https()
    subprocess.run(["tailscale", "serve", "--bg", f"--https={https_port}", target],
                   check=True, capture_output=True, text=True, timeout=30)
    host, _ip = identity()
    row = {"name": name, "source": str(path.resolve()) if path.is_dir() else source,
           "target": target, "https_port": https_port, "unit": unit,
           "url": f"https://{host}:{https_port}/", "keep": keep,
           "created": dt.datetime.now().astimezone().isoformat(timespec="seconds")}
    rows.append(row)
    _save(rows)
    return row


def stop(name_or_port: str) -> list[str]:
    done = []
    rows = _load()
    keep = []
    for r in rows:
        if r["name"] == name_or_port or str(r["https_port"]) == name_or_port:
            _serve_off(r["https_port"])
            if r.get("unit"):
                subprocess.run(["systemctl", "--user", "stop", r["unit"] + ".service"],
                               capture_output=True)
            done.append(f"{r['name']} ({r['url']})")
        else:
            keep.append(r)
    _save(keep)
    if not done and name_or_port.isdigit() and int(name_or_port) in served():
        _serve_off(int(name_or_port))
        done.append(f"tailscale serve port {name_or_port} (not started by herald preview; "
                    f"whatever served it locally is still running)")
    return done


def _serve_off(port: int) -> None:
    subprocess.run(["tailscale", "serve", f"--https={port}", "off"], capture_output=True,
                   text=True, timeout=30)


def listing() -> list[dict]:
    rows = _load()
    known = {r["https_port"] for r in rows}
    host, _ = identity()
    now = dt.datetime.now().astimezone()
    out = []
    for r in rows:
        age = now - dt.datetime.fromisoformat(r["created"])
        out.append({**r, "age_days": round(age.total_seconds() / 86400, 1), "managed": True})
    for port, target in sorted(served().items()):
        if port not in known:
            out.append({"name": "(unmanaged)", "https_port": port, "target": target,
                        "url": f"https://{host}:{port}/", "managed": False})
    return out


def check(url: str, screenshot: bool = True, wait_ms: int = 2500) -> dict:
    """Load the URL as a browser on the tailnet would. Returns {ok, problems, ...}."""
    from playwright.sync_api import sync_playwright  # noqa: PLC0415

    host, ip = identity()
    args = ["--no-sandbox"]
    if host and ip:
        args.append(f"--host-resolver-rules=MAP {host} {ip}")
    problems: list[str] = []
    console: list[str] = []
    result: dict = {"url": url}
    with sync_playwright() as p:
        browser = p.chromium.launch(args=args)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        page.on("console", lambda m: console.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: console.append(f"uncaught: {e}"))
        try:
            resp = page.goto(url, wait_until="load", timeout=30000)
            page.wait_for_timeout(wait_ms)
        except Exception as e:  # noqa: BLE001 -- any navigation failure is the finding
            browser.close()
            return {**result, "ok": False, "problems": [f"did not load: {str(e).splitlines()[0]}"]}
        status = resp.status if resp else 0
        result["status"] = status
        if status >= 400:
            problems.append(f"HTTP {status}")
        text = page.evaluate("document.body ? document.body.innerText : ''") or ""
        visual = page.evaluate(
            "document.querySelectorAll('canvas,img,svg,video,iframe').length") or 0
        if BLOCKED.search(text):
            problems.append("the dev server refused the tailnet hostname (allowed hosts): "
                            + BLOCKED.search(text).group(0))
        if not text.strip() and not visual:
            problems.append("blank page: no text, images, canvas or video after load")
        result["title"] = page.title()
        result["text_chars"] = len(text.strip())
        if console:
            result["console_errors"] = console[:8]
            problems.append(f"{len(console)} console error(s)")
        if screenshot:
            SHOTS.mkdir(parents=True, exist_ok=True)
            shot = SHOTS / (re.sub(r"[^A-Za-z0-9]+", "-", url).strip("-")[:80] + ".png")
            page.screenshot(path=str(shot))
            result["screenshot"] = str(shot)
        browser.close()
    result["problems"] = problems
    # Console errors alone are reported but do not fail: plenty of working pages
    # log a missing favicon. A refusal, an HTTP error or a blank page does.
    result["ok"] = not [x for x in problems if "console error" not in x]
    return result


def render_check(res: dict) -> str:
    lines = [("OK  " if res["ok"] else "FAIL ") + res["url"]]
    if res.get("title"):
        lines.append(f"  title: {res['title']}  ({res.get('text_chars', 0)} characters of text)")
    for p in res.get("problems", []):
        lines.append(f"  problem: {p}")
    for c in res.get("console_errors", []):
        lines.append(f"  console: {c[:200]}")
    if res.get("screenshot"):
        lines.append(f"  screenshot (look at it before sending): {res['screenshot']}")
    return "\n".join(lines)

