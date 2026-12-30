"""Bring every past conversation into the app's store, in its real thread. Idempotent.

Ported from the Herald Native gateway's importer and history reader
(projects/herald-companion-ios/Server). Sources, oldest first:

- transcripts of recorded Telegram engine sessions, for turns before the
  Telegram log begins (user text and each turn's final answer only, redacted).
  A session mapped to a forum topic goes to that thread; one recorded before
  topics were tracked goes to "Earlier Telegram".
- telegram_log rows of the forum chat (sent and received messages with text,
  their final edited text, deletions, topic renames). Real Telegram message
  ids are kept, so a reply to an imported message still finds its session.
- the old app's chat.db topics that were not Telegram imports, read-only.

Never imported: private rows (they have no text; private sessions are never
booked in `runs` or `telegram_sessions`), and anything belonging to a session
whose tool calls touched CMSC132 files (touched_course); for the Telegram log
that means every message telegram_messages files under such a session. Each
imported message carries a `src` key, so a second run adds only what is new.
Message ids at or above the store's id base are its own and are never
re-imported from the log.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import pathlib
import re
import sqlite3
import time
from functools import lru_cache
from pathlib import Path

from .store import GENERAL, file_kind, html_to_plain, image_size, preview

MAX_TEXT = 100_000
APP_PROMPT = "This is an ordinary, recorded Herald Apple app conversation."
# The bridge's wrapper before 10 September 2026: preamble, "---", the message.
_EARLY = re.compile(r"^This message arrived from \w+ over Telegram\..*?\n---\n+", re.S)
_INTERRUPTED = re.compile(r"^\[Request interrupted by user[^\]]*\]$")
_COURSE = re.compile(r"(?i)cmsc[\s_-]*132")

PROGRESS_PREFIXES = ("<i>working ·", "<i>done ·", "<i>stopped ·", "<b>Subagent")
APP_KINDS = {"user": "user", "done": "reply", "commentary": "interim", "interim": "interim",
             "notice": "system", "error": "reply", "interrupted": "system", "stopped": "system"}


def epoch(ts, fallback=0.0) -> float:
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return fallback


def _herald_sources():
    from ... import db, tgtopics
    log_rows = [dict(r) for r in db.query("SELECT * FROM telegram_log ORDER BY id")
                if (dict(r).get("surface") or "telegram") == "telegram"]
    row = db.query("SELECT cursor FROM collector_state WHERE collector='telegram'")
    state = json.loads(row[0][0]) if row and row[0][0] else {}
    names = {k: tgtopics.base_name(v.get("topic_name") or "") for k, v in state.get("threads", {}).items()}
    found = collect()
    owners = {}
    for r in db.query("SELECT chat_id, message_id, session_id FROM telegram_messages"):
        owners[(r[0], r[1])] = r[2]
    return log_rows, names, found, owners


def run(store, *, chat_db: Path | None = None, sources=None, course=None, parse=None, safe=None) -> dict:
    """Import into `store`. `sources` = (log_rows, names, found, owners) for tests;
    `course(path)`, `parse(path)` and `safe(text)` default to history.py's."""
    from ... import tgtext
    course = course or touched_course
    parse = parse or globals()["parse"]
    safe = safe or globals()["safe"]
    log_rows, names, found, owners = sources if sources is not None else _herald_sources()
    chat, user = store.chat_id, store.user_id
    base = store.id_base
    counts = dict(topics_created=0, topics_named=0, telegram_messages=0, telegram_edits=0, telegram_deleted=0,
                  telegram_updated=0, telegram_skipped_course=0, telegram_skipped_private=0, transcript_sessions=0,
                  transcript_messages=0, sessions_skipped_course=0, sessions_skipped_missing=0,
                  app_topics=0, app_messages=0, already_present=0)

    # Sessions whose tool calls touched CMSC132 files are excluded whole.
    restricted = set()
    for s in found:
        if s.get("path") and Path(s["path"]).is_file() and course(Path(s["path"])):
            restricted.add(s["sid"])
    counts["sessions_skipped_course"] = len(restricted)

    # Topic names: the bridge's records, then renames in the log (newest wins).
    thread_names: dict[int, str] = {}
    for key, name in names.items():
        c, _, t = key.partition(":")
        if c == str(chat) and t.isdigit() and name:
            thread_names[int(t)] = name

    # ---- Telegram log
    messages: dict[int, dict] = {}
    first_log = None
    for r in log_rows:
        if r.get("chat_id") != chat:
            continue
        when = epoch(r["ts"])
        first_log = when if first_log is None else min(first_log, when)
        if r.get("private"):
            counts["telegram_skipped_private"] += 1
            continue
        extra = json.loads(r["extra"]) if r.get("extra") else {}
        mid, method = r.get("message_id"), r["method"]
        if method == "editForumTopic" and r.get("ok") and extra.get("name") and r.get("thread_id"):
            from ... import tgtopics
            thread_names[int(r["thread_id"])] = tgtopics.base_name(extra["name"])
            continue
        if not mid or mid >= base:
            continue
        thread = r.get("thread_id") or GENERAL
        if r["direction"] == "in" and method == "message":
            if extra.get("from") != user:
                continue
            text = r.get("text") or ""
            media = extra.get("media") or []
            note = ""
            if extra.get("file"):
                note = "File: " + extra["file"]
            elif media:
                note = {"photo": "Photo", "location": "Location", "voice": "Voice message",
                        "audio": "Audio", "video": "Video"}.get(media[0], media[0].title())
            plain = safe(text) if text else ""
            body = plain + (("\n\n" if plain else "") + "[" + note + "]" if note else "")
            if not body:
                continue
            messages[mid] = dict(id=mid, thread=thread, date=when, from_bot=0, plain=body,
                                 text_html=html.escape(body, quote=False), kind="user",
                                 reply_to=extra.get("reply_to_message_id"), src=f"tg:{mid}")
        elif r["direction"] == "out" and r.get("ok"):
            text = r.get("text") or ""
            is_html = extra.get("parse_mode") == "HTML"
            if method in ("sendMessage", "sendDocument", "sendPhoto", "sendVideo"):
                text_html = safe(text) if is_html else html.escape(safe(text), quote=False)
                if extra.get("file"):
                    text_html += ("\n\n" if text_html else "") + "<i>File: " + html.escape(extra["file"]) + "</i>"
                if not text_html:
                    continue
                messages[mid] = dict(id=mid, thread=thread, date=when, from_bot=1, text_html=text_html,
                                     plain=html_to_plain(text_html), kind="reply",
                                     buttons_seen=bool(extra.get("buttons")), src=f"tg:{mid}")
            elif method == "editMessageText" and mid in messages and text:
                m = messages[mid]
                m["text_html"] = safe(text) if is_html else html.escape(safe(text), quote=False)
                m["plain"] = html_to_plain(m["text_html"])
                m["edit_date"] = when
                m["edits"] = m.get("edits", 0) + 1
                counts["telegram_edits"] += 1
            elif method == "deleteMessage" and mid in messages:
                messages[mid].update(deleted=1, plain=None, text_html=None)
                counts["telegram_deleted"] += 1
    for m in messages.values():
        if m["from_bot"]:
            if (m.get("text_html") or "").startswith(PROGRESS_PREFIXES):
                m["kind"] = "progress"
            elif m.get("buttons_seen"):
                m["kind"] = "request"
        m.pop("buttons_seen", None)
        m.pop("edits", None)

    # ---- transcripts before the log began
    cutoff = first_log or time.time()
    earlier: list[dict] = []
    for s in found:
        sid, path = s["sid"], s.get("path")
        if sid in restricted:
            continue
        if not path or not Path(path).is_file():
            counts["sessions_skipped_missing"] += 1
            continue
        if s.get("engine") not in ("claude", "codex", "kiro"):
            continue
        key = s.get("topic") or ""
        c, _, t = key.partition(":")
        thread = None
        if c == str(chat):
            thread = GENERAL if t == "main" else int(t) if t.isdigit() else None
        took = False
        for n, turn in enumerate(parse(Path(path))):
            ts = epoch(turn["ts"], 0.0)
            if not ts or ts >= cutoff:
                continue
            took = True
            earlier.append(dict(thread=thread, date=ts, from_bot=0, plain=turn["user"],
                                text_html=html.escape(turn["user"], quote=False), kind="user",
                                src=f"tx:{sid}:{n}:u"))
            if turn.get("reply"):
                earlier.append(dict(thread=thread, date=epoch(turn["reply_ts"], ts) or ts, from_bot=1,
                                    plain=turn["reply"], markdown=turn["reply"],
                                    text_html=tgtext.to_html(turn["reply"]), kind="reply",
                                    src=f"tx:{sid}:{n}:r"))
        counts["transcript_sessions"] += took

    touched: set[int] = set()
    with store.lock:
        store.bulk = True
        db = store.db
        db.execute("BEGIN")
        try:
            def exists(m) -> bool:
                if m.get("id") is not None and db.execute("SELECT 1 FROM messages WHERE id=?", (m["id"],)).fetchone():
                    return True
                return bool(db.execute("SELECT 1 FROM messages WHERE src=?", (m["src"],)).fetchone())

            def topic(thread, name=None, created=None, imported=False):
                row = db.execute("SELECT name FROM topics WHERE thread=?", (thread,)).fetchone()
                if not row:
                    store._ensure_topic(thread, name, created=created, imported=imported)
                    db.execute("UPDATE topics SET read_id=? WHERE thread=?", (2 ** 62, thread))
                    counts["topics_created"] += 1
                elif name and row[0] != name and (row[0] == f"Topic {thread}" or (
                        thread == store.updates_thread and row[0] == "Updates")):
                    db.execute("UPDATE topics SET name=? WHERE thread=?", (name, thread))
                    counts["topics_named"] += 1

            # Earlier transcripts: negative ids, oldest lowest, below anything present.
            if any(m["thread"] is None for m in earlier):
                key = store._meta("earlier_thread")
                if key is None:
                    key = store._new_id()
                    store._set_meta("earlier_thread", key)
                topic(int(key), "Earlier Telegram", created=min(m["date"] for m in earlier), imported=True)
                for m in earlier:
                    if m["thread"] is None:
                        m["thread"] = int(key)
            fresh = [m for m in sorted(earlier, key=lambda m: m["date"]) if not exists(m)]
            counts["already_present"] += len(earlier) - len(fresh)
            low = db.execute("SELECT min(id) FROM messages").fetchone()[0] or 0
            low = min(low, 0)
            for i, m in enumerate(fresh):
                m["id"] = low - len(fresh) + i
            for m in fresh:
                topic(m["thread"], created=m["date"])
                store._insert(m, private=False)
                touched.add(m["thread"])
                counts["transcript_messages"] += 1

            for mid in sorted(messages):
                m = messages[mid]
                session = owners.get((chat, mid))
                if session in restricted:
                    counts["telegram_skipped_course"] += 1
                    continue
                if exists(m):
                    counts["already_present"] += 1
                    old = db.execute("SELECT * FROM messages WHERE src=?", (m["src"],)).fetchone()
                    if old and (old["text_html"] != m.get("text_html") or old["deleted"] != m.get("deleted", 0)):
                        # Imported mid-turn; the log has its later edits now.
                        row = store._decode(old)
                        row.update(text_html=m.get("text_html"), plain=m.get("plain"), kind=m["kind"],
                                   edit_date=m.get("edit_date"), deleted=m.get("deleted", 0))
                        store._save(row, ["text_html", "plain", "kind", "edit_date", "deleted"])
                        touched.add(row["thread"])
                        counts["telegram_updated"] += 1
                    continue
                if m.get("reply_to") and m["reply_to"] not in messages:
                    m["reply_to"] = None
                topic(m["thread"], created=m["date"])
                store._insert(m, private=False)
                touched.add(m["thread"])
                counts["telegram_messages"] += 1

            # Names: the bridge's, else the topic's first words.
            for thread in set(thread_names) | touched:
                name = thread_names.get(thread)
                if not name and thread:
                    first = db.execute("SELECT plain FROM messages WHERE thread=? AND from_bot=0 AND plain IS NOT NULL "
                                       "ORDER BY id LIMIT 1", (thread,)).fetchone()
                    name = preview(first[0], 48) if first and first[0] else None
                if thread in thread_names or db.execute("SELECT 1 FROM topics WHERE thread=?", (thread,)).fetchone():
                    topic(thread, name)

            if chat_db and Path(chat_db).exists():
                _import_app(store, Path(chat_db), counts, touched, topic)

            # Imported history is read: only what arrives later counts as unread.
            for thread in touched:
                row = db.execute("SELECT read_id FROM topics WHERE thread=?", (thread,)).fetchone()
                last = db.execute("SELECT max(id) FROM messages WHERE thread=? AND src IS NOT NULL",
                                  (thread,)).fetchone()[0]
                if row and last is not None:
                    read = last if row[0] == 2 ** 62 else max(row[0], last)
                    db.execute("UPDATE topics SET read_id=? WHERE thread=?", (read, thread))
                store._refresh_last(thread)
            db.execute("UPDATE topics SET read_id=thread WHERE read_id=?", (2 ** 62,))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        finally:
            store.bulk = False
        for thread in touched:
            store._topic_event(thread)
    return counts


