"""Durable conversation work, saved before a surface acknowledges the request.

Rows hold the arriving event as an Inbound (lib/herald/surfaces/model.py);
rows written before surfaces existed hold a Telegram Update, which the core
still reads (`conversation.core.inbound_from_payload`). The table keeps its
first name.

The delivery outbox protects answers. This journal protects work that has not
answered yet. Native session IDs are checkpointed before tools run. Recovery
continues the transcript; it never replays recorded tool calls or approvals.
Private turns must never enter this journal.
"""
from __future__ import annotations

import json
import time
import uuid

from . import db, tgsessions

MAX_RECOVERIES = 3


def _payload(event) -> dict:
    """An Inbound as stored (its own dict), or a legacy Update as it is."""
    return event.to_dict() if hasattr(event, "to_dict") else dict(event)


def _meta(event) -> dict:
    return event.meta if hasattr(event, "meta") else {
        "turn_ids": event.get("_turn_ids", [])}


def receive(event, topic: str) -> str | None:
    with db.session() as con:
        return receive_in(con, event, topic)


def receive_in(con, event, topic: str) -> str | None:
    uid = getattr(event, "uid", None) if hasattr(event, "to_dict") else (
        f"update:{event['update_id']}" if event.get('update_id', -1) >= 0 else None)
    identifier = uid or f"local:{uuid.uuid4().hex}"
    payload = _payload(event)
    if "meta" in payload:
        payload["meta"] = {k: v for k, v in payload["meta"].items() if k != "cursor"}
    con.execute("""INSERT OR IGNORE INTO telegram_turns
        (id,topic,payload,created_at,updated_at) VALUES (?,?,?,?,?)""",
                (identifier, topic, json.dumps(payload), time.time(), time.time()))
    row = con.execute('SELECT status FROM telegram_turns WHERE id=?', (identifier,)).fetchone()
    return identifier if row['status'] in ('queued', 'running') else None


def begin(event, topic: str, snapshot: dict) -> str:
    ids = _meta(event).get('turn_ids') or [receive(event, topic)]
    ids = [i for i in ids if i]
    root = ids[0]
    payload = _payload(event)
    meta = {k: v for k, v in (payload.get("meta") or {}).items() if k not in ("recover", "cursor")}
    meta["turn_ids"] = ids
    payload["meta"] = meta
    with db.session() as con:
        con.execute("""UPDATE telegram_turns SET status='running',payload=?,snapshot=?,session_id=COALESCE(?,session_id),
            attempts=attempts+1,updated_at=?,error=NULL WHERE id=?""",
                    (json.dumps(payload), json.dumps(snapshot), snapshot.get('session_id'), time.time(), root))
        for child in ids[1:]:
            con.execute("UPDATE telegram_turns SET parent_id=?,status='attached' WHERE id=?", (root, child))
    _meta(event)['turn_ids'] = ids
    return root


def session(root: str, session_id: str, snapshot: dict, chat_id, message_ids=()) -> None:
    """`chat_id` is the scope message ids are unique in (Surface.scope)."""
    snapshot = dict(snapshot, session_id=session_id)
    with db.session() as con:
        con.execute('UPDATE telegram_turns SET session_id=?,snapshot=?,updated_at=? WHERE id=?',
                    (session_id, json.dumps(snapshot), time.time(), root))
        row = con.execute('SELECT topic FROM telegram_turns WHERE id=?', (root,)).fetchone()
        tgsessions.save(con, session_id, row['topic'], engine=snapshot.get('engine'),
                        model=snapshot.get('model'), turns=snapshot.get('turns', 0),
                        orientation=snapshot.get('orientation'))
        tgsessions.record(con, chat_id, message_ids, session_id)


def progress(root: str, chat_id, message_ids) -> None:
    ids = list(dict.fromkeys(i for i in message_ids if i))
    with db.session() as con:
        con.execute('UPDATE telegram_turns SET messages=? WHERE id=?', (json.dumps(ids), root))
        row = con.execute('SELECT session_id FROM telegram_turns WHERE id=?', (root,)).fetchone()
        if row and row['session_id']:
            tgsessions.record(con, chat_id, ids, row['session_id'])


def attach(root: str, ids: list[str]) -> bool:
    with db.session() as con:
        row = con.execute('SELECT status FROM telegram_turns WHERE id=?', (root,)).fetchone()
        if not row or row['status'] != 'running':
            return False
        for identifier in ids:
            con.execute("UPDATE telegram_turns SET parent_id=?,status='attached' WHERE id=? AND status='queued'",
                        (root, identifier))
    return True


def detach(ids: list[str]) -> None:
    with db.session() as con:
        for identifier in ids:
            con.execute("UPDATE telegram_turns SET parent_id=NULL,status='queued' WHERE id=? AND status='attached'", (identifier,))


def answer(root: str, result: dict, snapshot: dict) -> None:
    with db.session() as con:
        con.execute('UPDATE telegram_turns SET answer=?,snapshot=?,session_id=COALESCE(?,session_id),updated_at=? WHERE id=?',
                    (json.dumps(result), json.dumps(snapshot), result.get('session_id'), time.time(), root))


