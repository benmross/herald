#!/usr/bin/env python3
"""PostToolUse hook: tell a Claude session when its context is nearly full.

With automatic compaction off, a session that fills its context window stops
dead with "Prompt is too long" and every later message fails. On 3 December
2026 a session building Bubble Wrapped died that way at 976,196 of 1,000,000
tokens, in the middle of a self-test, and the user had to ask another session
to reconstruct a brief for a successor. The same happened on 30 November.

After each tool call this reads the newest usage figure from the session's own
transcript (the tail of the file, so it costs a few milliseconds) and, the
first time the context passes `handoff.warn` and again at `handoff.urgent` of
`handoff.window_tokens`, adds a note to the session's context: finish the step
in hand, write a brief, and run `herald handoff`. It says each thing once per
session (state in $HERALD_HOME/run/handoff/), and it fails open: any error
and the tool result goes through untouched.

Telegram turns get different advice: the user starts a fresh topic session with
/new, which carries the last turns over.

It also delivers device alerts. `herald devices watch` (lib/herald/devices.py,
every two minutes) leaves one in `$HERALD_HOME/run/alerts/` for each session
that owns a process stuck in a wedged GPU driver; on 3 December 2026 the
Legion's driver wedged for two hours and no session knew. After the owning
session's next tool call this hook adds the alert to its context once and marks
it read. The session is found the way `herald devices claim` names it
(`HOLDER_VARS`, kept equal to devices.HOLDER_VARS by a test) or by the hook
event's session id. This lives here rather than in tools/guard.py because the
guard is the safety check and is self-protected; this hook already runs after
every tool call on Claude and Codex, already speaks additionalContext, and
cannot block anything. With no alerts directory the cost is one stat.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import pathlib
import sys

DEFAULTS = {"window_tokens": 1_000_000, "warn": 0.80, "urgent": 0.92}

# The variables that name a session, in devices.HOLDER_VARS's order. Copied
# rather than imported so this hook loads nothing from the herald package.
HOLDER_VARS = ("HERALD_SESSION_LABEL", "HERALD_TOPIC", "HERALD_TELEGRAM_TOPIC",
               "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_SESSION_ID",
               "CODEX_THREAD_ID")
# What a hook event's own session id may have been recorded as.
SESSION_ID_VARS = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "CODEX_THREAD_ID",
                   "CODEX_SESSION_ID")


def _home() -> pathlib.Path:
    return pathlib.Path(os.environ.get("HERALD_HOME", "~/.herald")).expanduser()


def _settings() -> dict:
    root = pathlib.Path(__file__).resolve().parents[1]
    out = dict(DEFAULTS)
    for path in (root / "config" / "defaults.json", _home() / "config.json"):
        try:
            out.update({k: v for k, v in (json.loads(path.read_text()).get("handoff") or {}).items()
                        if not k.startswith("_")})
        except (OSError, ValueError):
            continue
    return out


def used_tokens(transcript: str, tail_bytes: int = 400_000) -> int:
    """Context size of the newest main-thread assistant message in the transcript."""
    with open(transcript, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - tail_bytes))
        lines = f.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        if '"usage"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") != "assistant" or d.get("isSidechain"):
            continue
        u = (d.get("message") or {}).get("usage") or {}
        total = (u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                 + u.get("cache_creation_input_tokens", 0))
        if total:
            return total
    return 0


def advice(level: str, used: int, window: int, telegram: bool) -> str:
    pct = round(100 * used / window)
    if telegram:
        return (f"Context is {pct}% full ({used:,} of {window:,} tokens). Finish what you are "
                "doing, record anything durable in the ledger, and tell the user in one line that "
                "this topic is near its limit and /new will start a fresh session that carries "
                "the last turns over.")
    head = (f"Context is {pct}% full ({used:,} of {window:,} tokens). Automatic compaction is "
            "off, so at 100% this session stops and every later message fails.")
    if level == "urgent":
        return (head + " Hand off now: do not start new work. Commit and push, record state in the "
                "ledger, write the brief (what was asked, what is done and verified, what is left, "
                "open questions, files and branches, what not to repeat) to a file, and run "
                "`herald handoff --brief <file> --name <short-name>`. Then tell the user the "
                "successor's name.")
    return (head + " Finish the step in hand, then hand off rather than starting something "
            "large: commit and push, write a brief for a successor (what was asked, what is done "
            "and verified, what is left, open questions, files and branches, what not to repeat) "
            "and run `herald handoff --brief <file> --name <short-name>`. If the remaining work "
            "is small enough to finish well inside the window, finish it instead.")


def _alert_file(home: pathlib.Path, holder: str) -> pathlib.Path:
    return home / "run" / "alerts" / (hashlib.sha256(holder.encode()).hexdigest()[:20] + ".json")


def session_alerts(event: dict) -> str:
    """Unread device alerts addressed to this session, marked read as they are
    returned. A private session writes nothing, so it is skipped."""
    if os.environ.get("HERALD_PRIVATE") == "1":
        return ""
    home = _home()
    if not (home / "run" / "alerts").is_dir():
        return ""
    holders = [f"{v.lower()}={os.environ[v][:24]}" for v in HOLDER_VARS if os.environ.get(v)]
    sid = str(event.get("session_id") or "")
    if sid:
        holders += [f"{v.lower()}={sid[:24]}" for v in SESSION_ID_VARS]
    stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    keys, texts = set(), []
    for holder in dict.fromkeys(holders):
        path = _alert_file(home, holder)
        if not path.exists():
            continue
        with open(path, "r+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            rows = json.loads(f.read() or "[]")
            fresh = [r for r in rows if not r.get("read")]
            if not fresh:
                continue
            for r in fresh:
                r["read"] = stamp
            f.seek(0)
            f.truncate()
            f.write(json.dumps(rows, indent=1))
        for r in fresh:
            if r.get("key") not in keys and r.get("text"):
                keys.add(r.get("key"))
                texts.append(str(r["text"]))
    return "\n\n".join(texts)


def context_note(event: dict) -> str:
    transcript = event.get("transcript_path")
    session = event.get("session_id") or "unknown"
    if not transcript or not os.path.exists(transcript):
        return ""
    cfg = _settings()
    window = int(cfg["window_tokens"])
    used = used_tokens(transcript)
    if not used:
        return ""
    level = ("urgent" if used >= cfg["urgent"] * window
             else "warn" if used >= cfg["warn"] * window else None)
    if level is None:
        return ""
    state_dir = _home() / "run" / "handoff"
    state_dir.mkdir(parents=True, exist_ok=True)
    state = state_dir / f"{session}.json"
    said = json.loads(state.read_text()) if state.exists() else []
    if level in said:
        return ""
    said.append(level)
    state.write_text(json.dumps(said))
    return advice(level, used, window, bool(os.environ.get("HERALD_TELEGRAM_TOPIC")))


def main() -> int:
    # Fail open throughout: never block or alter a tool result.
    try:
        event = json.load(sys.stdin)
    except Exception as exc:  # noqa: BLE001
        print(f"context_hook: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 0
    notes = []
    for step in (session_alerts, context_note):
        try:
            text = step(event)
        except Exception as exc:  # noqa: BLE001
            print(f"context_hook: {step.__name__}: {type(exc).__name__}: {exc}", file=sys.stderr)
            continue
        if text:
            notes.append(text)
    if notes:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                                 "additionalContext": "\n\n".join(notes)}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