def _import_app(store, path: Path, counts: dict, touched: set, topic):
    """Native topics of the old app (not its Telegram imports), read-only."""
    db = store.db
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    try:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='topics'").fetchone():
            # Only device pins: `herald app setup` made this file and the old
            # app never ran here. Raising would undo the Telegram import too.
            return
        topics = c.execute("SELECT * FROM topics WHERE title NOT LIKE 'Telegram · %' ORDER BY updated").fetchall()
        files = {r["id"]: dict(r) for r in c.execute("SELECT id, name, path FROM files")}
        for t in topics:
            key = f"app_topic:{t['id']}"
            thread = store._meta(key)
            events = c.execute("SELECT * FROM events WHERE topic=? ORDER BY id", (t["id"],)).fetchall()
            if not events:
                continue
            if thread is None:
                thread = store._new_id()
                store._set_meta(key, thread)
                counts["app_topics"] += 1
            thread = int(thread)
            topic(thread, (t["title"] or "Conversation")[:128], created=events[0]["ts"], imported=True)
            waiting: dict[str, list] = {}
            for e in events:
                if e["kind"] == "file":
                    fid, _, name = (e["text"] or "").partition("|")
                    rec = files.get(fid)
                    if rec and rec["path"] and Path(rec["path"]).is_file():
                        if not db.execute("SELECT 1 FROM files WHERE file_id=?", (fid,)).fetchone():
                            import mimetypes
                            mime = mimetypes.guess_type(rec["name"])[0] or "application/octet-stream"
                            with open(rec["path"], "rb") as f:
                                head = f.read(65536)
                            w, h = image_size(head) if mime.startswith("image/") else (None, None)
                            db.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?,?)",
                                       (fid, fid[:16], rec["name"], mime, Path(rec["path"]).stat().st_size, w, h,
                                        file_kind(mime), rec["path"], e["ts"]))
                        waiting.setdefault(e["turn"], []).append(fid)
                    continue
                kind = APP_KINDS.get(e["kind"])
                if not kind or not (e["text"] or "").strip():
                    continue
                src = f"app:{e['id']}"
                if db.execute("SELECT 1 FROM messages WHERE src=?", (src,)).fetchone():
                    waiting.pop(e["turn"], None)
                    continue
                text = e["text"]
                bot = kind != "user"
                from ... import tgtext
                m = dict(id=store._new_id(), thread=thread, date=e["ts"], from_bot=int(bot), plain=text,
                         markdown=text if bot else None,
                         text_html=tgtext.to_html(text) if bot else html.escape(text, quote=False),
                         kind=kind, files=waiting.pop(e["turn"], None), src=src)
                store._insert(m, private=False)
                touched.add(thread)
                counts["app_messages"] += 1
    finally:
        c.close()


