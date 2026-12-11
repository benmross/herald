"""Record each tool call of a turn for a native client (see tgapi.native()).

Telegram shows a turn's tool calls as lines in one edited status message. A
native client can show each call in full: the command, its output, its state
and duration. think.py emits that as "tool_detail" progress (already redacted
and truncated); this keeps it where the client's gateway can read it.

Rows older than `telegram.log_days` are pruned with the Telegram log. Never
called for a private topic. Recording never raises: a turn must not fail
because its tool log could not be written.
"""
from __future__ import annotations

import json
import sys
import time

from . import db


def record(chat_id: int, thread_id: int | None, turn: str, detail: str) -> None:
    try:
        info = json.loads(detail)
        tool = str(info.get("id") or "")
        if not tool:
            return
        def text(value):
            if value is None:
                return None
            return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        with db.session() as con:
            con.execute(
                """INSERT INTO native_tools
                   (chat_id, thread_id, turn, tool_id, name, input, output, state, started, ms)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(turn, tool_id) DO UPDATE SET
                     name = coalesce(excluded.name, name),
                     input = coalesce(excluded.input, input),
                     output = coalesce(excluded.output, output),
                     state = coalesce(excluded.state, state),
                     ms = coalesce(excluded.ms, ms)""",
                (chat_id, thread_id, turn, tool, info.get("name"), text(info.get("input")),
                 text(info.get("output")), info.get("state"), time.time(), info.get("ms")))
            con.commit()
    except Exception as exc:  # noqa: BLE001
        print(f"tool detail not recorded ({type(exc).__name__})", file=sys.stderr)


def prune(days: int) -> int:
    if days <= 0:
        return 0
    try:
        with db.session() as con:
            cur = con.execute("DELETE FROM native_tools WHERE started < ?",
                              (time.time() - days * 86400,))
            con.commit()
            return cur.rowcount
    except Exception:  # noqa: BLE001
        return 0
