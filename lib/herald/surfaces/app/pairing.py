"""Device pairing for the app: address pins, one-time codes, and the device list.

Two ways in, both ending with a device token's SHA-256 pinned in chat.db
(table `devices`), which is what every later request is checked against:

- By address (the original way): `surfaces.app.devices` maps a tailnet
  address to a device name, and the first token that address presents is
  pinned under that name.
- By code: `herald app pair` stores the digest of a one-time code (eight
  characters, ten minutes, single use). `POST /v1/pair` with that code pins
  the presented token under a new device name. Five wrong codes in ten
  minutes lock pairing for ten minutes, whichever address sent them.

Codes are stored hashed; a code shown in a terminal never sits in a file. The
device tokens themselves are never stored, only their digests. chat.db is a
secret path (docs/app.md), so a session can neither read nor forge a pin.

That is also why a device's push relay entry (relay.py) is kept here and not
beside its push token in native.db: whoever reads it can send the phone an
alert that looks like Herald's.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path

ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I/L
CODE_LENGTH = 8
CODE_TTL = 600
FAILURES = 5
WINDOW = 600
LOCK = 600
TOKEN = re.compile("[a-f0-9]{64}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")
#: Tailscale's address ranges: the CGNAT block and its IPv6 ULA prefix.
TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))

_lock = threading.Lock()


class PairError(Exception):
    """A pairing request that failed: `status` 403 (bad code) or 429 (locked)."""

    def __init__(self, message: str, status: int = 403, retry_after: int = 0):
        super().__init__(message)
        self.status, self.retry_after = status, retry_after


def connect(root: Path) -> sqlite3.Connection:
    Path(root).mkdir(parents=True, exist_ok=True, mode=0o700)
    c = sqlite3.connect(str(Path(root) / "chat.db"), timeout=10)
    c.execute("CREATE TABLE IF NOT EXISTS devices(name PRIMARY KEY, digest)")
    cols = {r[1] for r in c.execute("PRAGMA table_info(devices)")}
    if "via" not in cols:
        c.execute("ALTER TABLE devices ADD COLUMN via TEXT")
    if "paired" not in cols:
        c.execute("ALTER TABLE devices ADD COLUMN paired REAL")
    c.execute("CREATE TABLE IF NOT EXISTS pair_codes(digest TEXT PRIMARY KEY, name TEXT, created REAL, "
              "expires REAL, used REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS pair_failures(at REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS push_relays(device TEXT PRIMARY KEY, url TEXT, handle TEXT, "
              "secret TEXT, key TEXT, saved REAL)")
    c.commit()
    return c


def tailnet(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address((ip or "").split("%")[0])
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return any(addr in net for net in TAILNET)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def normalize(code: str) -> str:
    return re.sub(r"[\s-]+", "", str(code or "")).upper()


def new_code(root: Path, name: str | None = None, ttl: int = CODE_TTL) -> str:
    """A fresh one-time code; only its digest is stored."""
    if name is not None and not NAME.fullmatch(name):
        raise ValueError("a device name is 1 to 40 letters, digits, spaces, dots, dashes or underscores")
    code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
    now = time.time()
    with _lock:
        c = connect(root)
        try:
            with c:
                c.execute("DELETE FROM pair_codes WHERE expires<? OR used IS NOT NULL", (now - 86400,))
                c.execute("INSERT INTO pair_codes VALUES (?,?,?,?,NULL)", (_digest(code), name, now, now + ttl))
        finally:
            c.close()
    return code


def locked(root: Path) -> int:
    """Seconds until pairing opens again, or 0."""
    now = time.time()
    c = connect(root)
    try:
        rows = [r[0] for r in c.execute("SELECT at FROM pair_failures WHERE at>? ORDER BY at",
                                        (now - WINDOW - LOCK,))]
    finally:
        c.close()
    # Locked for LOCK seconds after the failure that made FAILURES within WINDOW.
    for i in range(FAILURES - 1, len(rows)):
        if rows[i] - rows[i - FAILURES + 1] <= WINDOW and now < rows[i] + LOCK:
            return int(rows[i] + LOCK - now) + 1
    return 0


def _unique(c, name: str) -> str:
    taken = {r[0] for r in c.execute("SELECT name FROM devices")}
    if name not in taken:
        return name
    n = 2
    while f"{name}-{n}" in taken:
        n += 1
    return f"{name}-{n}"


def redeem(root: Path, code: str, token: str, name: str | None = None) -> str:
    """Pin `token` under a new device name if `code` is valid. Returns the name:
    the one given to `herald app pair --name`, else the one the app sends."""
    wait = locked(root)
    if wait:
        raise PairError("pairing is locked after too many wrong codes", 429, wait)
    if not TOKEN.fullmatch(token or ""):
        raise PairError("the device token must be 64 lowercase hex characters", 400)
    if name is not None and name != "" and not NAME.fullmatch(str(name)):
        raise PairError("invalid device name", 400)
    now = time.time()
    device = None
    with _lock:
        c = connect(root)
        try:
            with c:
                row = c.execute("SELECT digest, name, expires, used FROM pair_codes WHERE digest=?",
                                (_digest(normalize(code)),)).fetchone()
                if row is None or row[3] is not None or row[2] < now:
                    # Committed with the transaction, so the lock counts it.
                    c.execute("INSERT INTO pair_failures VALUES (?)", (now,))
                    c.execute("DELETE FROM pair_failures WHERE at<?", (now - WINDOW - LOCK,))
                else:
                    c.execute("UPDATE pair_codes SET used=? WHERE digest=?", (now, row[0]))
                    digest = _digest(token)
                    existing = c.execute("SELECT name FROM devices WHERE digest=?", (digest,)).fetchone()
                    if existing:
                        c.execute("UPDATE devices SET via='code' WHERE name=?", (existing[0],))
                        device = existing[0]
                    else:
                        device = _unique(c, str(row[1] or name or "device").strip())
                        c.execute("INSERT INTO devices(name, digest, via, paired) VALUES (?,?,?,?)",
                                  (device, digest, "code", now))
        finally:
            c.close()
    if device is None:
        raise PairError("that code is wrong, used or expired")
    return device


def authorize(root: Path, ip: str, token: str, devices: dict) -> str | None:
    """The device name for this source address and token, or None.

    A token paired by code is accepted from any address the server lets
    connect. A listed address pins the first token it presents under its
    configured name, and is refused a different one from then on."""
    if not TOKEN.fullmatch(token or ""):
        return None
    digest = _digest(token)
    named = (devices or {}).get(ip)
    with _lock:
        c = connect(root)
        try:
            with c:
                row = c.execute("SELECT name, via FROM devices WHERE digest=?", (digest,)).fetchone()
                if row and (row[1] == "code" or row[0] == named):
                    return row[0]
                if not named:
                    return None
                c.execute("INSERT OR IGNORE INTO devices(name, digest, via, paired) VALUES (?,?,?,?)",
                          (named, digest, "address", time.time()))
                pinned = c.execute("SELECT digest FROM devices WHERE name=?", (named,)).fetchone()[0]
        finally:
            c.close()
    return named if pinned and hmac.compare_digest(pinned, digest) else None


def devices(root: Path, configured: dict | None = None) -> list[dict]:
    """Every pinned device, plus configured addresses that have not pinned yet."""
    c = connect(root)
    try:
        rows = c.execute("SELECT name, via, paired FROM devices ORDER BY coalesce(paired, 0), name").fetchall()
    finally:
        c.close()
    by_name = {ip_name: ip for ip, ip_name in (configured or {}).items()}
    out = [{"name": name, "via": via or "address", "paired": paired, "address": by_name.get(name)}
           for name, via, paired in rows]
    seen = {d["name"] for d in out}
    out += [{"name": name, "via": "address", "paired": None, "address": ip}
            for ip, name in (configured or {}).items() if name not in seen]
    return out


def forget(root: Path, name: str) -> bool:
    """Remove a device's pin, push token and relay entry. A listed address can then
    pin a new token (a reinstalled app); a code-paired device must pair again."""
    with _lock:
        c = connect(root)
        try:
            with c:
                gone = c.execute("DELETE FROM devices WHERE name=?", (name,)).rowcount
                c.execute("DELETE FROM push_relays WHERE device=?", (name,))
        finally:
            c.close()
    native = Path(root) / "native.db"
    if native.exists():
        try:
            n = sqlite3.connect(str(native), timeout=10)
            try:
                with n:
                    n.execute("DELETE FROM push_tokens WHERE device=?", (name,))
            finally:
                n.close()
        except sqlite3.Error:
            pass
    return bool(gone)


def save_relay(root: Path, device: str, entry: dict | None) -> None:
    """Keep the relay a device is alerted through, or with None go back to
    alerting it directly."""
    with _lock:
        c = connect(root)
        try:
            # Digests were safe to leave to the directory's mode; this is not.
            os.chmod(Path(root) / "chat.db", 0o600)
            with c:
                if entry is None:
                    c.execute("DELETE FROM push_relays WHERE device=?", (device,))
                else:
                    c.execute("INSERT OR REPLACE INTO push_relays VALUES (?,?,?,?,?,?)",
                              (device, entry["url"], entry["handle"], entry["secret"], entry["key"], time.time()))
        finally:
            c.close()


def relay(root: Path, device: str) -> dict | None:
    c = connect(root)
    try:
        row = c.execute("SELECT url, handle, secret, key FROM push_relays WHERE device=?", (device,)).fetchone()
    finally:
        c.close()
    return dict(zip(("url", "handle", "secret", "key"), row)) if row else None


def drop_relay(root: Path, device: str, handle: str) -> bool:
    """Forget an entry the relay no longer knows, unless the device has
    registered again since."""
    with _lock:
        c = connect(root)
        try:
            with c:
                return bool(c.execute("DELETE FROM push_relays WHERE device=? AND handle=?",
                                      (device, handle)).rowcount)
        finally:
            c.close()


def pending_codes(root: Path) -> int:
    c = connect(root)
    try:
        return c.execute("SELECT count(*) FROM pair_codes WHERE used IS NULL AND expires>?",
                         (time.time(),)).fetchone()[0]
    finally:
        c.close()