# ---------------------------------------------------------------- history

def clean(text: str) -> str:
    from ... import transcripts

    text = text or ""
    early = _EARLY.match(text)
    if early:
        text = text[early.end():]
    said = transcripts.clean_user(text)
    if said.startswith(APP_PROMPT) or _INTERRUPTED.match(said):
        return ""
    return said


@lru_cache(maxsize=1)
def cleaner():
    from ...debugui import redactor
    return redactor()


def safe(text):
    text = re.sub(r'https://[^/\s]+/(?:groups/)?(?:s|v)/[a-zA-Z0-9_-]{20,}[^\s]*', '[expired handoff]',text)
    return cleaner()(text)


def parse(path: pathlib.Path) -> list[dict]:
    """[{ts, user, reply, reply_ts}] in order, from user and agent text only."""
    from ... import transcripts

    read = transcripts._codex if path.name.startswith("rollout-") else transcripts._claude
    out: list[dict] = []
    for ts, role, text in read(path):
        if role == "user":
            said = safe(clean(text))
            if said:
                out.append({"ts": ts, "user": said[:MAX_TEXT], "reply": "", "reply_ts": None})
        elif out and text.strip():
            # The last text of a turn is its answer; earlier text is narration.
            out[-1]["reply"] = safe(text.strip())[:MAX_TEXT]
            out[-1]["reply_ts"] = ts
    return out


