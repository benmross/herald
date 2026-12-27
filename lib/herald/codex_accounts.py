"""Isolated first-party Codex logins and persistent conversation ownership.

Credentials are read and refreshed only by Codex. This module stores public
account metadata, quota readings and last-used account bindings, never tokens.
Short follow-ups prefer their previous account; exhausted accounts can move
between turns while native transcripts remain in shared local storage.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from contextlib import contextmanager

from . import capacity as quotas
from . import config


class AccountError(RuntimeError):
    pass


def enabled():
    return bool(config.get('engines.codex.accounts.enabled', False))


def configured():
    rows = config.get('engines.codex.accounts.profiles', [])
    if not isinstance(rows, list):
        raise AccountError('Codex account profiles must be a list')
    names, homes = set(), set()
    result = []
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('name'), str)
                or not re.fullmatch(r'[a-zA-Z0-9_-]{1,40}', row['name'])
                or not isinstance(row.get('home'), str) or not row['home']
                or not isinstance(row.get('email'), (str, type(None)))):
            raise AccountError('Invalid Codex account profile')
        home = str(Path(row['home']).expanduser().resolve())
        if row['name'].lower() in names or home in homes:
            raise AccountError('Codex account names and home directories must be unique')
        names.add(row['name'].lower())
        homes.add(home)
        result.append(dict(row, home=home, number=len(result) + 1))
    return result


@contextmanager
def _store():
    path = config.RAW / 'codex-accounts.sqlite3'
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=15)
    try:
        con.execute('CREATE TABLE IF NOT EXISTS bindings (session TEXT PRIMARY KEY, identity TEXT NOT NULL)')
        con.execute('CREATE TABLE IF NOT EXISTS readings (name TEXT PRIMARY KEY, payload TEXT NOT NULL)')
        yield con
        con.commit()
    finally:
        con.close()


def identity(row):
    return {k: row[k] for k in ('name', 'home', 'email')}


def binding(session):
    if not session:
        return None
    with _store() as con:
        row = con.execute('SELECT identity FROM bindings WHERE session=?', (session,)).fetchone()
    return json.loads(row[0]) if row else None


def bind(session, row):
    value = identity(row)
    with _store() as con:
        con.execute('INSERT OR IGNORE INTO bindings VALUES (?,?)', (session, json.dumps(value)))
        saved = json.loads(con.execute('SELECT identity FROM bindings WHERE session=?', (session,)).fetchone()[0])
        if saved != value:
            raise AccountError('This Codex conversation belongs to a different account')


def switch(session, expected, row):
    """An explicit move or quota selection, with concurrent-owner protection."""
    value = identity(row)
    with _store() as con:
        con.execute('BEGIN IMMEDIATE')
        found = con.execute('SELECT identity FROM bindings WHERE session=?', (session,)).fetchone()
        current = json.loads(found[0]) if found else None
        if current != expected:
            raise AccountError('This conversation changed accounts; check /account again')
        con.execute('INSERT OR REPLACE INTO bindings VALUES (?,?)', (session, json.dumps(value)))


def sample(row, *, cached_only=False):
    from . import think, usage
    if cached_only:
        with _store() as con:
            found = con.execute('SELECT payload FROM readings WHERE name=?', (row['name'],)).fetchone()
        return dict(row, **json.loads(found[0])) if found else dict(row, error='No saved usage reading')
    try:
        public = think.codex_account_metadata(row['home'])
        account = public['account']
        if account.get('type') != 'chatgpt' or not account.get('email'):
            raise AccountError('Sign in to a ChatGPT subscription with herald codex-account login ' + row['name'])
        email = account['email'].lower()
        if not row.get('email') or email != row['email'].lower():
            raise AccountError('Codex login does not match this profile; finish its account setup first')
        windows = usage.parse_codex(public['limits'])
        value = {'sampled_at': time.time(), 'windows': windows, 'plan': account.get('planType'), 'error': None}
    except (RuntimeError, OSError, ValueError, KeyError) as exc:
        value = {'sampled_at': time.time(), 'windows': [], 'error': str(exc)}
    with _store() as con:
        con.execute('INSERT OR REPLACE INTO readings VALUES (?,?)', (row['name'], json.dumps(value)))
    return dict(row, **value)


def accounts(*, cached_only=False):
    return [sample(row, cached_only=cached_only) for row in configured()]


def pressure(row):
    if row.get('error') or str(row.get('plan', '')).lower() in ('', 'free', 'none'):
        return None
    try:
        age = time.time() - row['sampled_at']
        windows = row['windows']
        if not windows or not 0 <= age <= 300:
            return None
        for window in windows:
            used, reset = window['used_percent'], window['resets_at']
            if (not math.isfinite(used) or not 0 <= used <= 100
                    or reset is None or reset <= time.time()):
                return None
        return max(w['used_percent'] for w in windows)
    except (ValueError, TypeError, KeyError):
        return None


def target(rows, wanted):
    wanted = str(wanted).strip().lower()
    matches = [r for r in rows if wanted in (str(r['number']), r['name'].lower(), str(r.get('email', '')).lower())]
    if len(matches) != 1:
        raise AccountError('That account is missing or ambiguous. Use /account to see the names.')
    row = matches[0]
    if pressure(row) is None or pressure(row) >= 100:
        raise AccountError('That Codex account has no verified capacity: ' + (row.get('error') or 'check its quota'))
    return row


def select(session=None, preferred=None, *, long=False, need=None):
    """Keep a usable previous account; move at quota without changing models."""
    if not enabled():
        if preferred or (session and (config.RAW / 'codex-accounts.sqlite3').exists() and binding(session)):
            raise AccountError('Codex account routing was disabled; cannot use another login')
        return None
    owner = binding(session) if session else None
    profiles = configured()
    if not profiles:
        raise AccountError('No Codex accounts configured')
    if session or preferred:
        expected = owner or (identity(profiles[0]) if session else preferred)
        matches = [r for r in profiles if identity(r) == expected]
        if len(matches) != 1:
            raise AccountError('The owning Codex account is missing or changed; this conversation is paused')
        row = sample(matches[0])
        if pressure(row) is None:
            raise AccountError('Cannot verify the owning Codex account: ' + (row.get('error') or 'usage unavailable'))
        if preferred and not session and pressure(row) >= 100:
            raise AccountError("The selected Codex account has reached its limit")
        if session and owner is None:
            bind(session, row)
        if (session and pressure(row) >= 100
                and config.get('engines.codex.accounts.switching_enabled', False)):
            ready = [r for r in accounts() if pressure(r) is not None and pressure(r) < 100]
            if ready:
                target_row = min(ready, key=lambda r: (-quotas.rank(quotas.codex(r)), pressure(r)))
                switch(session, identity(row), target_row)
                return target_row
        return row
    rows = accounts()
    ready = [r for r in rows if pressure(r) is not None and pressure(r) < 100]
    if not ready:
        raise AccountError('No Codex account has verified subscription capacity; check herald usage codex')
    if need:
        ready = quotas.open_to(ready, need)
    # Use expiring room first, then the least-used short and weekly windows.
    return min(ready, key=lambda r: (quotas.fits(r, need), -round(quotas.room(r), 2) if long else 0, -quotas.rank(quotas.codex(r))) + tuple(w['used_percent'] for w in sorted(r['windows'], key=lambda w: w['window_minutes'])))


def switching_enabled():
    return enabled() and bool(config.get('engines.codex.accounts.switching_enabled', False))


def move_at_quota(session=None, preferred=None):
    """After a verified hard quota failure, move to another login with room.

    The failure itself is the evidence that the owner is exhausted, so its
    possibly lagging reading is not consulted. Returns the new account, or
    None when switching is off or no other login has verified capacity.
    """
    if not switching_enabled():
        return None
    owner = (binding(session) if session else None) or preferred
    profiles = configured()
    if owner is None and profiles:
        owner = identity(profiles[0])
    ready = [r for r in accounts() if identity(r) != owner
             and pressure(r) is not None and pressure(r) < 100]
    if not ready:
        return None
    row = min(ready, key=lambda r: (-quotas.rank(quotas.codex(r)), pressure(r)))
    if session:
        switch(session, binding(session), row)
    return row


def snapshot(session=None, *, cached_only=False):
    if session:
        owner = binding(session)
        profiles = configured()
        expected = owner or (identity(profiles[0]) if profiles else None)
        rows = [sample(r, cached_only=cached_only) for r in profiles if identity(r) == expected]
    else:
        rows = accounts(cached_only=cached_only)
    rows = [r for r in rows if pressure(r) is not None]
    if not rows:
        raise AccountError('No verified Codex account usage available')
    row = min(rows, key=lambda r: pressure(r))
    return {'engine': 'codex', 'sampled_at': row['sampled_at'], 'windows': row['windows'], 'account': identity(row)}


def report(*, cached_only=False):
    from datetime import datetime
    lines, failed = ['Codex accounts'], False
    for row in accounts(cached_only=cached_only):
        lines.append(f"  {row['number']}. {row['name']}: {row.get('email') or 'waiting for sign-in'}")
        if pressure(row) is None:
            lines.append('    Usage unavailable: ' + (row.get('error') or 'saved reading is stale'))
            failed = True
            continue
        for w in row['windows']:
            reset = datetime.fromtimestamp(w['resets_at'], config.tz())
            lines.append(f"    {w['label']}: {w['used_percent']:g}% used; resets {reset.strftime('%a %-d %b')} {config.clock(reset)}")
    return '\n'.join(lines), failed


def prepare(name):
    """Add an isolated native CLI home without touching the current login."""
    from . import think
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,40}', name) or name.lower() == 'primary':
        raise AccountError('Choose an account name using letters, numbers, underscores or hyphens, other than primary')
    rows = configured()
    if any(r['name'].lower() == name.lower() for r in rows):
        raise AccountError('That Codex profile already exists; use login to finish signing in')
    if not rows:
        home = str(Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))).resolve())
        public = think.codex_account_metadata(home)['account']
        if public.get('type') != 'chatgpt' or not public.get('email'):
            raise AccountError('Sign in to the primary ChatGPT subscription first')
        rows = [{'name': 'primary', 'home': home, 'email': public['email'].lower()}]
    home = config.HOME / 'codex-accounts' / name
    if home.exists():
        raise AccountError('The account directory already exists; refusing to reuse its login')
    home.mkdir(parents=True, mode=0o700)
    # Native credentials must stay ignored even in older ledger checkouts.
    (home.parent / '.gitignore').write_text('*\n')
    # Transcripts and native thread locks are shared so the same thread can
    # resume under either login. Credentials always remain separate.
    primary = Path(rows[0]['home'])
    for item in ('sessions', 'archived_sessions', 'thread-writer-locks'):
        (primary / item).mkdir(exist_ok=True)
    for item in ('config.toml', 'hooks.json', 'skills', 'plugins', 'sessions',
                 'archived_sessions', 'thread-writer-locks'):
        source = primary / item
        if source.exists():
            (home / item).symlink_to(source, target_is_directory=source.is_dir())
    rows = [{k: r[k] for k in ('name', 'home', 'email')} for r in rows]
    rows.append({'name': name, 'home': str(home), 'email': None})
    config.set_users({'engines.codex.accounts.enabled': True, 'engines.codex.accounts.profiles': rows})
    return rows[-1]


def finish_login(name):
    """Enroll public identity only after the native subscription login succeeds."""
    from . import think
    rows = configured()
    matches = [r for r in rows if r['name'] == name]
    if len(matches) != 1:
        raise AccountError('Unknown Codex profile')
    row = matches[0]
    account = think.codex_account_metadata(row['home'])['account']
    if account.get('type') != 'chatgpt' or not account.get('email'):
        raise AccountError('The native CLI did not sign in to a ChatGPT subscription')
    email = account['email'].lower()
    if row.get('email') and row['email'].lower() != email:
        raise AccountError('This profile belongs to another account; do not replace its login')
    if any(r['name'] != name and str(r.get('email', '')).lower() == email for r in rows):
        raise AccountError('That subscription is already connected; sign in with your other account')
    row['email'] = email
    config.set_user('engines.codex.accounts.profiles', [{k: r[k] for k in ('name', 'home', 'email')} for r in rows])
    return row
