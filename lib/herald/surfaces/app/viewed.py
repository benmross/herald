"""The images a model looked at, for the app to show.

Every engine runs on this machine and keeps what its image tool returned in the
session's own transcript, already scaled down. So nothing is copied here: a
small index says which line of which transcript holds a step's image, and the
image is read from there when somebody opens the step.

Only steps recorded in the app's turn events are indexed. A private
conversation's events never reach the database, so its images cannot be found.

The scan reads each transcript once, from where it last stopped, in a separate
low-priority process (`python -m herald.surfaces.app.viewed <app data dir>`), because
parsing gigabytes in the daemon would hold up every conversation.
"""
from __future__ import annotations

import base64
import fcntl
import glob
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

IMAGE = re.compile(r"\.(?:png|jpe?g|gif|webp|heic|bmp|tiff?)$", re.I)
NAMES = ("Read", "imageView", "image_view", "view_image")
PREFIX = "view."
_USE = re.compile(rb'"tool_use_id"\s*:\s*"([^"]+)"')

SCHEMA = """
CREATE TABLE IF NOT EXISTS want(tool TEXT PRIMARY KEY, thread INTEGER, turn TEXT, path TEXT);
CREATE TABLE IF NOT EXISTS found(tool TEXT, n INTEGER, file TEXT, at INTEGER, size INTEGER, k INTEGER,
    PRIMARY KEY(tool, n));
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, done INTEGER, waiting TEXT);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value);
"""


def roots() -> list[str]:
    home = os.path.expanduser("~")
    return [f"{home}/.claude/projects/**/*.jsonl", f"{home}/.codex*/sessions/**/*.jsonl"]


def _connect(root: Path) -> sqlite3.Connection:
    old = os.umask(0o077)
    try:
        c = sqlite3.connect(Path(root) / "viewed.db", timeout=20)
    finally:
        os.umask(old)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(SCHEMA)
    return c


def _is_view(data: dict) -> tuple[bool, str]:
    given = data.get("input")
    if isinstance(given, str) and given.startswith("{"):
        try:
            given = json.loads(given)
        except ValueError:
            given = {}
    path = str((given.get("file_path") or given.get("path") or "") if isinstance(given, dict) else given or "")
    name = data.get("name")
    return (name in NAMES and (name != "Read" or bool(IMAGE.search(path)))), path


def _collect(root: Path, c: sqlite3.Connection) -> float:
    """Note image steps new in the app's events. Returns the oldest one's time."""
    row = c.execute("SELECT value FROM meta WHERE key='seq'").fetchone()
    since = int(row[0]) if row else 0
    events = sqlite3.connect(f"file:{Path(root) / 'native.db'}?mode=ro", uri=True, timeout=20)
    try:
        first = events.execute("SELECT min(at) FROM turn_events").fetchone()[0] or 0.0
        top = since
        for seq, thread, turn, data in events.execute(
                "SELECT seq, thread, turn, data FROM turn_events WHERE seq>? AND type='tool.started' ORDER BY seq", (since,)):
            top = seq
            if not any(f'"{n}"' in data for n in NAMES):
                continue
            d = json.loads(data)
            yes, path = _is_view(d) if isinstance(d, dict) else (False, "")
            if yes and d.get("id"):
                c.execute("INSERT OR REPLACE INTO want VALUES(?,?,?,?)", (str(d["id"]), thread, turn, path))
        c.execute("INSERT OR REPLACE INTO meta VALUES('seq', ?)", (top,))
        c.commit()
        return first
    finally:
        events.close()


def _claude(line: bytes, wanted: set) -> list[tuple[str, int, int]]:
    """(tool, first image, images) for each wanted result in this line."""
    if b'"tool_result"' not in line or b'"image"' not in line:
        return []
    if not any(m.decode(errors="replace") in wanted for m in _USE.findall(line)):
        return []
    out, k = [], 0
    for block in (json.loads(line).get("message") or {}).get("content") or []:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        images = sum(1 for x in block.get("content") or [] if isinstance(x, dict) and x.get("type") == "image")
        if images and block.get("tool_use_id") in wanted:
            out.append((block["tool_use_id"], k, images))
        k += images
    return out