def touched_course(path: pathlib.Path) -> bool:
    from ... import transcripts

    return any(_COURSE.search(f) for f in transcripts.outcomes(path)["files"])


def _locate() -> dict[str, pathlib.Path]:
    from ... import transcripts

    found = transcripts.locate()
    archived = pathlib.Path.home() / ".codex" / "archived_sessions"
    if archived.is_dir():
        for path in archived.rglob("rollout-*.jsonl"):
            found.setdefault(path.stem[-36:], path)
    return found


def collect() -> list[dict]:
    """Every non-private Telegram session Herald recorded, with its transcript."""
    from ... import db, tgtopics

    with db.session() as h:
        state = h.execute(
            "SELECT cursor FROM collector_state WHERE collector='telegram'").fetchone()
        threads = {}
        if state and state[0]:
            try:
                threads = json.loads(state[0]).get("threads", {})
            except ValueError:
                pass
        sessions = {r["session_id"]: dict(r) for r in h.execute(
            "SELECT session_id, topic, engine, model FROM telegram_sessions")}
        runs: dict[str, list] = {}
        for r in h.execute("""SELECT session_id, ts, engine, model FROM runs
                              WHERE label='telegram' AND session_id IS NOT NULL ORDER BY ts, id"""):
            runs.setdefault(r["session_id"], []).append(
                (epoch(r["ts"], 0.0), r["engine"], r["model"]))
    paths = _locate()
    live = {t.get("session_id") for t in threads.values() if t.get("session_id")}
    found = []
    for sid in sorted(set(sessions) | set(runs)):
        s = sessions.get(sid, {})
        rr = runs.get(sid, [])
        path = paths.get(sid)
        engine = s.get("engine") or (rr[-1][1] if rr else None)
        if not engine and path:
            engine = "codex" if path.name.startswith("rollout-") else "claude"
        key = s.get("topic") or ""
        thread = threads.get(key, {})
        name = tgtopics.base_name(thread.get("topic_name") or "")
        if not name and key.endswith(":main"):
            name = "General"
        found.append(dict(
            sid=sid, engine=engine, path=path, name=safe(name), catalog=True, topic=key,
            model=s.get("model") or next((m for _, _, m in reversed(rr) if m), None),
            effort=thread.get("effort"), live=sid in live,
            runs=[(ts, m) for ts, _, m in rr]))
    return found


