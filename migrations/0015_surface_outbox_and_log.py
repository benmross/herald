"""Move queued Telegram replies into the surface outbox and label the message log.

Before surfaces, completed replies waiting out an outage sat in
`telegram_outbox` as raw Bot API calls. The outbox is now one table for every
surface. Pending and failed rows are copied into it as `bot` jobs for the
Telegram surface, which carries them out exactly as before (same method,
params and plain-text fallback); the originals stay in `telegram_outbox`,
marked `migrated`, so nothing is lost if this needs undoing. The message log
gains a `surface` column, and every existing row is Telegram's.
"""
import json

from herald import db

DESCRIPTION = "copy queued Telegram replies into the surface outbox; label the message log by surface"


def _schema(con, table: str) -> None:
    start = db.SCHEMA.index(f"CREATE TABLE IF NOT EXISTS {table}")
    con.execute(db.SCHEMA[start:db.SCHEMA.index(";", start) + 1])


def apply(con) -> str:
    _schema(con, "outbox")
    con.execute("CREATE INDEX IF NOT EXISTS idx_outbox_due ON outbox (state, next_attempt, id)")
    cols = {row[1] for row in con.execute("PRAGMA table_info(telegram_log)")}
    labelled = 0
    if cols and "surface" not in cols:
        con.execute("ALTER TABLE telegram_log ADD COLUMN surface TEXT NOT NULL DEFAULT 'telegram'")
        labelled = con.execute("SELECT count(*) FROM telegram_log").fetchone()[0]
    moved = 0
    exists = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_outbox'").fetchone()
    if exists:
        names = ("id", "created_at", "method", "params", "fallback", "session_id", "attempts",
                 "next_attempt", "state", "last_error")
        rows = [dict(zip(names, r)) for r in con.execute(
            f"SELECT {', '.join(names)} FROM telegram_outbox WHERE state IN ('pending','failed') ORDER BY id")]
        for row in rows:
            params = json.loads(row["params"])
            chat, thread = params.get("chat_id"), params.get("message_thread_id")
            topic = f"{chat}:{thread or 'main'}" if row["method"] == "sendMessage" and chat is not None else None
            key = f"migrated-telegram-outbox:{row['id']}"
            if con.execute("SELECT 1 FROM outbox WHERE dedupe_key=?", (key,)).fetchone():
                continue
            con.execute(
                "INSERT INTO outbox (created_at, surface, op, topic, payload, session_id, dedupe_key, "
                "attempts, next_attempt, state, last_error) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (row["created_at"], "telegram", "bot", topic,
                 json.dumps({"method": row["method"], "params": params, "fallback": row["fallback"]}),
                 row["session_id"], key, row["attempts"], row["next_attempt"], row["state"], row["last_error"]))
            con.execute("UPDATE telegram_outbox SET state='migrated' WHERE id=?", (row["id"],))
            moved += 1
    return (f"{moved} queued Telegram repl{'y' if moved == 1 else 'ies'} moved to the surface outbox; "
            f"{labelled} log rows labelled telegram")