def _images(line: bytes) -> list[tuple[str, str]]:
    """(mime, base64) of every image in a transcript line, in order."""
    d = json.loads(line)
    out = []
    for block in (d.get("message") or {}).get("content") or []:
        if isinstance(block, dict) and block.get("type") == "tool_result" and isinstance(block.get("content"), list):
            for x in block["content"]:
                if isinstance(x, dict) and x.get("type") == "image" and (x.get("source") or {}).get("data"):
                    out.append((x["source"].get("media_type") or "image/jpeg", x["source"]["data"]))
    output = (d.get("payload") or {}).get("output")
    for x in output if isinstance(output, list) else []:
        m = re.match(r"data:(image/[\w.+-]+);base64,", str(x.get("image_url") or "")[:80]) if isinstance(x, dict) else None
        if m:
            out.append((m[1], x["image_url"][m.end():]))
    return out


class _Codex:
    """Codex runs image views inside a script. Its log has an ImageView entry
    per file, with the id the app knows, then the script's output with all the
    images. With several, the script's own order of paths says which is which;
    when that cannot be told, each step gets the whole set."""

    def __init__(self, waiting):
        self.views = [tuple(v) for v in (waiting or {}).get("views", [])]
        self.script = (waiting or {}).get("script", "")

    @staticmethod
    def _compare(line: bytes, views) -> list[tuple[str, int, int, str]]:
        """Tell images apart by the files they came from, where those still
        exist unchanged. The log's order is usually the script's, but not always,
        and the wrong picture under a name is worse than the whole set."""
        pictures = [base64.b64decode(data) for _, data in _images(line)]
        free, sure, open_ = set(range(len(pictures))), {}, []
        for i, (_, path) in enumerate(views):
            hit = None
            try:
                if os.path.getsize(path) <= 30_000_000:
                    raw = Path(path).read_bytes()
                    hit = next((n for n in sorted(free) if pictures[n] == raw), None)
            except OSError:
                pass
            if hit is None:
                open_.append(i)
            else:
                sure[i] = hit
                free.discard(hit)
        if len(open_) == 1:
            sure[open_[0]] = free.pop()
        return [(tool, sure[i], 1, path) if i in sure else (tool, 0, len(pictures), path)
                for i, (tool, path) in enumerate(views)]

    def state(self):
        return {"views": self.views[-40:], "script": self.script[-20000:]}

    def feed(self, line: bytes) -> list[tuple[str, int, int, str]]:
        if b'"ImageView"' in line and b'"item_completed"' in line:
            item = (json.loads(line).get("payload") or {}).get("item") or {}
            if item.get("type") == "ImageView" and item.get("id"):
                self.views.append((item["id"], str(item.get("path") or "").removeprefix("file://")))
        elif b'"custom_tool_call"' in line:
            p = json.loads(line).get("payload") or {}
            if p.get("type") == "custom_tool_call":
                self.script = str(p.get("input") or "")
        elif b'"input_image"' in line and b'_call_output"' in line and self.views:
            k = len(_images(line))
            views, self.views = self.views, []
            if k == len(views):
                if k > 1:
                    spots = [self.script.find(os.path.basename(path)) if path else -1 for _, path in views]
                    if min(spots) < 0 or len(set(spots)) < k:
                        return self._compare(line, views)
                    views = [v for _, v in sorted(zip(spots, views))]
                return [(tool, i, 1, path) for i, (tool, path) in enumerate(views)]
            if k:
                return [(tool, 0, k, path) for tool, path in views]
        return []