def herald_floors():
    """(highest message id, highest thread id) Herald has seen in its Telegram
    chat, so the store's own ids start above them and never collide in the
    chat's reply-to-resume namespace."""
    from ... import db
    ids, threads = [0], [0]

    def one(sql):
        try:
            return db.query(sql)[0][0] or 0
        except sqlite3.OperationalError:
            return 0
    for sql in ("SELECT max(message_id) FROM telegram_log", "SELECT max(message_id) FROM telegram_messages",
                "SELECT max(message_id) FROM questions", "SELECT max(message_id) FROM approval_waits",
                "SELECT max(CAST(json_extract(params,'$.message_id') AS INTEGER)) FROM telegram_outbox"):
        ids.append(int(one(sql)))
    for sql in ("SELECT max(thread_id) FROM telegram_log", "SELECT max(thread_id) FROM questions",
                "SELECT max(thread_id) FROM approval_waits", "SELECT max(thread_id) FROM study_sets",
                "SELECT max(CAST(json_extract(params,'$.message_thread_id') AS INTEGER)) FROM telegram_outbox"):
        threads.append(int(one(sql)))
    try:
        for (messages,) in db.query("SELECT messages FROM telegram_turns"):
            ids.extend(int(x) for x in json.loads(messages or "[]") if str(x).isdigit())
        for (topic,) in db.query("SELECT topic FROM telegram_sessions"):
            tail = topic.rsplit(":", 1)[-1]
            if tail.isdigit():
                threads.append(int(tail))
        row = db.query("SELECT cursor FROM collector_state WHERE collector='telegram'")
        state = json.loads(row[0][0]) if row and row[0][0] else {}
        for key in state.get("threads", {}):
            tail = key.rsplit(":", 1)[-1]
            if tail.isdigit():
                threads.append(int(tail))
    except (sqlite3.OperationalError, ValueError):
        pass
    return max(ids), max(threads)