def finish_in(con, root: str, *, paused: bool = False) -> None:
    """Commit in the same transaction as queuing the answer, before network I/O."""
    if not paused:
        con.execute("""UPDATE agent_jobs SET acknowledged=? WHERE reviewed=? AND acknowledged IS NULL
                       AND EXISTS (SELECT 1 FROM telegram_turns WHERE id=? AND json_extract(answer,'$.ok')=1)""",
                    (time.time(), root, root))
    con.execute("""UPDATE telegram_turns SET status=?,payload='{}',answer=NULL,
        updated_at=? WHERE (id=? OR parent_id=?) AND status!='done'""",
                ('paused' if paused else 'done', time.time(), root, root))


def acknowledge(event) -> None:
    """Non-model messages are consumed; attached steering belongs to its root."""
    with db.session() as con:
        for identifier in _meta(event).get('turn_ids', []):
            con.execute("UPDATE telegram_turns SET status='done',payload='{}' WHERE id=? AND status='queued'",
                        (identifier,))


def pause(root: str, error: str) -> None:
    with db.session() as con:
        con.execute("UPDATE telegram_turns SET status='paused',error=?,updated_at=? WHERE id=? AND status!='done'",
                    (error[:500], time.time(), root))


def cancel(topic: str) -> None:
    with db.session() as con:
        con.execute("""UPDATE telegram_turns SET status='done',payload='{}',answer=NULL,
            updated_at=? WHERE topic=? AND status!='done'""", (time.time(), topic))


def supersede_paused(topic: str) -> None:
    with db.session() as con:
        con.execute("UPDATE telegram_turns SET status='done',payload='{}',answer=NULL WHERE topic=? AND status='paused'", (topic,))


def unfinished() -> list[dict]:
    with db.session() as con:
        return [dict(r) for r in con.execute("""SELECT * FROM telegram_turns
            WHERE parent_id IS NULL AND status IN ('queued','running','paused')
            ORDER BY created_at,id""")]


def coalesce_queued() -> None:
    """Rebuild albums/split pastes if the daemon died during their short timer."""
    from .conversation.core import inbound_from_payload, merge
    rows = [r for r in unfinished() if r['status'] == 'queued' and not r['attempts']]
    events = {}
    for r in rows:
        try:
            events[r['id']] = inbound_from_payload(r['payload'])
        except Exception:  # noqa: BLE001 -- an unreadable row recovers alone
            events[r['id']] = None
    used = set()
    for row in rows:
        event = events.get(row['id'])
        if row['id'] in used or event is None:
            continue
        if event.meta.get('approval_session') or event.meta.get('wake'):
            continue  # Never merge an approval answer into somebody else's paste.
        group = [row]
        if event.group:
            group += [r for r in rows if r['id'] != row['id'] and r['topic'] == row['topic']
                      and events.get(r['id']) is not None and events[r['id']].group == event.group]
            merged = merge([events[r['id']] for r in group])
        elif len(event.text or '') >= 3800 and not (event.text or '').startswith('/'):
            last = row
            for candidate in rows[rows.index(row) + 1:]:
                if candidate['topic'] != row['topic']:
                    continue
                other = events.get(candidate['id'])
                ct = (other.text if other else '') or ''
                if (other is None or other.meta.get('approval_session') or other.meta.get('wake')
                        or candidate['created_at'] - last['created_at'] > 2.5 or not ct or ct.startswith('/')
                        or other.attachments or other.group):
                    break
                group.append(candidate)
                last = candidate
                if len(ct) < 3800:
                    break
            merged = merge([events[r['id']] for r in group], join_text=True)
        else:
            continue
        if len(group) < 2:
            continue
        merged.meta['turn_ids'] = [r['id'] for r in group]
        merged.meta.pop('cursor', None)
        with db.session() as con:
            con.execute('UPDATE telegram_turns SET payload=? WHERE id=?', (json.dumps(merged.to_dict()), row['id']))
            for child in group[1:]:
                con.execute("UPDATE telegram_turns SET parent_id=?,status='attached' WHERE id=?", (row['id'], child['id']))
        used.update(r['id'] for r in group)


def recovery_payload(row: dict) -> dict:
    """The interrupted event, every journal id it now covers, and the steering
    that arrived for it before the interruption (as stored payloads)."""
    payload = json.loads(row['payload'])
    with db.session() as con:
        children = [dict(r) for r in con.execute(
            "SELECT id,payload FROM telegram_turns WHERE parent_id=? AND status='attached' ORDER BY created_at,id", (row['id'],))]
    original_ids = (payload.get('meta') or {}).get('turn_ids') or payload.get('_turn_ids', [])
    # Parts already merged into the root are not additional steering.
    followups = list((payload.get('meta') or {}).get('recovery_followups') or payload.get('_recovery_followups') or [])
    followups += [json.loads(c['payload']) for c in children if c['id'] not in original_ids]
    return {"event": payload, "turn_ids": [row['id']] + [c['id'] for c in children], "followups": followups}


def get(root: str) -> dict | None:
    with db.session() as con:
        row = con.execute('SELECT * FROM telegram_turns WHERE id=?', (root,)).fetchone()
        return dict(row) if row else None