def scan(root: Path, patterns=None) -> int:
    """Index what is new. Returns how many steps were matched."""
    lock = open(Path(root) / "viewed.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    c = _connect(root)
    matched = 0
    try:
        first = _collect(root, c)
        wanted = {r[0] for r in c.execute("SELECT tool FROM want WHERE tool NOT IN (SELECT tool FROM found)")}
        if not wanted:
            return 0
        known = {r["path"]: r for r in c.execute("SELECT * FROM files")}
        for pattern in patterns or roots():
            for path in glob.glob(pattern, recursive=True):
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                row = known.get(path)
                done = row["done"] if row and row["done"] <= st.st_size else 0
                if st.st_mtime < first - 60 or done == st.st_size:
                    continue
                codex = _Codex(json.loads(row["waiting"]) if row and row["waiting"] and done else None) if "/sessions/" in path else None
                with open(path, "rb") as f:
                    f.seek(done)
                    for line in f:
                        if not line.endswith(b"\n"):
                            break       # still being written
                        try:
                            hits = codex.feed(line) if codex else [(*h, None) for h in _claude(line, wanted)]
                        except (ValueError, TypeError, AttributeError):
                            hits = []
                        for tool, start, count, where in hits:
                            if tool not in wanted:
                                continue
                            matched += 1
                            if where:
                                c.execute("UPDATE want SET path=? WHERE tool=?", (where, tool))
                            for n in range(count):
                                c.execute("INSERT OR IGNORE INTO found VALUES(?,?,?,?,?,?)",
                                          (tool, n, path, done, len(line), start + n))
                        done += len(line)
                c.execute("INSERT OR REPLACE INTO files VALUES(?,?,?)",
                          (path, done, json.dumps(codex.state()) if codex else None))
                c.commit()
        return matched
    finally:
        c.close()
        lock.close()


def refresh(root: Path, wait: float | None = None) -> None:
    """Scan in a separate process at the lowest priority."""
    cmd = [sys.executable, "-m", "herald.surfaces.app.viewed", str(root)]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(Path(__file__).resolve().parents[3]), os.environ.get("PYTHONPATH", "")]))
    try:
        subprocess.run(cmd, env=env, timeout=wait or 1800, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       check=False, preexec_fn=(lambda: os.nice(19)) if wait is None else None)
    except (OSError, subprocess.SubprocessError) as exc:
        print("app: image index", type(exc).__name__, file=sys.stderr, flush=True)


def _withheld(path: str) -> bool:
    from ... import think
    return bool(think._SENSITIVE_PATH.search(path or ""))


def _rows(root: Path, tool: str):
    c = _connect(root)
    try:
        want = c.execute("SELECT * FROM want WHERE tool=?", (tool,)).fetchone()
        return want, c.execute("SELECT * FROM found WHERE tool=? ORDER BY n", (tool,)).fetchall()
    finally:
        c.close()


def _read(row) -> tuple[str, bytes] | None:
    try:
        with open(row["file"], "rb") as f:
            f.seek(row["at"])
            images = _images(f.read(row["size"]))
        mime, data = images[row["k"]]
        return mime, base64.b64decode(data)
    except (OSError, ValueError, IndexError):
        return None         # the transcript was moved or rewritten


def files(root: Path, thread: int, turn: str, tool: str) -> list[dict]:
    """What a step looked at, as files the app can open."""
    from .store import image_size
    want, rows = _rows(root, tool)
    if not rows:
        refresh(root, wait=20)
        want, rows = _rows(root, tool)
    if not want or want["thread"] != thread or want["turn"] != turn or _withheld(want["path"]):
        return []
    out = []
    for r in rows[:12]:
        got = _read(r)
        if not got:
            continue
        mime, data = got
        width, height = image_size(data[:65536])
        stem = os.path.splitext(os.path.basename(want["path"] or "") or "image")[0]
        name = stem + (f" {r['n'] + 1}" if len(rows) > 1 else "") + "." + mime.split("/")[1].replace("jpeg", "jpg")
        out.append({"file_id": f"{PREFIX}{r['n']}.{tool}", "name": name, "mime": mime, "size": len(data),
                    **({"width": width, "height": height} if width else {}), "kind": "photo"})
    return out


def open_file(root: Path, file_id: str):
    """(meta, bytes) for an id `files` gave out, or None."""
    m = re.fullmatch(re.escape(PREFIX) + r"(\d{1,3})\.([\w.-]{1,120})", file_id)
    if not m:
        return None
    want, rows = _rows(root, m[2])
    row = next((r for r in rows if r["n"] == int(m[1])), None)
    if not want or not row or _withheld(want["path"]):
        return None
    got = _read(row)
    return ({"mime": got[0], "name": os.path.basename(want["path"] or "") or "image"}, got[1]) if got else None


if __name__ == "__main__":
    began = time.time()
    n = scan(Path(sys.argv[1]))
    print(f"matched {n} in {time.time() - began:.1f} s")
