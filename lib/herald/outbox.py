"""Retain completed replies across outages and restarts, on any surface.

A job is (surface, op, payload): `send` and `edit` carry an Address or
MessageRef and a serialised Outbound, `progress` a turn's final progress
state, and `bot` a raw Telegram Bot API call (rows queued before surfaces
existed, migrated from `telegram_outbox`). The surface carries each job out
(`Surface.deliver_queued`), so a job written by one process can be delivered
by the daemon, and a surface that needs its daemon (the app) receives jobs
written while it was down.

Only text delivery is retried here, never tools, model turns or approvals.
Most platforms have no send idempotency key: an ambiguous network timeout can
still duplicate an accepted message. Order within one conversation and
confirmed successes are preserved, and a rejection is retained for
inspection rather than retried. Private conversations never enter this table.
"""
from __future__ import annotations

import json
import sys
import time

from . import db, tgsessions

OPS = ("send", "edit", "progress", "bot")


def enqueue(surface: str, op: str, payload: dict, *, topic: str | None = None,
            session_id: str | None = None, key: str | None = None) -> int:
    with db.session() as con:
        return enqueue_in(con, surface, op, payload, topic=topic, session_id=session_id, key=key)


def enqueue_in(con, surface: str, op: str, payload: dict, *, topic: str | None = None,
               session_id: str | None = None, key: str | None = None) -> int:
    """Queue in the caller's transaction, including a turn-completion commit."""
    if op not in OPS:
        raise ValueError("Only messages, edits and progress may be queued")
    row = con.execute("""
            INSERT INTO outbox (created_at, surface, op, topic, payload, session_id, dedupe_key)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(dedupe_key) DO UPDATE SET payload=excluded.payload
            RETURNING id
    """, (db.now(), surface, op, topic, json.dumps(payload), session_id, key)).fetchone()
    return row[0]


def _surface(name: str):
    from . import surfaces
    return surfaces.get(name)


def deliver(identifier: int, surface=None):
    """Carry out one job now. Returns the refs it produced, [] for an edit
    that landed, or None when it did not land (or was not due)."""
    from .surfaces import SurfaceError
    now = time.time()
    with db.session() as con:
        # Claim before doing I/O; no database lock is held during a request.
        # A crashed worker's lease expires, so restart recovery needs no reset.
        row = con.execute("""
            UPDATE outbox SET next_attempt=?, attempts=attempts+1
            WHERE id=? AND state='pending' AND next_attempt<=?
              AND (op NOT IN ('send','bot') OR topic IS NULL OR NOT EXISTS (
                SELECT 1 FROM outbox older
                WHERE older.id<outbox.id AND older.state='pending'
                  AND older.op IN ('send','bot') AND older.surface=outbox.surface
                  AND older.topic IS outbox.topic))
            RETURNING *
        """, (now + 300, identifier, now)).fetchone()
    if row is None:
        return None
    payload = json.loads(row["payload"])
    try:
        target = surface if surface is not None and surface.name == row["surface"] else _surface(row["surface"])
        result = target.deliver_queued(row["op"], payload)
    except SurfaceError as exc:
        with db.session() as con:
            if exc.transient:
                delay = max(exc.retry_after or 0, min(300, 5 * 2 ** min(row["attempts"], 6)))
                con.execute("UPDATE outbox SET next_attempt=?, last_error=? WHERE id=?",
                            (time.time() + delay, str(exc)[:200] or "transient", identifier))
            else:
                con.execute("UPDATE outbox SET state='failed', last_error=? WHERE id=?",
                            (str(exc)[:200] or "rejected", identifier))
                print(f"{row['surface']} delivery {identifier}: permanent rejection; retained for inspection",
                      file=sys.stderr, flush=True)
        return None
    except KeyError:
        # The surface is not available in this install any more. Keep the job.
        with db.session() as con:
            con.execute("UPDATE outbox SET next_attempt=?, last_error=? WHERE id=?",
                        (time.time() + 3600, "surface unavailable", identifier))
        return None
    refs = result if isinstance(result, list) else []
    with db.session() as con:
        if row["session_id"] and refs:
            by_scope: dict = {}
            for ref in refs:
                try:
                    scope = target.scope(ref.address)
                except Exception:  # noqa: BLE001
                    scope = ref.address.chat
                by_scope.setdefault(scope, []).append(ref.id)
            for scope, ids in by_scope.items():
                tgsessions.record(con, scope, ids, row["session_id"])
        con.execute("DELETE FROM outbox WHERE id=?", (identifier,))
    return refs


def retry(surface=None, *, names: list[str] | None = None) -> None:
    """Deliver whatever is due, for every surface this process runs (or `names`)."""
    with db.session() as con:
        rows = con.execute(
            "SELECT id, surface FROM outbox WHERE state='pending' AND next_attempt<=? ORDER BY id LIMIT 20",
            (time.time(),)).fetchall()
    for row in rows:
        if names is not None and row["surface"] not in names:
            continue
        deliver(row["id"], surface)


def pending(surface: str | None = None) -> int:
    with db.session() as con:
        if surface:
            return con.execute("SELECT count(*) FROM outbox WHERE state='pending' AND surface=?",
                               (surface,)).fetchone()[0]
        return con.execute("SELECT count(*) FROM outbox WHERE state='pending'").fetchone()[0]
