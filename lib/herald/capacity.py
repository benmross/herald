"""Rank verified subscription windows for fresh work and eligible switches."""
import contextlib
import datetime as dt
import threading
import time

from . import config


def urgency(windows, *, reserved=0, now=None):
    """Unused percentage points per hour left, including longer limits.

    Cap short horizons at five minutes. A nearly exhausted overlapping
    window can make an apparently large balance unusable.
    """
    now = time.time() if now is None else now
    remaining = min(100 - used - reserved for used, _ in windows)
    if remaining <= 0:
        return -1
    rate = max(((100 - used - reserved) / max((end - now) / 3600, 1/12)
                for used, end in windows if end and end > now), default=0)
    return rate * min(1, remaining / 5)


def claude(row, model, reserved=0):
    from . import claude_accounts as ca
    windows = [(float(w['pct']), dt.datetime.fromisoformat(w['resetsAt'].replace('Z', '+00:00')).timestamp()
                if w.get('resetsAt') else None) for _, w in ca.windows(row, model)]
    return urgency(windows, reserved=reserved) * ca.capacity(row) / share(row)


def room(row, model=None, reserved=0):
    """What a long job needs: the smallest share still free in any window, over
    the plan's size. That it expires soon is no merit here; the job would hit the
    limit and stop. Morning-long work began on a login at 55 % this way on 24
    December 2026, while another had just come back empty."""
    if "organizationUuid" in row:
        from . import claude_accounts as ca
        return min(100 - float(w['pct']) - reserved for _, w in ca.windows(row, model)) * ca.capacity(row) / share(row)
    return min(100 - w['used_percent'] for w in row["windows"]) / share(row)


def codex(row):
    return urgency([(w['used_percent'], w['resets_at']) for w in row["windows"]]) / share(row)


def rank(score):
    # Outside an actual reset horizon keep the established plan / room rules.
    return round(score, 2) if config.get('engines.optimize_resets', True) else 0


# The surfaces daemon is the single owner of managed workers. Divide
# projected consumption between concurrent workers until new samples arrive.

lock = threading.RLock()
_busy = {}


def key_for(row):
    return ("claude" if "organizationUuid" in row else "codex", row.get("email"))


def share(row):
    with lock:
        return 1 + _busy.get(key_for(row), 0)


class Exhausted(RuntimeError):
    """A verified window is full before a saved worker resumes."""


@contextlib.contextmanager
def chat_load(row, scope):
    """Count the selected main login while it runs. allocate already counts workers."""
    if not row or not scope or scope.get("worker"):
        yield
        return
    key = key_for(row)
    with lock:
        _busy[key] = _busy.get(key, 0) + 1
    try:
        yield
    finally:
        with lock:
            _busy[key] -= 1


@contextlib.contextmanager
def allocate(engine, model, session=None, *, login=None, long=False):
    """Pick and count the login of a worker. A saved session keeps its own; a
    fresh one takes the named login, or the one with most room if it is long."""
    from . import claude_accounts, codex_accounts
    with lock:
        row = None
        options = {}
        if engine == "claude" and claude_accounts.enabled():
            row = (claude_accounts.manual_target(claude_accounts.accounts(), login, model) if login and not session
                   else claude_accounts.select(session, model, long=long))
            options["claude_account_preference"] = claude_accounts.identity(row)
        if engine == "codex" and codex_accounts.enabled():
            row = (codex_accounts.target(codex_accounts.accounts(), login) if login and not session
                   else codex_accounts.select(session, long=long))
            options["codex_account_preference"] = codex_accounts.identity(row)
        if row and session:
            used = claude_accounts.pressure(row, model) if engine == "claude" else codex_accounts.pressure(row)
            if used == 100:
                raise Exhausted(f"{engine} login is at its usage limit. Wait for reset or move the assignment.")
        if row:
            key = key_for(row)
            _busy[key] = _busy.get(key, 0) + 1
    try:
        yield options
    finally:
        if row:
            with lock:
                _busy[key] -= 1


def verified_reset(engine, model, session, *, fresh=False):
    """Wait for the owner, or the earliest usable login for unassigned work."""
    from . import claude_accounts, codex_accounts, limitresume
    import subprocess
    module = {"claude": claude_accounts, "codex": codex_accounts}.get(engine)
    if not module or not module.enabled() or not (session or fresh):
        return None
    try:
        owner = module.binding(session) if session else None
        if session and not owner:
            return None
        rows = [r for r in module.accounts() if not owner or module.identity(r) == owner]
        ready = []
        for row in rows:
            if engine == "claude":
                if module.pressure(row, model) != 100:
                    return None
                ends = [dt.datetime.fromisoformat(w["resetsAt"].replace("Z", "+00:00")).timestamp()
                        for _, w in module.windows(row, model) if float(w["pct"]) == 100]
            else:
                if module.pressure(row) != 100:
                    return None
                ends = [w["resets_at"] for w in row["windows"] if w["used_percent"] == 100]
            if not ends or min(ends) <= time.time():
                return None
            ready.append(max(ends))
        if ready:
            return min(ready) + limitresume.GRACE_SECONDS
    except (ValueError, TypeError, KeyError, RuntimeError, OSError, subprocess.SubprocessError):
        return None
    return None
