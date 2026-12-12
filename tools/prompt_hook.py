#!/usr/bin/env python3
"""UserPromptSubmit hook: give sessions Herald did not start what its own
surfaces give every turn.

A Telegram or app turn arrives with the local time it was sent, what moved in
the ledger since the conversation's last message, and, on a new session, the
orientation card. A session started by another interface (T3 Code, since
11 December 2026) gets none of that: the person types straight into the
engine. This hook adds the same context to each prompt of such a session.

It runs only when one of `sessions.prompt_context_env` is set in the
session's environment (T3 Code sets T3CODE_HOME for every agent it runs), so
Herald's own turns, which already carry this context, are untouched. State
per session (the ledger fingerprint of its last prompt) lives in
$HERALD_HOME/run/prompt-context/. It fails open: any error and the prompt goes
through as typed.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))


def main() -> int:
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return 0
    try:
        from herald import config
        names = config.get("sessions.prompt_context_env") or []
        if not any(os.environ.get(n) for n in names):
            return 0
        sid = re.sub(r"[^A-Za-z0-9_-]", "", str(event.get("session_id") or ""))[:80]
        if not sid:
            return 0
        state_dir = config.HOME / "run" / "prompt-context"
        state_dir.mkdir(parents=True, exist_ok=True)
        path = state_dir / f"{sid}.json"
        state = json.loads(path.read_text()) if path.exists() else {}
        now = dt.datetime.now(config.tz())
        parts = [f"Sent {now.strftime('%A, %B')} {now.day}, {now.year}, "
                 f"{config.clock(now)} {now.tzname()}."]
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from cycles import _snapshot as snapshot
        from herald import db, changes
        with db.session() as con:
            if not state:
                parts.append(snapshot.orientation(con))
            changes.scan_documents(con)
            text, fingerprint = snapshot.delta(con, state.get("pulse"))
        if text and state:
            parts.append(text)
        path.write_text(json.dumps({"pulse": fingerprint, "last": now.timestamp()}))
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                 "additionalContext": "\n\n".join(parts)}}))
    except Exception as exc:  # noqa: BLE001 -- never block a prompt
        print(f"prompt context unavailable ({type(exc).__name__})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
