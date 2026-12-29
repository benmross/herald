"""The app surface's state: topics, messages, files, the event stream and turn events.

Everything lives in native.db (WAL) except what belongs to a private
conversation, which is held in this process's memory only and dropped when the
conversation stops being private or the process exits. The schema is the one
the Herald Native gateway created (projects/herald-companion-ios/Server), so an
install that ran the gateway keeps its threads, message ids, files and
settings, and app 3.0 keeps working against the same JSON. Two tables are new:
`turn_events` (the turn event stream, docs/surfaces.md) and `announce` (sends
made by another process while the daemon was down, or racing it).

One process serves the app (the surfaces daemon). It owns the event sequence
and pushes. Any other process that must send (a cycle, `herald notify`) goes
through the daemon's control socket (see __init__.py); only when the daemon is
not running does it open this store `passive`, write the message and an
`announce` row, and leave streaming and the push to the daemon. Message ids are
allocated by one atomic statement, so two writers never collide.

One connection and one re-entrant lock per process: every query is a few
milliseconds, so serialising them is simpler and faster than a pool. Long waits
(the app stream) wait on a condition that releases the lock.
"""
from __future__ import annotations

import collections
import hashlib
import html
import json
import os
import re
import secrets
import sqlite3
import struct
import threading
import time
from pathlib import Path

GENERAL = 0
MAIN = "main"
ICON = 7322096
KINDS = ("reply", "interim", "progress", "request", "notice", "system")
DEFAULTS = {"reply": True, "request": True, "notice": True,
            "interim": False, "progress": False, "system": False}
TOPIC_MODES = ("default", "all", "replies", "requests", "none")
RECENT = 5000            # events kept in memory for the stream
KEEP_EVENTS = 20000      # events kept on disk
MEMORY_UPLOAD = 100 * 1024 ** 2
OFF_WORDS = ("off", "end", "stop", "exit", "done")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value);
CREATE TABLE IF NOT EXISTS bots(digest TEXT PRIMARY KEY, bot_id INTEGER, thread INTEGER, created REAL);
CREATE TABLE IF NOT EXISTS topics(thread INTEGER PRIMARY KEY, name TEXT NOT NULL, created REAL,
    icon_color INTEGER, bot TEXT NOT NULL DEFAULT 'main', pinned INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0, notify TEXT NOT NULL DEFAULT 'default',
    imported INTEGER NOT NULL DEFAULT 0, private INTEGER NOT NULL DEFAULT 0,
    read_id INTEGER NOT NULL DEFAULT 0, unread INTEGER NOT NULL DEFAULT 0,
    last_id INTEGER, last_date REAL, last_preview TEXT, last_from_bot INTEGER, updated REAL);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, thread INTEGER NOT NULL,
    bot TEXT NOT NULL DEFAULT 'main', date REAL NOT NULL, edit_date REAL, from_bot INTEGER NOT NULL,
    plain TEXT, text_html TEXT, markdown TEXT, kind TEXT, turn TEXT, buttons TEXT, reply_to INTEGER,
    files TEXT, location TEXT, service TEXT, media_group TEXT, entities TEXT,
    deleted INTEGER NOT NULL DEFAULT 0, reaction TEXT, src TEXT UNIQUE);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread, id);
CREATE INDEX IF NOT EXISTS messages_turn ON messages(turn) WHERE turn IS NOT NULL;
CREATE TABLE IF NOT EXISTS files(file_id TEXT PRIMARY KEY, unique_id TEXT, name TEXT, mime TEXT,
    size INTEGER, width INTEGER, height INTEGER, kind TEXT, path TEXT, created REAL);
CREATE TABLE IF NOT EXISTS updates(update_id INTEGER PRIMARY KEY, bot TEXT NOT NULL,
    payload TEXT NOT NULL, created REAL);
