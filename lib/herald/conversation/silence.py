"""An internal event that leaves nothing to say may end without a message.

A worker's report, a wake or a watch over a long run starts a turn that nobody
asked for. On the night of 24 December 2026 each of them ended in a message,
also when it said only that all was well. Such a turn may now end silently, if
it says so itself with `herald silent 'why'`. Nothing is guessed from an empty
or a short reply.

The bridge has the last word when the turn has ended (`verdict`). It is never
silent after a message from the user, whether that began the turn or reached it
on the way, nor when the turn failed, was told of a failure, or asks something.
Then the reply goes out as always. Either way the choice is kept on the turn's
row and in the debug trace.
"""
from __future__ import annotations

import json
import sys

from .. import db, jobs


def internal(payload: str | dict) -> bool:
    """Whether a journaled event was made by Herald and not by the user."""
    event = json.loads(payload) if isinstance(payload, str) else payload
    return bool((event.get("meta") or {}).get("agent_generation"))


def _users(con, root: str) -> bool:
    row = con.execute("SELECT payload FROM telegram_turns WHERE id=?", (root,)).fetchone()
    rest = con.execute("SELECT payload FROM telegram_turns WHERE parent_id=?", (root,)).fetchall()
    return row is None or not all(internal(r["payload"]) for r in (row, *rest))


def _bad_news(con, root: str, reports: list) -> list[str]:
    turn = con.execute("SELECT topic,created_at FROM telegram_turns WHERE id=?", (root,)).fetchone()
    marks = ",".join("?" * len(reports))
    workers = con.execute(f"""SELECT name,state FROM agent_jobs WHERE topic=? AND finished IS NOT NULL
        AND state NOT IN ('done','cancelled') AND suppressed=0
        AND (reviewed=? OR offered>=? OR id IN ({marks}))""", (turn["topic"], root, turn["created_at"], *reports)).fetchall()
    waits = con.execute("""SELECT target,outcome FROM waits WHERE bad=1 AND (turn=? OR turn IN
        (SELECT id FROM telegram_turns WHERE parent_id=?))""", (root, root)).fetchall()
    return [f"{r['name']}: {r['state']}" for r in workers] + [f"{r['target']}: {r['outcome']}" for r in waits]


def verdict(root: str | None, inbound, result) -> tuple[str | None, str | None]:
    """(reason to be silent, why a wish for it is overruled); both None if the
    turn did not ask."""
    if not root:
        return None, None
    with db.session() as con:
        row = con.execute("SELECT silent FROM telegram_turns WHERE id=?", (root,)).fetchone()
        wish = row and row["silent"]
        if not wish:
            return None, None
        if _users(con, root):
            return None, "the user wrote in this turn"
        if not result.ok:
            return None, "the turn did not end well"
        if "?" in (result.text or ""):
            return None, "it asks something"
        bad = _bad_news(con, root, inbound.meta.get("reports") or [])
    return (None, "it was told of a failure (" + "; ".join(bad)[:300] + ")") if bad else (wish, None)


def register(sub) -> None:
    p = sub.add_parser("silent", help="end a turn nobody asked for without a message, because there is nothing to tell",
        description="Only for a turn that began with an internal event: a worker's report, a wake or a watch. The reply is "
        "then kept from the user. It is sent anyway if the user wrote meanwhile, if something failed, or if it asks something.")
    p.add_argument("why", help="why the user need not hear of it; kept in the log and the debug trace")
    p.set_defaults(fn=command)


def command(args) -> int:
    try:
        root = jobs.scope().get("root")
        if not root or not args.why.strip():
            raise ValueError("Only a chat turn can end silently, and it says why")
        with db.session() as con:
            if _users(con, root):
                raise ValueError("The user wrote in this turn, so it gets an answer")
            con.execute("UPDATE telegram_turns SET silent=? WHERE id=? AND status='running'", (args.why.strip()[:500], root))
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print("This turn ends without a message unless something failed or it asks a question. Finish it now.")
    return 0
