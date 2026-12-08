"""Find a stopped Herald-started Claude session by name and bring it back.

Two kinds of Claude session show up on claude.ai from this machine. A session
started on claude.ai goes through the `claude remote-control` server, which
starts a new worker whenever the conversation is opened, so it never needs
this. A session Herald starts itself (`claude --bg --remote-control`, from a
handoff or a worker launch) lives in Claude's background daemon, which stops it
after hours idle; claude.ai then shows "Remote Control disconnected" and has no
way to restart it. `claude respawn <id>` does, in place, on the same claude.ai
conversation (verified 6 December 2026 on umdloop-site).

`find(query)` matches a loose name ("umdloop", "loop sim arm") against those
sessions. `/resume <name>` in Telegram and `herald resume <name>` use it, and
ask which one when the name fits sessions with different names. Several
sessions with the same name (loop-ue5-sim was launched 28 times) count as one:
the most recently active is the one meant.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import time
from pathlib import Path

from . import config, think

CLAUDE_DIR = Path.home() / ".claude"


def _compact(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _last_active(session_id: str) -> float:
    for path in (CLAUDE_DIR / "projects").glob(f"*/{session_id}.jsonl") if session_id else ():
        try:
            return path.stat().st_mtime
        except OSError:
            pass
    return 0.0


def sessions() -> list[dict]:
    """Herald-started background sessions, newest activity first, each with
    `running` (a live process) and `last_active` (epoch seconds)."""
    out = []
    for r in think.background_sessions(include_done=True):
        if r.get("kind") != "background" or not r.get("id") or not r.get("name"):
            continue
        out.append({**r, "running": bool(r.get("pid")),
                    "last_active": _last_active(r.get("sessionId") or "")
                    or (r.get("startedAt") or 0) / 1000})
    return sorted(out, key=lambda r: r["last_active"], reverse=True)


def latest_per_name(rows: list[dict]) -> list[dict]:
    seen, out = set(), []
    for r in rows:  # rows are newest first
        if r["name"] not in seen:
            seen.add(r["name"])
            out.append(r)
    return out


def find(query: str, rows: list[dict] | None = None) -> list[dict]:
    """Sessions that `query` could mean, one per name, newest first. An exact
    name (ignoring case and punctuation) or a session id beats partial matches."""
    rows = sessions() if rows is None else rows
    q = (query or "").strip()
    if not q:
        return latest_per_name(rows)
    if re.fullmatch(r"[0-9a-f]{4,8}", q.lower()):
        by_id = [r for r in rows if r["id"].startswith(q.lower())]
        if by_id:
            return by_id[:1]
    whole = _compact(q)
    exact = [r for r in rows if _compact(r["name"]) == whole]
    if exact:
        return latest_per_name(exact)
    tokens = [_compact(t) for t in re.split(r"[\s/,]+", q) if _compact(t)]
    hits = [r for r in rows if all(t in _compact(r["name"]) for t in tokens)]
    return latest_per_name(hits)


def when(r: dict) -> str:
    """'today 4:15 PM', 'yesterday 9:02 AM' or 'Dec 2'."""
    if not r.get("last_active"):
        return "never active"
    t = dt.datetime.fromtimestamp(r["last_active"]).astimezone()
    days = (dt.date.today() - t.date()).days
    if days == 0:
        return f"today {config.clock(t)}"
    if days == 1:
        return f"yesterday {config.clock(t)}"
    return f"{t:%b} {t.day}"


def link(bridge_session_id: str | None) -> str | None:
    return f"https://claude.ai/code/{bridge_session_id}" if bridge_session_id else None


def _bridge_id(pid: int) -> str | None:
    try:
        return json.loads((CLAUDE_DIR / "sessions" / f"{pid}.json").read_text()).get("bridgeSessionId")
    except (OSError, ValueError):
        return None


def resume(r: dict, wait: float = 30) -> dict:
    """Restart one session from `sessions()`. Returns {"name", "already",
    "link"}: `already` when it was running, `link` once it has reconnected to
    claude.ai (None if it had not within `wait` seconds). Raises RuntimeError."""
    if r["running"]:
        return {"name": r["name"], "already": True, "link": link(_bridge_id(int(r["pid"])))}
    think.respawn_background(r["id"])
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(2)
        live = next((x for x in think.background_sessions(include_done=True)
                     if x.get("id") == r["id"] and x.get("pid")), None)
        if live and (bid := _bridge_id(int(live["pid"]))):
            return {"name": r["name"], "already": False, "link": link(bid)}
    return {"name": r["name"], "already": False, "link": None}


def outcome_text(res: dict) -> str:
    if res["already"]:
        head = f"{res['name']} is already running."
    else:
        head = f"Restarted {res['name']}."
    if res["link"]:
        return f"{head} It's connected on claude.ai: {res['link']}"
    return (f"{head} It hasn't reconnected to claude.ai yet; give it a minute, then "
            "open it there.")


MOVE_PROMPT = ("This conversation has just moved from Telegram to the Claude app, where the person "
               "will continue it through Remote Control. Their next messages arrive here, not on "
               "Telegram, and your replies no longer reach Telegram. Reply in one or two sentences "
               "that you are ready, with where things stand.")


def app_name(raw: str, fallback: str) -> str:
    """A background-session name from what the person typed or the topic's name."""
    name = re.sub(r"[^a-z0-9]+", "-", (raw or "").lower()).strip("-")[:40]
    return name or re.sub(r"[^a-z0-9]+", "-", fallback.lower()).strip("-")[:40] or "telegram"


def move_to_app(session_id: str, name: str, *, model: str | None = None,
                effort: str | None = None, wait: float = 30) -> dict:
    """Continue a Telegram topic's Claude conversation as a background session
    with Remote Control, so the person can pick it up on claude.ai or in the app.

    A Telegram turn is a `claude -p` process, which cannot join Remote Control,
    and claude.ai resuming its session id would put two writers on one
    transcript. `claude --bg --resume` continues the same session id under
    Claude's daemon instead, with the full conversation (verified 8 December
    2026: the resumed session recalled a word from the Telegram turn and
    connected on claude.ai). The caller detaches the topic first. Returns
    {"id", "name", "link"}; `link` is None if it had not connected within
    `wait` seconds. Raises RuntimeError.
    """
    r = think.launch_background(MOVE_PROMPT, name=name, cwd=str(config.ROOT), model=model,
                                effort=effort, remote_control=True, resume=session_id)
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(2)
        live = next((x for x in think.background_sessions(include_done=True)
                     if x.get("id") == r["id"] and x.get("pid")), None)
        if live and (bid := _bridge_id(int(live["pid"]))):
            return {"id": r["id"], "name": name, "link": link(bid)}
    return {"id": r["id"], "name": name, "link": None}