CREATE INDEX IF NOT EXISTS updates_bot ON updates(bot, update_id);
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, created REAL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS push_tokens(device TEXT PRIMARY KEY, token TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS commands(bot TEXT PRIMARY KEY, data TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(body, tokenize='unicode61 remove_diacritics 2');
CREATE TABLE IF NOT EXISTS turn_events(seq INTEGER PRIMARY KEY, thread INTEGER NOT NULL, turn TEXT,
    type TEXT NOT NULL, data TEXT, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS turn_events_turn ON turn_events(thread, turn, seq);
CREATE TABLE IF NOT EXISTS announce(id INTEGER PRIMARY KEY, message INTEGER NOT NULL, op TEXT NOT NULL,
    old_kind TEXT, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS inbox(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, title TEXT,
    markdown TEXT, buttons TEXT, files TEXT, at REAL NOT NULL, state TEXT NOT NULL DEFAULT 'new',
    thread INTEGER, message_id INTEGER UNIQUE, updated REAL);
CREATE INDEX IF NOT EXISTS inbox_at ON inbox(id DESC);
CREATE TABLE IF NOT EXISTS queued(id INTEGER PRIMARY KEY AUTOINCREMENT, thread INTEGER NOT NULL, text TEXT,
    reply_to INTEGER, files TEXT, created REAL NOT NULL);
"""
INBOX_KINDS = ("notice", "request", "file")
INBOX_STATES = ("new", "seen", "done")
MEM_QUEUE_BASE = 10 ** 12
CLIENT_TEXT = 16_000     # longest tool input or output text an app client receives


class NotFound(KeyError):
    pass


_TAG = re.compile(r"<[^>]+>")


def _client_data(data):
    """An event's data with any very long tool input or output text cut down.
    A tool that prints a base64 screenshot otherwise sends a quarter of a
    megabyte per call to every device, which is what made opening a long
    conversation on a new device stall. The full text stays in the database."""
    if not isinstance(data, dict):
        return data
    out = None
    for key in ("output", "input"):
        value = data.get(key)
        if isinstance(value, str) and len(value) > CLIENT_TEXT:
            out = out if out is not None else dict(data)
            out[key] = value[:CLIENT_TEXT] + f"\n… {len(value) - CLIENT_TEXT:,} more characters not shown"
    return out if out is not None else data


def html_to_plain(text: str) -> str:
    return html.unescape(_TAG.sub("", text or ""))


def preview(text: str, n: int = 180) -> str:
    line = " ".join((text or "").split())
    return line if len(line) <= n else line[: n - 1].rstrip() + "…"


def safe_name(name: str) -> str:
    name = re.sub(r"[^\w. ()+-]", "_", Path(name or "").name)[:160].strip(". ")
    return name or "file"


def md_escape(text: str) -> str:
    return re.sub(r"([\\`*_\[\]<>#|~])", r"\\\1", text)


def image_size(head: bytes):
    """(width, height) from a PNG, GIF or JPEG header, else (None, None)."""
    try:
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", head[16:24])
        if head[:6] in (b"GIF87a", b"GIF89a"):
            return struct.unpack("<HH", head[6:10])
        if head[:2] == b"\xff\xd8":
            i = 2
            while i + 9 < len(head):
                if head[i] != 0xFF:
                    i += 1
                    continue
                marker = head[i + 1]
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                length = struct.unpack(">H", head[i + 2:i + 4])[0]
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    h, w = struct.unpack(">HH", head[i + 5:i + 9])
                    return w, h
                i += 2 + length
    except struct.error:
        pass
    return None, None


def file_kind(mime: str) -> str:
    mime = (mime or "").lower()
    if mime == "image/jpeg" or mime in ("image/png", "image/gif", "image/webp", "image/heic"):
        return "photo"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    return "document"


def command_word(text: str) -> str:
    text = (text or "").strip()
    return text.split(None, 1)[0].lower().split("@")[0] if text else ""


def _json(value):
    return None if value in (None, [], {}) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _load(value):
    return json.loads(value) if value else None


def should_notify(kind, topic_mode, defaults, *, edit=False, old_kind=None) -> bool:
    """Edits never notify, except a progress card that turns into a request;
    a conversation's mode overrides the global per-kind defaults."""
    if edit and not (old_kind == "progress" and kind == "request"):
        return False
    mode = topic_mode or "default"
    if mode == "none":
        return False
    if mode == "all":
        return True
    if mode == "replies":
        return kind in ("reply", "request")
    if mode == "requests":
        return kind == "request"
    return bool(defaults.get(kind, False))


def _title(markdown: str) -> str:
    """An inbox card's title: the first line, without Markdown decoration."""
    for line in (markdown or "").splitlines():
        line = re.sub(r"^[#>\s]+|[*_`]+", "", line).strip()
        if line:
            return preview(line, 120)
    return ""


def api_chat(chat) -> int:
    """The chat id as the app reads it (an integer; 0 for a non-Telegram chat)."""
    try:
        return int(chat)
    except (TypeError, ValueError):
        return 0


class _Result:
    """A finished query's rows, read while the lock was held."""

    __slots__ = ("_rows", "rowcount", "lastrowid", "description")

    def __init__(self, rows, rowcount, lastrowid, description):
        self._rows, self.rowcount, self.lastrowid, self.description = rows, rowcount, lastrowid, description

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        rows, self._rows = self._rows, []
        return rows

    def __iter__(self):
        return iter(self.fetchall())


class _Serialized:
    """One sqlite connection shared by the server's threads, used one query
    at a time. Some reads ran without the store's lock, and a read racing a
    write on the same connection raised sqlite3.InterfaceError: on 11 Dec
    2026 that failed GET /v1/context, so the app showed no live session
    details or limits. Every statement now runs, and its rows are read, under
    the lock (re-entrant, so code already holding it is unaffected)."""

    def __init__(self, conn, lock):
        self._conn, self._lock = conn, lock

    def execute(self, sql, params=()):
        with self._lock:
            cur = self._conn.execute(sql, params)
            return _Result(cur.fetchall() if cur.description else [], cur.rowcount, cur.lastrowid,
                           cur.description)

    def executemany(self, sql, seq):
        with self._lock:
            cur = self._conn.executemany(sql, seq)
            return _Result([], cur.rowcount, cur.lastrowid, None)

    def executescript(self, script):
        with self._lock:
            self._conn.executescript(script)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class Store:
    def __init__(self, path, *, chat_id=None, user_id=None, updates_thread=None, files_dir=None,
                 on_alert=None, phone_interim: bool = False, id_floor: int = 0, thread_floor: int = 0, passive: bool = False):
        self.path = Path(path)
        self.passive = passive
        self.files_dir = Path(files_dir or self.path.parent / "native-files")
        self.phone_interim = phone_interim
        self._notified_turns = set()
        self._clears = {}
        self.on_alert = on_alert or (lambda alert: None)
        self.lock = threading.RLock()
        self.events_cond = threading.Condition(self.lock)
        raw = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None, timeout=10)
        raw.row_factory = sqlite3.Row
        self.db = _Serialized(raw, self.lock)
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        # Memory-only state for private conversations and ephemeral events.
        self.mem_messages: dict[int, dict] = {}
        self.mem_files: dict[str, tuple[dict, bytes]] = {}
        self.mem_turn_events: list[dict] = []
        self.pending_uploads: dict[str, tuple[dict, bytes, float]] = {}
        self.dropping_files: dict[str, float] = {}
        self.callbacks: dict[str, tuple[int, int, float]] = {}
        self.turns: dict[tuple[int, str], float] = {}
        self.turn_done: dict[str, str] = {}
        self.mem_queue: dict[int, dict] = {}      # queued sends of private conversations
        self._mem_queue_id = MEM_QUEUE_BASE
        self.recent: collections.deque = collections.deque(maxlen=RECENT)
        self.bulk = False
        self.seq = 0
        self.stored_floor = 0
        with self.lock:
            # The chat this store's conversations belong to. Kept in the store,
            # so the keys of its conversations never depend on another
            # surface's settings after the first start.
            stored = self._meta("chat_id")
            if stored is None and chat_id is not None:
                self._set_meta("chat_id", str(chat_id))
                stored = str(chat_id)
            self.chat_id = _chat(stored if stored is not None else "app")
            self.user_id = int(user_id) if user_id else None
            stored_updates = self._meta("updates_thread")
            if stored_updates is None and updates_thread:
                self._set_meta("updates_thread", int(updates_thread))
                stored_updates = updates_thread
            self.updates_thread = int(stored_updates) if stored_updates else None
            if passive:
                return
            self._init_counters(id_floor, thread_floor)
            self._ensure_topic(GENERAL, "General")
            if self.updates_thread:
                self._ensure_topic(self.updates_thread, "Updates")
            for row in self.db.execute(
                    "SELECT seq, data FROM (SELECT * FROM events ORDER BY seq DESC LIMIT ?) ORDER BY seq",
                    (RECENT,)):
                self.recent.append((row["seq"], json.loads(row["data"])))

    # ------------------------------------------------------------------ util
    def _meta(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return default if row is None else row[0]

    def _set_meta(self, key, value):
        self.db.execute("INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value))

    def _init_counters(self, id_floor, thread_floor):
        stored = self._meta("next_message_id")
        known = max([id_floor, thread_floor] + [r[0] or 0 for r in self.db.execute(
            "SELECT max(id) FROM messages UNION ALL SELECT max(thread) FROM topics")])
        floor = max(id_floor, thread_floor)
        if stored is None or floor >= int(stored):
            # First start, or Telegram issued ids past ours: continue a
            # thousand above every id Herald knows, so an id is unique in the
            # chat's reply-to-resume namespace.
            start = max(floor + 1000, known + 1)
            self._set_meta("id_base", start)
            self._set_meta("next_message_id", start)
        elif known + 1 > int(stored):
            self._set_meta("next_message_id", known + 1)
        self.seq = max(int(self._meta("seq", 0)),
                       self.db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0])
        # A private conversation's messages were in the memory of the last
        # process: a client that still shows them must resync to drop them.
        if self.db.execute("SELECT 1 FROM topics WHERE private=1").fetchone():
            self.stored_floor = self.seq + 1
            self.seq += 1
        self._set_meta("seq", self.seq)

    @property
    def id_base(self) -> int:
        return int(self._meta("id_base", 0) or 0)

    @property
    def next_id(self) -> int:
        return int(self._meta("next_message_id", 0) or 0)

    def _new_id(self) -> int:
        """One id, atomically, even with another process writing."""
        row = self.db.execute(
            "UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='next_message_id' "
            "RETURNING CAST(value AS INTEGER)-1").fetchone()
        if row is None:
            self._set_meta("next_message_id", 1001)
            return self._new_id()
        return int(row[0])

    # --------------------------------------------------------------- privacy
    def is_private(self, thread: int) -> bool:
        row = self.db.execute("SELECT private FROM topics WHERE thread=?", (thread,)).fetchone()
        return bool(row and row[0])

    def set_private(self, thread: int, value: bool):
        with self.lock:
            self._set_private(thread, value)

    def _set_private(self, thread: int, value: bool):
        if self.is_private(thread) == value:
            return
        self.db.execute("UPDATE topics SET private=? WHERE thread=?", (int(value), thread))
        if not value:
            for m in [m for m in self.mem_messages.values() if m["thread"] == thread]:
                del self.mem_messages[m["id"]]
                for f in m.get("files") or []:
                    # The core may still be reading a file it was just sent.
                    self.dropping_files[f] = time.time() + 120
                self._event({"type": "delete", "thread": thread, "id": m["id"]}, persist=True)
            self.mem_turn_events = [e for e in self.mem_turn_events if e["thread"] != thread]
            for qid in [q for q, r in self.mem_queue.items() if r["thread"] == thread]:
                del self.mem_queue[qid]
        self._topic_event(thread)

    def end_all_private(self):
        """The core restarted: every private session it held is gone."""
        with self.lock:
            for (thread,) in self.db.execute("SELECT thread FROM topics WHERE private=1").fetchall():
                self._set_private(thread, False)

    # ---------------------------------------------------------------- topics
    def _ensure_topic(self, thread: int, name: str | None = None, *, created=None, imported=False):
        row = self.db.execute("SELECT * FROM topics WHERE thread=?", (thread,)).fetchone()
        if row:
            return row
        name = name or ("General" if thread == GENERAL else f"Topic {thread}")
        self.db.execute("INSERT INTO topics(thread,name,created,icon_color,bot,imported,updated) VALUES(?,?,?,?,?,?,?)",
                        (thread, name, created or time.time(), ICON, MAIN, int(imported), created or time.time()))
        return self.db.execute("SELECT * FROM topics WHERE thread=?", (thread,)).fetchone()

    def topic(self, thread: int) -> dict | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM topics WHERE thread=?", (thread,)).fetchone()
            return self._topic_json(row) if row else None

    def topic_name(self, thread: int) -> str | None:
        with self.lock:
            row = self.db.execute("SELECT name FROM topics WHERE thread=?", (thread,)).fetchone()
            return row[0] if row else None

    def _topic_json(self, row) -> dict:
        private = bool(row["private"])
        last = None
        mem = [m for m in self.mem_messages.values() if m["thread"] == row["thread"]] if private else []
        if mem:
            m = max(mem, key=lambda m: m["id"])
            last = {"message_id": m["id"], "date": int(m["date"]), "preview": preview(m["plain"] or "", 120),
                    "from_bot": bool(m["from_bot"])}
        elif row["last_id"] is not None:
            last = {"message_id": row["last_id"], "date": int(row["last_date"] or 0),
                    "preview": row["last_preview"] or "", "from_bot": bool(row["last_from_bot"])}
        unread = row["unread"] + sum(1 for m in mem if m["from_bot"] and m["id"] > row["read_id"]
                                     and m["kind"] != "progress")
        return {"thread": row["thread"], "name": row["name"], "private": private,
                "pinned": bool(row["pinned"]), "archived": bool(row["archived"]), "unread": unread,
                "last": last, "notify": row["notify"], "created": int(row["created"] or 0),
                "imported": bool(row["imported"]), "read": row["read_id"],
                **({"bot": True} if row["bot"] != MAIN else {})}

    def topics(self) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                "SELECT * FROM topics ORDER BY pinned DESC, coalesce(last_date, created) DESC").fetchall()
            return [self._topic_json(r) for r in rows]

    def _topic_event(self, thread: int):
        row = self.db.execute("SELECT * FROM topics WHERE thread=?", (thread,)).fetchone()
        if row:
            self._event({"type": "topic", "topic": self._topic_json(row)}, persist=True)

    def _refresh_last(self, thread: int):
        """Denormalise the newest visible message and the unread count."""
        row = self.db.execute(
            "SELECT id, date, plain, from_bot, files FROM messages WHERE thread=? AND deleted=0 "
            "AND (service IS NULL) ORDER BY id DESC LIMIT 1", (thread,)).fetchone()
        topic = self.db.execute("SELECT read_id FROM topics WHERE thread=?", (thread,)).fetchone()
        unread = self.db.execute(
            "SELECT count(*) FROM messages WHERE thread=? AND id>? AND from_bot=1 AND deleted=0 "
            "AND coalesce(kind,'')!='progress' AND service IS NULL", (thread, topic[0] if topic else 0)).fetchone()[0]
        if row:
            text = row["plain"] or self._files_preview(_load(row["files"]))
            self.db.execute("UPDATE topics SET last_id=?, last_date=?, last_preview=?, last_from_bot=?, unread=?, "
                            "updated=? WHERE thread=?",
                            (row["id"], row["date"], preview(text, 120), row["from_bot"], unread, row["date"], thread))
        else:
            self.db.execute("UPDATE topics SET last_id=NULL, last_date=NULL, last_preview=NULL, unread=? WHERE thread=?",
                            (unread, thread))

    def _files_preview(self, files) -> str:
        if not files:
            return ""
        meta = self._file(files[0])
        return ("Photo" if meta and meta["kind"] == "photo" else
                "File: " + (meta["name"] if meta else "attachment"))

    def create_topic(self, name: str) -> dict:
        name = (name or "").strip()[:128]
        if not name:
            raise ValueError("name")
        with self.lock:
            now = time.time()
            self.db.execute("BEGIN IMMEDIATE")
            try:
                thread = self._new_id()
                self.db.execute("INSERT INTO topics(thread,name,created,icon_color,updated,read_id) VALUES(?,?,?,?,?,?)",
                                (thread, name, now, ICON, now, thread))
                msg = self._insert(dict(id=thread, thread=thread, date=now, from_bot=0,
                                        service={"type": "forum_topic_created", "name": name,
                                                 "icon_color": ICON}), private=False)
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self._topic_event(thread)
            self._event({"type": "message", "message": self.app_message(msg)}, persist=True)
            return self._topic_json(self.db.execute("SELECT * FROM topics WHERE thread=?", (thread,)).fetchone())

    def rename_topic(self, thread: int, name: str, *, by_user: bool) -> bool:
        """False when the name was already this one."""
        name = (name or "").strip()[:128]
        with self.lock:
            row = self.db.execute("SELECT * FROM topics WHERE thread=?", (thread,)).fetchone()
            if not row:
                raise NotFound(thread)
            if not name:
                raise ValueError("name")
            if row["name"] == name:
                return False
            self.db.execute("UPDATE topics SET name=? WHERE thread=?", (name, thread))
            if by_user and row["bot"] == MAIN:
                msg = self._insert(dict(id=self._new_id(), thread=thread, date=time.time(), from_bot=0,
                                        service={"type": "forum_topic_edited", "name": name}), private=False)
                self._event({"type": "message", "message": self.app_message(msg)}, persist=True)
            self._topic_event(thread)
            return True

    def patch_topic(self, thread: int, body: dict) -> dict:
        with self.lock:
            row = self.db.execute("SELECT * FROM topics WHERE thread=?", (thread,)).fetchone()
            if not row:
                raise NotFound(thread)
            if "notify" in body and body["notify"] not in TOPIC_MODES:
                raise ValueError("notify")
            if body.get("name") is not None:
                self.rename_topic(thread, str(body["name"]), by_user=True)
            for field in ("archived", "pinned"):
                if field in body:
                    self.db.execute(f"UPDATE topics SET {field}=? WHERE thread=?", (int(bool(body[field])), thread))
            if "notify" in body:
                self.db.execute("UPDATE topics SET notify=? WHERE thread=?", (body["notify"], thread))
            self._topic_event(thread)
            return self._topic_json(self.db.execute("SELECT * FROM topics WHERE thread=?", (thread,)).fetchone())

    def mark_read(self, thread: int, message_id: int, *, device=None) -> dict:
        with self.lock:
            row = self.db.execute("SELECT read_id FROM topics WHERE thread=?", (thread,)).fetchone()
            if not row:
                raise NotFound(thread)
            self.db.execute("UPDATE topics SET read_id=max(read_id, ?) WHERE thread=?", (int(message_id), thread))
            self._refresh_last(thread)
            topic = self._topic_json(self.db.execute("SELECT * FROM topics WHERE thread=?", (thread,)).fetchone())
            self._event({"type": "read", "thread": thread, "message_id": topic["read"],
                         "unread": topic["unread"]}, persist=True)
            if topic["read"] > row["read_id"] and device and not self.push_token(device):
                self._queue_clear(thread, through=topic["read"])
            return topic

    def _queue_clear(self, thread, *, through=0, resolved=None):
        # Coalesce bursts of read receipts before waking a sleeping phone.
        clear = self._clears.setdefault(thread, {"thread": thread, "through": 0, "resolved": [],
                                                 "due": time.monotonic() + 4})
        clear["through"] = max(through, clear["through"])
        if resolved is not None and resolved not in clear["resolved"]:
            clear["resolved"].append(resolved)

    def flush_clears(self):
        with self.lock:
            for thread, clear in list(self._clears.items()):
                if clear["due"] <= time.monotonic():
                    del self._clears[thread]
                    del clear["due"]
                    if self.push_tokens():
                        self.on_alert({"thread": thread, "clear": clear})

    def resolve_thread(self, thread) -> int:
        """A conversation the core addresses. A Telegram-era topic that nothing
        imported is created on first use; an unknown id of this store's own
        range is an error."""
        if thread in (None, "", 0, "0", "main"):
            return GENERAL
        thread = int(thread)
        if not self.db.execute("SELECT 1 FROM topics WHERE thread=?", (thread,)).fetchone():
            if self.id_base and thread >= self.id_base:
                raise NotFound(thread)
            self._ensure_topic(thread)
            self._topic_event(thread)
        return thread

    # -------------------------------------------------------------- messages
    def _row(self, message_id: int) -> dict | None:
        if message_id in self.mem_messages:
            return self.mem_messages[message_id]
        row = self.db.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
        return self._decode(row) if row else None

    def message(self, message_id: int) -> dict | None:
        with self.lock:
            return self._row(int(message_id))

    @staticmethod
    def _decode(row) -> dict:
        m = dict(row)
        for k in ("buttons", "files", "location", "service", "entities", "reaction"):
            m[k] = _load(m.get(k))
        return m

    def _insert(self, m: dict, *, private: bool) -> dict:
        m = {"bot": MAIN, "edit_date": None, "plain": None, "text_html": None, "markdown": None,
             "kind": None, "turn": None, "buttons": None, "reply_to": None, "files": None,
             "location": None, "service": None, "media_group": None, "entities": None,
             "deleted": 0, "reaction": None, "src": None, **m}
        if private:
            self.mem_messages[m["id"]] = m
            return m
        self.db.execute(
            "INSERT INTO messages(id,thread,bot,date,edit_date,from_bot,plain,text_html,markdown,kind,turn,buttons,"
            "reply_to,files,location,service,media_group,entities,deleted,reaction,src) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (m["id"], m["thread"], m["bot"], m["date"], m["edit_date"], m["from_bot"], m["plain"], m["text_html"],
             m["markdown"], m["kind"], m["turn"], _json(m["buttons"]), m["reply_to"], _json(m["files"]),
             _json(m["location"]), _json(m["service"]), m["media_group"], _json(m["entities"]), m["deleted"],
             _json(m["reaction"]), m["src"]))
        if m["plain"]:
            self.db.execute("INSERT INTO search(rowid, body) VALUES(?,?)", (m["id"], m["plain"]))
        if not m["service"] and not self.bulk:
            self._refresh_last(m["thread"])
        return m

    def _save(self, m: dict, fields):
        if m["id"] in self.mem_messages:
            return
        sets = ", ".join(f"{f}=?" for f in fields)
        values = [_json(m[f]) if f in ("buttons", "files", "location", "service", "entities", "reaction")
                  else m[f] for f in fields]
        self.db.execute(f"UPDATE messages SET {sets} WHERE id=?", (*values, m["id"]))
        if "plain" in fields or "deleted" in fields:
            self.db.execute("DELETE FROM search WHERE rowid=?", (m["id"],))
            if m["plain"] and not m["deleted"]:
                self.db.execute("INSERT INTO search(rowid, body) VALUES(?,?)", (m["id"], m["plain"]))
        self._refresh_last(m["thread"])

    def page(self, thread: int, *, before=None, after=None, limit=50) -> list[dict]:
        limit = max(1, min(int(limit or 50), 500))
        with self.lock:
            if after is not None:
                rows = self.db.execute("SELECT * FROM messages WHERE thread=? AND id>? ORDER BY id LIMIT ?",
                                       (thread, int(after), limit)).fetchall()[::-1]
            else:
                rows = self.db.execute("SELECT * FROM messages WHERE thread=? AND id<? ORDER BY id DESC LIMIT ?",
                                       (thread, int(before) if before is not None else 2 ** 62, limit)).fetchall()
            out = [self._decode(r) for r in rows]
            mem = [m for m in self.mem_messages.values() if m["thread"] == thread
                   and (after is None or m["id"] > int(after)) and (before is None or m["id"] < int(before))]
            if mem:
                out = sorted(out + mem, key=lambda m: m["id"], reverse=True)
                out = out[-limit:] if after is not None else out[:limit]
            return [self.app_message(m) for m in out]

    def search(self, query: str, limit: int = 100) -> list[dict]:
        words = re.findall(r"\w+", query or "")[:12]
        if not words:
            return []
        expr = " ".join('"' + w.replace('"', '""') + '"' + ("*" if i == len(words) - 1 else "")
                        for i, w in enumerate(words))
        with self.lock:
            rows = self.db.execute(
                "SELECT m.* FROM search s JOIN messages m ON m.id=s.rowid "
                "WHERE search MATCH ? AND m.deleted=0 ORDER BY m.date DESC LIMIT ?", (expr, limit)).fetchall()
            return [self.app_message(self._decode(r)) for r in rows]

    def app_message(self, m: dict) -> dict:
        out = {"id": m["id"], "thread": m["thread"], "date": int(m["date"]),
               "from": "bot" if m["from_bot"] else "user", "kind": m["kind"] or ("system" if m["from_bot"] else "user")}
        if m["deleted"]:
            out.update(text_html="", deleted=True)
            return out
        out["text_html"] = m["text_html"] or ""
        if m["edit_date"]:
            out["edit_date"] = int(m["edit_date"])
        if m["markdown"]:
            out["markdown"] = m["markdown"]
        if m["turn"]:
            out["turn"] = m["turn"]
        if m["buttons"]:
            out["buttons"] = [[{"text": b["text"], **({"data": b["callback_data"]} if "callback_data" in b else {}),
                                **({"url": b["url"]} if "url" in b else {})} for b in row] for row in m["buttons"]]
        if m["reply_to"]:
            out["reply_to"] = m["reply_to"]
        if m["files"]:
            out["files"] = [self._file_json(f) for f in m["files"]]
        if m["location"]:
            out["location"] = m["location"]
        if m["service"]:
            out["service"] = {"type": m["service"]["type"], "name": m["service"].get("name")}
        if m["reaction"]:
            out["reaction"] = m["reaction"]
        return out

    # ---------------------------------------------------------------- events
    def _event(self, data: dict, *, persist: bool) -> int:
        if self.passive:
            return 0
        self.seq += 1
        seq = self.seq
        self._set_meta("seq", seq)
        if persist:
            self.db.execute("INSERT INTO events(seq, created, data) VALUES(?,?,?)",
                            (seq, time.time(), json.dumps(data, ensure_ascii=False, separators=(",", ":"))))
        self.recent.append((seq, data))
        self.events_cond.notify_all()
        return seq

    def event(self, data: dict, *, persist: bool = False) -> int:
        with self.lock:
            return self._event(data, persist=persist)

    def events_since(self, since: int, timeout: float):
        """[(seq, event)] after `since`, waiting up to `timeout`; None means resync."""
        deadline = time.monotonic() + timeout
        with self.lock:
            while True:
                if since > self.seq or since < self.stored_floor:
                    return None
                if self.recent and since < self.recent[0][0] - 1:
                    return None
                if not self.recent and since < self.seq:
                    return None
                items = [(s, e) for s, e in self.recent if s > since]
                if items:
                    return items
                left = deadline - time.monotonic()
                if left <= 0:
                    return []
                self.events_cond.wait(left)

    # ----------------------------------------------------------------- files
    def save_file(self, data: bytes, name: str, mime: str, *, private: bool, kind: str | None = None,
                  pending: bool = False) -> dict:
        file_id = "N" + secrets.token_urlsafe(24)
        width = height = None
        if (mime or "").startswith("image/"):
            width, height = image_size(data[:65536])
        meta = {"file_id": file_id, "unique_id": hashlib.sha256(data).hexdigest()[:16], "name": safe_name(name),
                "mime": mime or "application/octet-stream", "size": len(data), "width": width, "height": height,
                "kind": kind or file_kind(mime), "path": None, "created": time.time()}
        with self.lock:
            if pending:
                self.pending_uploads[file_id] = (meta, data, time.time() + 1800)
            elif private:
                self.mem_files[file_id] = (meta, data)
            else:
                self._persist_file(meta, data)
        return meta

    def _persist_file(self, meta: dict, data: bytes):
        dest = self.files_dir / meta["file_id"] / meta["name"]
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = dest.with_name(".partial")
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
        meta["path"] = str(dest)
        self.db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?,?,?,?)",
                        tuple(meta[k] for k in ("file_id", "unique_id", "name", "mime", "size", "width", "height",
                                                "kind", "path", "created")))

    def save_stream(self, stream, length: int, name: str, mime: str) -> dict:
        """A large upload straight to disk, for a conversation known not to be private."""
        file_id = "N" + secrets.token_urlsafe(24)
        dest = self.files_dir / file_id / safe_name(name)
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = dest.with_name(".partial")
        digest = hashlib.sha256()
        head = b""
        try:
            with open(tmp, "xb") as f:
                left = length
                while left:
                    chunk = stream.read(min(left, 1 << 20))
                    if not chunk:
                        raise ValueError("short upload")
                    if len(head) < 65536:
                        head += chunk[:65536 - len(head)]
                    digest.update(chunk)
                    f.write(chunk)
                    left -= len(chunk)
            os.replace(tmp, dest)
        finally:
            if tmp.exists():
                tmp.unlink()
        width = height = None
        if (mime or "").startswith("image/"):
            width, height = image_size(head)
        meta = {"file_id": file_id, "unique_id": digest.hexdigest()[:16], "name": dest.name,
                "mime": mime or "application/octet-stream", "size": length, "width": width, "height": height,
                "kind": file_kind(mime), "path": str(dest), "created": time.time()}
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?,?,?,?)",
                            tuple(meta[k] for k in ("file_id", "unique_id", "name", "mime", "size", "width",
                                                    "height", "kind", "path", "created")))
        return meta

    def _claim_upload(self, file_id: str, private: bool):
        """Attach an app upload to a message, persisting it unless private."""
        if file_id in self.pending_uploads:
            meta, data, _ = self.pending_uploads.pop(file_id)
            if private:
                self.mem_files[file_id] = (meta, data)
            else:
                self._persist_file(meta, data)
            return
        if file_id in self.mem_files:
            if not private:
                meta, data = self.mem_files.pop(file_id)
                self._persist_file(meta, data)
            return
        if not self.db.execute("SELECT 1 FROM files WHERE file_id=?", (file_id,)).fetchone():
            raise ValueError("file")
        if private:
            raise ValueError("A file stored on disk cannot be sent into a private conversation")

    def _file(self, file_id: str) -> dict | None:
        if file_id in self.mem_files:
            return self.mem_files[file_id][0]
        if file_id in self.pending_uploads:
            return self.pending_uploads[file_id][0]
        row = self.db.execute("SELECT * FROM files WHERE file_id=?", (file_id,)).fetchone()
        return dict(row) if row else None

    def _file_json(self, file_id: str) -> dict:
        f = self._file(file_id) or {"file_id": file_id, "name": "file", "mime": None, "size": 0, "kind": "document"}
        out = {"file_id": file_id, "name": f["name"], "mime": f.get("mime") or "application/octet-stream",
               "size": f.get("size") or 0, "kind": f.get("kind") or "document"}
        if f.get("width"):
            out.update(width=f["width"], height=f["height"])
        return out

    def file_meta(self, file_id: str) -> dict | None:
        with self.lock:
            if file_id in self.dropping_files and file_id not in self.mem_files:
                return None
            return self._file(file_id)

    def open_file(self, file_id: str):
        """(meta, bytes or None, path or None)."""
        with self.lock:
            if file_id in self.mem_files:
                meta, data = self.mem_files[file_id]
                return meta, data, None
            if file_id in self.pending_uploads:
                meta, data, _ = self.pending_uploads[file_id]
                return meta, data, None
            row = self.db.execute("SELECT * FROM files WHERE file_id=?", (file_id,)).fetchone()
        if not row or not row["path"]:
            return None, None, None
        return dict(row), None, row["path"]

    # ------------------------------------------------------------- app input
    def user_send(self, thread: int, text: str, *, reply_to=None, files=(), location=None) -> list[dict]:
        """The person's message, stored before the core sees it. Several files
        are stored as one message each (the app shows them so), all returned."""
        text = (text or "").strip("\n")
        files = list(files or [])
        if len(text) > 100000 or len(files) > 10 or not (text.strip() or files or location):
            raise ValueError("message")
        with self.lock:
            topic = self.db.execute("SELECT * FROM topics WHERE thread=?", (thread,)).fetchone()
            if not topic:
                raise NotFound(thread)
            if topic["bot"] != MAIN:
                raise ValueError("That conversation belongs to another bot and takes no messages.")
            word = command_word(text) if not files else ""
            arg = (text.split(None, 1) + [""])[1].strip().lower() if word == "/private" else ""
            private = self.is_private(thread)
            if word == "/private":
                private_after = arg not in OFF_WORDS
            else:
                private_after = private
            if word == "/private" and private_after and not private:
                # The command itself is the first thing the private session keeps.
                self._set_private(thread, True)
                private = True
            if reply_to is not None:
                ref = self._row(int(reply_to))
                if not ref or ref["thread"] != thread:
                    raise ValueError("reply_to")
            sent = []
            self.db.execute("BEGIN IMMEDIATE")
            try:
                for f in files:
                    self._claim_upload(f, private)
                group = secrets.token_hex(8) if len(files) > 1 else None
                for i, f in enumerate(files or [None]):
                    body = text if i == 0 else ""
                    entities = ([{"type": "bot_command", "offset": 0, "length": len(word)}]
                                if i == 0 and not files and word.startswith("/") and len(word) > 1 else None)
                    m = self._insert(dict(id=self._new_id(), thread=thread, date=time.time(), from_bot=0,
                                          plain=body or None, text_html=html.escape(body, quote=False) if body else None,
                                          kind="user", reply_to=int(reply_to) if reply_to and i == 0 else None,
                                          files=[f] if f else None, media_group=group, entities=entities,
                                          location=location), private=private)
                    sent.append(m)
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                for m in sent:
                    self.mem_messages.pop(m["id"], None)
                raise
            for m in sent:
                self._event({"type": "message", "message": self.app_message(m)}, persist=not private)
            if private_after != private:
                self._set_private(thread, private_after)
            return sent

    def tap(self, message_id: int, data: str) -> tuple[dict, str]:
        """A tap on one of Herald's buttons: (the message, a callback id)."""
        with self.lock:
            m = self._row(int(message_id))
            if not m or not m["from_bot"] or m["deleted"]:
                raise NotFound(message_id)
            if m.get("bot", MAIN) != MAIN:
                raise ValueError("That button belongs to another bot.")
            if not any(b.get("callback_data") == data for row in m["buttons"] or [] for b in row):
                raise ValueError("data")
            qid = str(secrets.randbelow(9 * 10 ** 18) + 10 ** 18)
            self.callbacks[qid] = (m["thread"], m["id"], time.time())
            return dict(m), qid

    # ------------------------------------------------------------- bot output
    def bot_send(self, thread: int, *, text_html: str, plain: str, markdown: str | None, kind: str,
                 turn: str | None = None, buttons=None, reply_to=None, files=(), private: bool = False,
                 inbox: tuple | None = None) -> dict:
        """One message from Herald. Returns the stored message. `inbox`
        (kind, title) also files it in the inbox, unless it is private. Whatever
        lands in the Updates conversation outside a turn is filed there anyway:
        clients show the inbox in that conversation's place, so a message left
        out could be reached only through its notification."""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                thread = self.resolve_thread(thread)
                private = private or self.is_private(thread)
                if self.passive and private:
                    raise ValueError("A private conversation lives in the daemon's memory only.")
                if reply_to:
                    ref = self._row(int(reply_to))
                    if not ref or ref["thread"] != thread:
                        reply_to = None
                for f in files:
                    if not private and f in self.mem_files:
                        meta, data = self.mem_files.pop(f)
                        self._persist_file(meta, data)
                m = self._insert(dict(id=self._new_id(), thread=thread, date=time.time(), from_bot=1,
                                      plain=plain or None, text_html=text_html or None, markdown=markdown or None,
                                      kind=kind if kind in KINDS else "notice", turn=turn or None,
                                      buttons=buttons or None, reply_to=int(reply_to) if reply_to else None,
                                      files=list(files) or None), private=private)
                item = None
                if not inbox and self._belongs_in_inbox(m):
                    inbox = (self._inbox_kind(m), None)
                if inbox and not private:
                    item = self._inbox_insert(m, *inbox)
                if self.passive:
                    self.db.execute("INSERT INTO announce(message, op, created) VALUES(?,?,?)",
                                    (m["id"], "send", time.time()))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            if self.passive:
                return m
            self._event({"type": "message", "message": self.app_message(m)}, persist=not private)
            if item:
                self._event({"type": "inbox", "item": item}, persist=True)
            if m["turn"]:
                self.turns[(thread, m["turn"])] = time.time()
            alert = self._alert_for(m, private, edit=False)
        if alert:
            self.on_alert(alert)
        return m

    def bot_edit(self, message_id: int, *, text_html=None, plain=None, markdown=None, kind=None,
                 turn=None, buttons=None, markup_only: bool = False, literal: bool = False) -> bool:
        """Replace a message's body and buttons. False when nothing changed.
        `literal`: the new body is plain text; when it extends the old text
        (an outcome written under an approval), the old Markdown is kept for
        the part it already had."""
        with self.lock:
            m = self._row(int(message_id))
            if not m or m["deleted"] or not m["from_bot"]:
                raise NotFound(message_id)
            old_kind = m["kind"]
            changed = ["buttons", "edit_date"]
            if markup_only:
                if (buttons or None) == m["buttons"]:
                    return False
            else:
                if literal and m["markdown"] and (plain or "").startswith(m["plain"] or "\0"):
                    markdown = m["markdown"] + md_escape(plain[len(m["plain"]):])
                    from ... import tgtext
                    text_html = tgtext.to_html(markdown)
                if (text_html or "") == (m["text_html"] or "") and (buttons or None) == m["buttons"] \
                        and (kind in (None, m["kind"])):
                    return False
                m.update(plain=plain or None, text_html=text_html or None, markdown=markdown or None)
                changed += ["plain", "text_html", "markdown"]
                if kind in KINDS and kind != m["kind"]:
                    m["kind"] = kind
                    changed.append("kind")
                if turn and turn != m["turn"]:
                    m["turn"] = turn
                    changed.append("turn")
            m["buttons"] = buttons or None
            m["edit_date"] = time.time()
            private = m["id"] in self.mem_messages
            if self.passive:
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    self._save(m, changed)
                    self.db.execute("INSERT INTO announce(message, op, old_kind, created) VALUES(?,?,?,?)",
                                    (m["id"], "edit", old_kind, time.time()))
                    self.db.execute("COMMIT")
                except BaseException:
                    self.db.execute("ROLLBACK")
                    raise
                return True
            self._save(m, changed)
            self._event({"type": "edit", "message": self.app_message(m)}, persist=not private)
            if not private:
                self._inbox_follow(m)
            if m["turn"]:
                self.turns[(m["thread"], m["turn"])] = time.time()
            alert = self._alert_for(m, private, edit=True, old_kind=old_kind)
        if alert:
            self.on_alert(alert)
        return True

    def bot_delete(self, message_id: int) -> bool:
        with self.lock:
            m = self._row(int(message_id))
            if not m or m["deleted"]:
                return False
            if m["id"] in self.mem_messages:
                del self.mem_messages[m["id"]]
                self._event({"type": "delete", "thread": m["thread"], "id": m["id"]}, persist=False)
                return True
            m.update(deleted=1, plain=None, text_html=None, markdown=None, buttons=None)
            self._save(m, ["deleted", "plain", "text_html", "markdown", "buttons"])
            if self.passive:
                self.db.execute("INSERT INTO announce(message, op, created) VALUES(?,?,?)",
                                (m["id"], "delete", time.time()))
                return True
            self._event({"type": "delete", "thread": m["thread"], "id": m["id"]}, persist=True)
            self._inbox_close(m["id"])
            return True

    def announce_pending(self) -> int:
        """Stream and push what another process wrote while this one was not
        looking (the daemon calls this on start and every second)."""
        with self.lock:
            rows = self.db.execute("SELECT * FROM announce ORDER BY id").fetchall()
            alerts = []
            for row in rows:
                self.db.execute("DELETE FROM announce WHERE id=?", (row["id"],))
                m = self._row(row["message"])
                if not m:
                    continue
                if row["op"] == "delete":
                    self._event({"type": "delete", "thread": m["thread"], "id": m["id"]}, persist=True)
                    self._inbox_close(m["id"])
                    continue
                # The topic may be new, and its preview and unread count moved.
                self._topic_event(m["thread"])
                edit = row["op"] == "edit"
                self._event({"type": "edit" if edit else "message", "message": self.app_message(m)}, persist=True)
                if edit:
                    self._inbox_follow(m)
                else:
                    item = self._inbox_by_message(m["id"])
                    if item:
                        self._event({"type": "inbox", "item": item}, persist=True)
                alert = self._alert_for(m, False, edit=edit, old_kind=row["old_kind"])
                if alert:
                    alerts.append(alert)
        for alert in alerts:
            self.on_alert(alert)
        return len(rows)

    def answer_callback(self, qid: str, text: str | None, alert: bool = False) -> bool:
        with self.lock:
            entry = self.callbacks.pop(str(qid or ""), None)
            if not entry:
                return False
            thread, message_id, _ = entry
            if text:
                self._event({"type": "toast", "thread": thread, "message_id": message_id, "text": str(text)[:200],
                             "alert": bool(alert)}, persist=False)
            return True

    def typing(self, thread: int, action: str = "typing") -> None:
        with self.lock:
            self._event({"type": "typing", "thread": thread, "action": action,
                         "until": int(time.time()) + 6}, persist=False)

    def set_commands(self, commands) -> None:
        clean = [{"command": str(c.get("command", ""))[:32], "description": str(c.get("description", ""))[:256]}
                 for c in commands or [] if isinstance(c, dict)]
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO commands VALUES(?,?)", (MAIN, json.dumps(clean)))
            self._event({"type": "commands", "commands": clean}, persist=True)

    def commands(self) -> list:
        with self.lock:
            row = self.db.execute("SELECT data FROM commands WHERE bot=?", (MAIN,)).fetchone()
            return json.loads(row[0]) if row else []

    def turn_finished(self, thread: int, turn: str, state: str) -> None:
        """A turn ended. If its answer went out as narration only, notify for
        the end of the turn as a reply would."""
        quiet, state = state == "silent", "ok" if state == "silent" else state
        with self.lock:
            self._notified_turns.discard((thread, turn))
            self.turn_done[turn] = state
            self._event({"type": "turn", "thread": thread, "turn": turn, "state": state}, persist=True)
            self._event({"type": "tools", "thread": thread, "turn": turn}, persist=False)
            self.turns.pop((thread, turn), None)
            alert = None
            if state == "ok" and not quiet:
                rows = [m for m in self.mem_messages.values() if m["turn"] == turn] + [
                    self._decode(r) for r in self.db.execute("SELECT * FROM messages WHERE turn=? ORDER BY id", (turn,))]
                if rows and not any(m["kind"] == "reply" for m in rows):
                    said = [m for m in rows if m["kind"] == "interim" and not m["deleted"]]
                    if said:
                        last = max(said, key=lambda m: m["id"])
                        alert = self._alert_for(dict(last, kind="reply"), last["id"] in self.mem_messages, edit=False)
        if alert:
            self.on_alert(alert)

    # ----------------------------------------------------------- turn events
    def turn_event(self, thread: int, ev: dict, *, private: bool) -> int:
        """Store and stream one event of the turn event stream. A private
        conversation's are held in memory only."""
        with self.lock:
            data = ev.get("data") or {}
            out = {"type": "turn_event", "thread": thread, "turn": ev.get("turn"), "event": ev["type"],
                   "data": _client_data(data), "at": ev.get("at") or time.time()}
            if ev["type"] == "request.resolved" and isinstance(out["data"].get("message"), int):
                self._queue_clear(thread, resolved=out["data"]["message"])
            seq = self._event(out, persist=False)
            out["seq"] = seq
            if private or self.is_private(thread):
                self.mem_turn_events.append(out)
                del self.mem_turn_events[:-5000]
            else:
                self.db.execute("INSERT INTO turn_events(seq, thread, turn, type, data, at) VALUES(?,?,?,?,?,?)",
                                (seq, thread, out["turn"], out["event"],
                                 json.dumps(data, ensure_ascii=False, separators=(",", ":")), out["at"]))
            return seq

    def turn_events(self, thread: int, turn: str | None = None, since: int = 0, limit: int = 2000) -> list[dict]:
        """Events after `since`, oldest first, as app clients receive them."""
        with self.lock:
            if turn:
                rows = self.db.execute("SELECT * FROM turn_events WHERE thread=? AND turn=? AND seq>? ORDER BY seq LIMIT ?",
                                       (thread, turn, since, limit)).fetchall()
            else:
                rows = self.db.execute("SELECT * FROM turn_events WHERE thread=? AND seq>? ORDER BY seq LIMIT ?",
                                       (thread, since, limit)).fetchall()
            out = [self._turn_event_json(r) for r in rows]
            out += [e for e in self.mem_turn_events if e["thread"] == thread and e["seq"] > since
                    and (not turn or e["turn"] == turn)]
            return sorted(out, key=lambda e: e["seq"])[:limit]

    def turn_events_page(self, thread: int, before: int | None = None, turns: int = 8) -> dict:
        """The newest `turns` whole turns before `before` (or the newest of
        all), oldest first, and whether anything older remains. A device that
        has never seen a conversation renders its latest turns from this
        instead of replaying the whole history from the first event."""
        turns = max(1, min(int(turns), 200))
        upper = before if before is not None else 1 << 62
        with self.lock:
            start = self.db.execute(
                "SELECT seq FROM turn_events WHERE thread=? AND type='turn.started' AND seq<? "
                "ORDER BY seq DESC LIMIT 1 OFFSET ?", (thread, upper, turns - 1)).fetchone()
            floor = start["seq"] if start else 0
            rows = self.db.execute("SELECT * FROM turn_events WHERE thread=? AND seq>=? AND seq<? ORDER BY seq",
                                   (thread, floor, upper)).fetchall()
            out = [self._turn_event_json(r) for r in rows]
            out += [e for e in self.mem_turn_events if e["thread"] == thread and floor <= e["seq"] < upper]
            older = bool(floor) and self.db.execute(
                "SELECT 1 FROM turn_events WHERE thread=? AND seq<? LIMIT 1", (thread, floor)).fetchone() is not None
            return {"events": sorted(out, key=lambda e: e["seq"]), "older": older}

    def tool_detail(self, thread: int, turn: str, tool: str) -> dict:
        """One call's whole input and output, for a client that asked for brief events."""
        out = {}
        with self.lock:
            rows = [self._turn_event_json(r) for r in self.db.execute(
                "SELECT * FROM turn_events WHERE thread=? AND turn=? AND type IN ('tool.started','tool.finished') "
                "ORDER BY seq", (thread, turn))]
            rows += [e for e in self.mem_turn_events if e["thread"] == thread and e["turn"] == turn]
        for e in rows:
            if e["event"] in ("tool.started", "tool.finished") and e["data"].get("id") == tool:
                out.update({k: e["data"][k] for k in ("input", "output") if e["data"].get(k) is not None})
        if not out:
            raise NotFound(tool)
        return out

    @staticmethod
    def _turn_event_json(r) -> dict:
        return {"seq": r["seq"], "thread": r["thread"], "turn": r["turn"], "event": r["type"],
                "data": _client_data(_load(r["data"]) or {}), "at": r["at"]}

    # ------------------------------------------------------------------ inbox
    @staticmethod
    def _inbox_json(row) -> dict:
        out = {"id": row["id"], "kind": row["kind"], "title": row["title"] or "",
               "markdown": row["markdown"] or "", "at": row["at"], "state": row["state"]}
        buttons = _load(row["buttons"])
        if buttons:
            out["buttons"] = [[{"text": b["text"], **({"data": b["callback_data"]} if "callback_data" in b else {}),
                                **({"url": b["url"]} if "url" in b else {})} for b in r] for r in buttons]
        if row["thread"] is not None:
            out["thread"] = row["thread"]
        if row["message_id"] is not None:
            out["message_id"] = row["message_id"]
        return out

    def _inbox_files(self, row, out: dict) -> dict:
        files = _load(row["files"])
        if files:
            out["files"] = [self._file_json(f) for f in files]
        return out

    def _inbox_item(self, row) -> dict:
        return self._inbox_files(row, self._inbox_json(row))

    def _belongs_in_inbox(self, m: dict) -> bool:
        """The inbox is the Updates conversation as clients show it. A turn's
        own messages there (someone replied in it) are a conversation, and
        imported history is from before the inbox."""
        return bool(self.updates_thread and m["thread"] == self.updates_thread and m["from_bot"]
                    and not m.get("turn") and not m.get("src") and m["kind"] in ("notice", "request"))

    @staticmethod
    def _inbox_kind(m: dict) -> str:
        return ("request" if m["kind"] == "request" and m.get("buttons") else
                "file" if m.get("files") else "notice")

    def inbox_backfill(self) -> int:
        """File Updates messages that are missing from the inbox. From 12 to
        21 Dec 2026 only a scheduled run's output was filed, so alerts and
        obligation cards sat in a conversation no client listed. Safe to
        repeat; the daemon runs it on every start."""
        if not self.updates_thread:
            return 0
        with self.lock:
            topic = self.db.execute("SELECT read_id FROM topics WHERE thread=?", (self.updates_thread,)).fetchone()
            rows = self.db.execute("SELECT * FROM messages WHERE thread=? AND deleted=0 AND from_bot=1 AND src IS NULL "
                                   "AND id NOT IN (SELECT message_id FROM inbox WHERE message_id IS NOT NULL) "
                                   "ORDER BY id", (self.updates_thread,)).fetchall()
            count = 0
            for row in rows:
                m = self._decode(row)
                if not self._belongs_in_inbox(m):
                    continue
                kind = self._inbox_kind(m)
                self._inbox_insert(m, kind, None)
                state = ("done" if m["kind"] == "request" and kind != "request" else
                         "seen" if kind != "request" and topic and m["id"] <= (topic["read_id"] or 0) else "new")
                self.db.execute("UPDATE inbox SET state=? WHERE message_id=?", (state, m["id"]))
                count += 1
            return count

    def _inbox_insert(self, m: dict, kind: str, title: str | None) -> dict:
        kind = kind if kind in INBOX_KINDS else "notice"
        markdown = m.get("markdown") or m.get("plain") or ""
        title = (title or _title(markdown) or (self._files_preview(m.get("files")) if m.get("files") else "")
                 or "Update")[:200]
        self.db.execute("INSERT OR IGNORE INTO inbox(kind, title, markdown, buttons, files, at, state, thread, "
                        "message_id, updated) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (kind, title, markdown, _json(m.get("buttons")), _json(m.get("files")), m["date"], "new",
                         m["thread"], m["id"], m["date"]))
        return self._inbox_by_message(m["id"])

    def _inbox_by_message(self, message_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM inbox WHERE message_id=?", (message_id,)).fetchone()
        return self._inbox_item(row) if row else None

    def _inbox_follow(self, m: dict) -> None:
        """A message in the inbox changed: the item shows its new text and
        buttons, and a request whose buttons are gone has been answered."""
        row = self.db.execute("SELECT * FROM inbox WHERE message_id=?", (m["id"],)).fetchone()
        if not row:
            return
        state = row["state"]
        if row["kind"] == "request" and not m.get("buttons"):
            state = "done"
        markdown = "" if m.get("deleted") else (m.get("markdown") or m.get("plain") or "")
        self.db.execute("UPDATE inbox SET markdown=?, buttons=?, state=?, updated=? WHERE id=?",
                        (markdown, _json(m.get("buttons")), state, time.time(), row["id"]))
        self._event({"type": "inbox", "item": self._inbox_by_message(m["id"])}, persist=True)

    def _inbox_close(self, message_id: int) -> None:
        """The message behind an item was deleted: nothing is left to do."""
        row = self.db.execute("SELECT id FROM inbox WHERE message_id=? AND state!='done'", (message_id,)).fetchone()
        if row:
            self.db.execute("UPDATE inbox SET state='done', updated=? WHERE id=?", (time.time(), row["id"]))
            self._event({"type": "inbox", "item": self._inbox_by_message(message_id)}, persist=True)

    def inbox(self, before=None, limit: int = 50) -> list[dict]:
        """Newest first, by when each was sent: backfilled items have ids out
        of order. `before` is the id of the last item already held."""
        limit = max(1, min(int(limit or 50), 200))
        with self.lock:
            at, last = 2 ** 62, 2 ** 62
            if before not in (None, ""):
                last = int(before)
                row = self.db.execute("SELECT at FROM inbox WHERE id=?", (last,)).fetchone()
                if row is None:
                    raise NotFound(last)
                at = row["at"]
            rows = self.db.execute("SELECT * FROM inbox WHERE (at, id) < (?, ?) ORDER BY at DESC, id DESC LIMIT ?",
                                   (at, last, limit)).fetchall()
            return [self._inbox_item(r) for r in rows]

    def patch_inbox(self, item_id: int, state: str, *, device=None) -> dict:
        if state not in INBOX_STATES:
            raise ValueError("state")
        with self.lock:
            row = self.db.execute("SELECT * FROM inbox WHERE id=?", (int(item_id),)).fetchone()
            if not row:
                raise NotFound(item_id)
            self.db.execute("UPDATE inbox SET state=?, updated=? WHERE id=?", (state, time.time(), row["id"]))
            item = self._inbox_item(self.db.execute("SELECT * FROM inbox WHERE id=?", (row["id"],)).fetchone())
            self._event({"type": "inbox", "item": item}, persist=True)
            # Seen in the inbox is read in the conversation behind it, which
            # also takes its notification off the other device.
            if state != "new" and row["thread"] is not None and row["thread"] == self.updates_thread \
                    and row["message_id"] is not None:
                self.mark_read(row["thread"], row["message_id"], device=device)
                if state == "done" and row["kind"] == "request":
                    self._queue_clear(row["thread"], resolved=row["message_id"])
            return item

    def inbox_done(self, message_id: int) -> None:
        """A request in the inbox was answered (tapped)."""
        with self.lock:
            row = self.db.execute("SELECT * FROM inbox WHERE message_id=? AND kind='request' AND state!='done'",
                                  (int(message_id),)).fetchone()
            if row:
                self.db.execute("UPDATE inbox SET state='done', updated=? WHERE id=?", (time.time(), row["id"]))
                self._event({"type": "inbox", "item": self._inbox_by_message(message_id)}, persist=True)

    def needs_you(self) -> int:
        with self.lock:
            return self.db.execute("SELECT count(*) FROM inbox WHERE kind='request' AND state!='done'").fetchone()[0]

    # ----------------------------------------------------------------- queue
    @staticmethod
    def _queue_json(row) -> dict:
        out = {"id": row["id"], "thread": row["thread"], "text": row["text"] or "", "at": row["created"]}
        if row.get("reply_to"):
            out["reply_to"] = row["reply_to"]
        files = row["files"] if isinstance(row["files"], list) else _load(row["files"])
        if files:
            out["files"] = files
        return out

    def queue_add(self, thread: int, text: str, *, reply_to=None, files=()) -> dict:
        """Hold a message until the conversation's running turn ends. Files are
        claimed now, so an upload cannot expire while it waits."""
        text = (text or "").strip("\n")
        files = list(files or [])
        if len(text) > 100000 or len(files) > 10 or not (text.strip() or files):
            raise ValueError("message")
        with self.lock:
            topic = self.db.execute("SELECT bot FROM topics WHERE thread=?", (thread,)).fetchone()
            if not topic:
                raise NotFound(thread)
            if topic["bot"] != MAIN:
                raise ValueError("That conversation belongs to another bot and takes no messages.")
            if reply_to is not None:
                ref = self._row(int(reply_to))
                if not ref or ref["thread"] != thread:
                    raise ValueError("reply_to")
            private = self.is_private(thread)
            for f in files:
                self._claim_upload(f, private)
            now = time.time()
            if private:
                self._mem_queue_id += 1
                row = {"id": self._mem_queue_id, "thread": thread, "text": text,
                       "reply_to": int(reply_to) if reply_to else None, "files": files, "created": now}
                self.mem_queue[row["id"]] = row
            else:
                qid = self.db.execute("INSERT INTO queued(thread, text, reply_to, files, created) VALUES (?,?,?,?,?)",
                                      (thread, text, int(reply_to) if reply_to else None, _json(files), now)).lastrowid
                row = dict(self.db.execute("SELECT * FROM queued WHERE id=?", (qid,)).fetchone())
            self._queue_event(thread)
            return self._queue_json(row)

    def queued(self, thread: int | None = None) -> list[dict]:
        with self.lock:
            rows = [dict(r) for r in (self.db.execute("SELECT * FROM queued ORDER BY id").fetchall())]
            rows += sorted(self.mem_queue.values(), key=lambda r: r["id"])
            return [self._queue_json(r) for r in rows if thread is None or r["thread"] == thread]

    def queue_remove(self, item_id: int) -> dict:
        with self.lock:
            row = self.mem_queue.pop(int(item_id), None)
            if row is None:
                found = self.db.execute("SELECT * FROM queued WHERE id=?", (int(item_id),)).fetchone()
                if not found:
                    raise NotFound(item_id)
                row = dict(found)
                self.db.execute("DELETE FROM queued WHERE id=?", (row["id"],))
            self._queue_event(row["thread"])
            return self._queue_json(row)

    def queue_take(self, thread: int) -> list[dict]:
        """Every message waiting in a conversation, oldest first, removed."""
        with self.lock:
            items = self.queued(thread)
            if not items:
                return []
            for item in items:
                if self.mem_queue.pop(item["id"], None) is None:
                    self.db.execute("DELETE FROM queued WHERE id=?", (item["id"],))
            self._queue_event(thread)
            return items

    def queued_threads(self) -> list[int]:
        with self.lock:
            threads = {r[0] for r in self.db.execute("SELECT DISTINCT thread FROM queued")}
            return sorted(threads | {r["thread"] for r in self.mem_queue.values()})

    def _queue_event(self, thread: int) -> None:
        self._event({"type": "queue", "thread": thread, "queued": self.queued(thread)},
                    persist=not self.is_private(thread))

    def recent_turn_events(self, thread: int, types, limit: int = 3000) -> list[dict]:
        """A conversation's latest turn events of some types, oldest first
        (for the context panel)."""
        types = list(types)
        marks = ",".join("?" * len(types))
        with self.lock:
            rows = self.db.execute(f"SELECT * FROM turn_events WHERE thread=? AND type IN ({marks}) "
                                   "ORDER BY seq DESC LIMIT ?", (thread, *types, limit)).fetchall()
            out = [{"seq": r["seq"], "turn": r["turn"], "event": r["type"], "data": _load(r["data"]) or {},
                    "at": r["at"]} for r in rows]
            out += [e for e in self.mem_turn_events if e["thread"] == thread and e["event"] in types]
            return sorted(out, key=lambda e: e["seq"])[-limit:]

    # --------------------------------------------------------- notifications
    def settings(self) -> dict:
        with self.lock:
            raw = self._meta("notify_defaults")
        stored = json.loads(raw) if raw else {}
        return {"notify": {k: bool(stored.get(k, v)) for k, v in DEFAULTS.items()}}

    def patch_settings(self, body: dict) -> dict:
        notify = (body or {}).get("notify", body) or {}
        if not isinstance(notify, dict) or any(k not in DEFAULTS for k in notify):
            raise ValueError("settings")
        with self.lock:
            current = self.settings()["notify"]
            current.update({k: bool(v) for k, v in notify.items()})
            self._set_meta("notify_defaults", json.dumps(current))
            out = {"notify": current}
            self._event({"type": "settings", "settings": out}, persist=True)
            return out

    def _alert_for(self, m: dict, private: bool, *, edit: bool, old_kind=None) -> dict | None:
        topic = self.db.execute("SELECT name, notify FROM topics WHERE thread=?", (m["thread"],)).fetchone()
        defaults = self.settings()["notify"]
        if self.phone_interim and not self._meta("notify_defaults"):
            defaults["interim"] = True
        if not topic or not should_notify(m["kind"], topic["notify"], defaults,
                                          edit=edit, old_kind=old_kind):
            return None
        if private:
            body = "New message"
        else:
            body = preview(m["plain"] or self._files_preview(m["files"]) or "New message", 180)
        # What the app itself counts: unread conversations, with the inbox
        # standing in for the Updates conversation.
        badge = self.db.execute("SELECT coalesce(sum(unread),0) FROM topics WHERE archived=0 AND thread IS NOT ?",
                                (self.updates_thread,)).fetchone()[0]
        badge += self.db.execute("SELECT count(*) FROM inbox WHERE state='new' OR (kind='request' AND state!='done')"
                                 ).fetchone()[0]
        quiet = False
        if m["turn"] and m["kind"] in ("progress", "interim"):
            key = (m["thread"], m["turn"])
            quiet = key in self._notified_turns
            self._notified_turns.add(key)
        title = topic["name"]
        if not private and self._belongs_in_inbox(m):
            # An inbox item alerts as itself, not as the conversation behind it.
            rest = preview((m["plain"] or "").strip().partition("\n")[2], 180)
            title, body = (_title(m["markdown"] or m["plain"]), rest) if rest else ("Inbox", body)
        return {"kind": m["kind"], "quiet": quiet, "title": title, "body": body, "thread": m["thread"], "badge": badge,
                "info": {"chat_id": api_chat(self.chat_id), "thread_id": m["thread"], "message_id": m["id"]}}

    def awaiting(self, alert: dict) -> bool:
        """Whether an alert held back is still about something unread."""
        info = alert.get("info") or {}
        with self.lock:
            m = self._row(int(info.get("message_id") or 0))
            topic = self.topic(alert.get("thread", 0))
            if not m or m["deleted"] or not topic or (topic["read"] or 0) >= m["id"]:
                return False
            if alert.get("kind") == "request" and not m["buttons"] and m["edit_date"]:
                return False        # answered: its buttons are gone
            item = self._inbox_by_message(m["id"])
            return not item or item["state"] == "new"

    def read_marks(self, limit: int = 20) -> dict:
        """How far the conversations used last have been read."""
        with self.lock:
            return {str(r[0]): r[1] for r in self.db.execute(
                "SELECT thread, read_id FROM topics WHERE read_id>0 AND private=0 "
                "ORDER BY last_date DESC LIMIT ?", (limit,))}

    # ------------------------------------------------------------- push tokens
    def save_push_token(self, device: str, token: str):
        if not re.fullmatch("[0-9a-f]{32,512}", token or ""):
            raise ValueError("token")
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO push_tokens VALUES(?,?,?)", (device, token, time.time()))

    def push_tokens(self) -> list[str]:
        with self.lock:
            return [r[0] for r in self.db.execute("SELECT token FROM push_tokens WHERE token IS NOT NULL ORDER BY device")]

    def push_devices(self) -> list[tuple[str, str]]:
        with self.lock:
            return [(r[0], r[1]) for r in self.db.execute(
                "SELECT device, token FROM push_tokens WHERE token IS NOT NULL ORDER BY device")]

    def drop_push_token(self, device: str, token: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM push_tokens WHERE device=? AND token=?", (device, token))

    def push_token(self, device: str = "phone") -> str | None:
        with self.lock:
            row = self.db.execute("SELECT token FROM push_tokens WHERE device=?", (device,)).fetchone()
            return row[0] if row else None

    # ------------------------------------------------------------ maintenance
    def sweep(self, keep_days: float = 30):
        now = time.time()
        with self.lock:
            for fid, (_meta, _data, expires) in list(self.pending_uploads.items()):
                if expires < now:
                    del self.pending_uploads[fid]
            for fid, until in list(self.dropping_files.items()):
                if until < now:
                    del self.dropping_files[fid]
                    if not any(fid in (m.get("files") or []) for m in self.mem_messages.values()):
                        self.mem_files.pop(fid, None)
            for qid, entry in list(self.callbacks.items()):
                if entry[2] < now - 3600:
                    del self.callbacks[qid]
            for key, seen in list(self.turns.items()):
                if seen < now - 3 * 3600:
                    del self.turns[key]
            self.db.execute("DELETE FROM updates WHERE created<?", (now - 86400,))
            self.db.execute("DELETE FROM events WHERE seq < (SELECT coalesce(max(seq),0) FROM events) - ?",
                            (KEEP_EVENTS,))
            if keep_days and keep_days > 0:
                self.db.execute("DELETE FROM turn_events WHERE at<?", (now - keep_days * 86400,))

    def close(self):
        with self.lock:
            self.db.close()


def _chat(value):
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return value
    return value
