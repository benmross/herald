"""Durable lifetimes and answers for dedicated red-action requests.

The bridge queues an answer for the original session, never executes an action.
Legacy approvals without this metadata retain their existing behavior.
"""
from __future__ import annotations

import json
import os
import time

from . import db


def prepare(approval_id: int, timeout: int, *, wait: bool = False) -> None:
    if not 1 <= timeout <= 604800:
        raise ValueError('approval lifetime must be between 1 second and 7 days')
    with db.session() as con:
        from . import questions
        token = questions._process_token(os.getpid()) if wait else None
        con.execute('INSERT INTO approval_waits(approval_id,expires_at,waiter) VALUES (?,?,?)',
                    (approval_id, time.time() + timeout, token))


def sent(approval_id: int, chat: int, thread: int | None, message: int) -> None:
    from . import notify
    own = notify._own_topic_thread(chat)
    topic = f'{chat}:{thread or "main"}'
    with db.session() as con:
        rows = con.execute("SELECT session_id FROM telegram_turns WHERE topic=? AND status='running' "
                           'AND session_id IS NOT NULL', (topic,)).fetchall()
        session = rows[0][0] if own is not None and notify._resolve(own) == thread and len(rows) == 1 else None
        con.execute('UPDATE approval_waits SET chat_id=?,thread_id=?,message_id=?,session_id=? WHERE approval_id=?',
                    (chat, thread, message, session, approval_id))


def expire(approval_id: int | None = None) -> None:
    from . import private
    if private.active():
        return  # Read-only callers compute effective expiry without saving it.
    with db.session() as con:
        con.execute("UPDATE approvals SET state='expired' WHERE state='pending' AND id IN "
                    '(SELECT approval_id FROM approval_waits WHERE expires_at<=? AND (? IS NULL OR approval_id=?))',
                    (time.time(), approval_id, approval_id))


def waiting(approval_id: int):
    """The command owns the answer until it exits, including execution after a tap."""
    from . import questions
    token = questions._process_token(os.getpid())
    with db.session() as con:
        con.execute('UPDATE approval_waits SET waiter=? WHERE approval_id=?', (token, approval_id))


def ready() -> list[dict]:
    from . import questions
    expire()
    with db.session() as con:
        rows = con.execute("SELECT w.*,a.state FROM approval_waits w JOIN approvals a ON a.id=w.approval_id "
                           "WHERE w.delivered=0 AND w.session_id IS NOT NULL AND a.state IN ('approved','denied')").fetchall()
    return [dict(row) for row in rows if not questions.waiter_alive(row['waiter'])]


def matches(approval_id: int, message: dict) -> bool:
    with db.session() as con:
        row = con.execute('SELECT * FROM approval_waits WHERE approval_id=?', (approval_id,)).fetchone()
    # Legacy cards did not save delivery coordinates.
    return row is None or (row['chat_id'] == (message.get('chat') or {}).get('id')
                           and row['thread_id'] == (message.get('message_thread_id') or None)
                           and row['message_id'] == message.get('message_id'))


def queue(row: dict, update: dict | None) -> bool:
    """Persist the answer and consume its delivery together, once across restarts."""
    identifier = f"approval:{row['approval_id']}"
    with db.session() as con:
        won = con.execute('UPDATE approval_waits SET delivered=1 WHERE approval_id=? AND delivered=0 '
                          'AND EXISTS(SELECT 1 FROM approvals WHERE id=? AND state=?)',
                          (row['approval_id'], row['approval_id'], row['state'])).rowcount
        if not won:
            return False
        if update is not None:
            update['_turn_ids'] = [identifier]
            topic = f"{row['chat_id']}:{row['thread_id'] or 'main'}"
            con.execute('INSERT INTO telegram_turns(id,topic,payload,created_at,updated_at) VALUES(?,?,?,?,?)',
                        (identifier, topic, json.dumps(update), time.time(), time.time()))
    return True
