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


def left(row, who=None):
    """Units the short window still holds for one more worker, without what is
    reserved for others and what running workers are expected to take."""
    from . import claude_accounts as ca, pace
    login = pace.of(row)
    if login is None:
        return 0
    percent = 100 - login.used - pace.held(login, who)[0] - (ca.reserved(row) if login.engine == "claude" else 0)
    now, until = time.time(), _minutes(login)
    with lock:
        running = list(_taken.get(key_for(row), {}).values())
    # What a running worker has used shows in the reading as it goes. One that
    # has used all that was expected is not over yet.
    ahead = sum(min(max(d.units / 4, d.units - d.rate * (now - at) / 60), d.rate * until) for at, d in running if d)
    return percent * pace.per_percent(login.engine, login.name, login.size) - ahead


def _minutes(login):
    return max(0, (login.resets_at - time.time()) / 60) if login.resets_at else 300


def wanted(row, who):
    """Units it will take from this window: all it needs, or as much as it can
    use before the window starts over."""
    from . import pace
    login = pace.of(row)
    return min(who.units, who.rate * _minutes(login)) if login else who.units


def fits(row, who):
    """Sort key: every login with room for the work is equal here, whatever its
    percentage says, and one without comes after them, the fullest last. On 26
    December 2026 two builders went to a small plan that was nearly used up,
    and both stopped in the middle at its limit."""
    return -min(1, round(left(row, who) / max(1, wanted(row, who)), 2)) if who else 0


def closed(row, who):
    """When a login opens again for this worker, if the rest of it is reserved
    for others; else None. A reserve is kept, not weighed."""
    from . import pace
    login = pace.of(row) if who else None
    if login is None:
        return None
    percent, until = pace.held(login, who)
    if not percent or login.used < 100 - percent:
        return None
    return min(until, login.resets_at or until)


def open_to(rows, who):
    """The logins whose reserves leave something for this worker."""
    ends = [closed(r, who) for r in rows]
    found = [r for r, end in zip(rows, ends) if end is None]
    if rows and not found:
        raise Reserved(min(ends))
    return found


def rank(score):
    # Outside an actual reset horizon keep the established plan / room rules.
    return round(score, 2) if config.get('engines.optimize_resets', True) else 0


# The surfaces daemon is the single owner of managed workers. Divide
# projected consumption between concurrent workers until new samples arrive.

lock = threading.RLock()
_busy = {}
_taken = {}  # login -> {token: (start, pace.Demand)} of its running workers


def key_for(row):
    return ("claude" if "organizationUuid" in row else "codex", row.get("email"))


def share(row):
    with lock:
        return 1 + _busy.get(key_for(row), 0)


class Exhausted(RuntimeError):
    """A verified window is full before a saved worker resumes."""


class Reserved(Exhausted):
    """What is left of the login is kept for other workers until `until`."""

    def __init__(self, until):
        from . import pace
        super().__init__(f"What is left is reserved for other workers until {pace.clock(until)}.")
        self.until = until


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
def allocate(engine, model, session=None, *, login=None, long=False, need=None):
    """Pick and count the login of a worker. A saved session keeps its own; a
    fresh one takes the named login, or one with room for what it `need`s,
    and of those the one with most room if it is long."""
    from . import claude_accounts, codex_accounts
    with lock:
        row = None
        options = {}
        if engine == "claude" and claude_accounts.enabled():
            row = (claude_accounts.manual_target(claude_accounts.accounts(), login, model) if login and not session
                   else claude_accounts.select(session, model, long=long, need=need))
            options["claude_account_preference"] = claude_accounts.identity(row)
        if engine == "codex" and codex_accounts.enabled():
            row = (codex_accounts.target(codex_accounts.accounts(), login) if login and not session
                   else codex_accounts.select(session, long=long, need=need))
            options["codex_account_preference"] = codex_accounts.identity(row)
        if row and need:
            open_to([row], need)
        if row and session:
            used = claude_accounts.pressure(row, model) if engine == "claude" else codex_accounts.pressure(row)
            if used == 100:
                raise Exhausted(f"{engine} login is at its usage limit. Wait for reset or move the assignment.")
        if row:
            key, token = key_for(row), object()
            _busy[key] = _busy.get(key, 0) + 1
            _taken.setdefault(key, {})[token] = (time.time(), need)
    try:
        yield options
    finally:
        if row:
            with lock:
                _busy[key] -= 1
                _taken[key].pop(token, None)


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
