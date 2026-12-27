"""How fast work uses up a subscription login, and when it will run out.

On the night of 27 December 2026 three workers emptied two Codex logins in forty
minutes, and the one that could hear stood still for four hours. Herald had
checked that there was room when they started and never looked again.

- **Pace.** What a worker uses per minute and in all is learnt from earlier runs
  of its engine, model, effort and access, in *units*: tokens weighted by what
  they cost a login (`units`). What one percent of a login holds is learnt from
  its windows. Until there is enough history the measured priors below apply.
- **Forecast.** The readings of a login give its real pace, chats included.
- **Reserves.** A share of a login kept for named workers until a stated time.

Everything is an estimate in the providers' own percentages. It warns, orders
work and asks workers to pause. It never stops anything by force.
"""
from __future__ import annotations

import datetime as dt
import fnmatch
import json
import statistics
import subprocess
import time
import uuid
from dataclasses import dataclass

from . import config, db, transcripts

#: Units that one percent of a 5-hour window holds. Measured 23 to 27 December
#: 2026. Claude's is for the smallest plan and grows with plan size.
PER_PERCENT = {"claude": 140_000, "codex": 45_000}
#: (units per minute, units in all) of a writer and a reader without history.
PRIOR = {"claude": ((130_000, 5_000_000), (90_000, 1_000_000)),
         "codex": ((90_000, 4_000_000), (50_000, 500_000))}
WEEKS = 14 * 86400
SLOPE = 25 * 60          # readings this recent give the present pace
SOON = 45 * 60           # tell the topic when a login runs out within this
TIGHT = 8 * 60           # ask workers to pause when it runs out within this
HARMLESS = 15 * 60       # running out this shortly before the reset is no loss
LEVELS = {"low": -1, "normal": 0, "high": 1}


def level(name: str) -> int:
    if name not in LEVELS:
        raise ValueError("Priority is high, normal or low")
    return LEVELS[name]


@dataclass(frozen=True)
class Demand:
    """What a worker is expected to use, and who it is for the reserves."""
    rate: float          # units per minute
    units: float         # units in all
    name: str = ""
    topic: str = ""


def units(engine: str, row) -> float:
    fresh = row["input_tokens"] or 0
    if engine == "codex":  # reports cached input as part of the input
        fresh = max(0, fresh - (row["cache_read"] or 0))
    return fresh + 2 * (row["cache_write"] or 0) + .1 * (row["cache_read"] or 0) + 5 * (row["output_tokens"] or 0)


# ------------------------------------------------------------ what is learnt

_learnt: dict = {}


def _cached(key, seconds, make):
    found = _learnt.get(key)
    if not found or time.time() - found[0] > seconds:
        found = _learnt[key] = (time.time(), make())
    return found[1]


def _history() -> dict:
    """{(engine, model, effort, writable): (units per minute, units per assignment)}"""
    since = dt.datetime.fromtimestamp(time.time() - WEEKS, dt.timezone.utc).isoformat()
    rates, tasks = {}, {}
    with db.session() as con:
        rows = con.execute("""SELECT r.*,j.effort AS level,j.model AS asked,j.writable,j.task_id,j.id AS job FROM runs r
            JOIN agent_jobs j ON j.id=substr(r.label,7) WHERE r.label LIKE 'agent:%' AND r.ts>=?""", (since,)).fetchall()
    for r in rows:
        kind = (r["engine"], r["asked"], r["level"], bool(r["writable"]))
        used = units(r["engine"], r)
        if (r["duration_ms"] or 0) >= 180_000:
            rates.setdefault(kind, []).append(used / (r["duration_ms"] / 60_000))
        tasks.setdefault(kind, {}).setdefault(r["task_id"] or r["job"], []).append(used)
    out = {}
    for kind, seen in rates.items():
        whole = sorted(sum(t) for t in tasks[kind].values())
        if len(seen) >= 3 and len(whole) >= 3:
            out[kind] = (statistics.median(seen), whole[int(.75 * (len(whole) - 1))])
    return out


def demand(job) -> Demand:
    """`job`: a row of agent_jobs, or the same fields for one about to start."""
    engine, writer = job["engine"], bool(job["writable"] or job.get("long"))
    try:
        known = _cached("history", 1800, _history)
    except Exception as exc:  # noqa: BLE001 -- the priors still hold
        print(f"worker pace not learnt ({type(exc).__name__}: {exc})", flush=True)
        known = {}
    found = known.get((engine, job["model"], job["effort"], bool(job["writable"])))
    if not found:
        alike = [v for k, v in known.items() if k[0] == engine and k[1] == job["model"] and k[3] == bool(job["writable"])]
        found = tuple(map(statistics.median, zip(*alike))) if alike else PRIOR.get(engine, PRIOR["claude"])[0 if writer else 1]
    return Demand(*found, name=job.get("name") or "", topic=job.get("topic") or "")


def _bindings(engine: str):
    from . import claude_accounts, codex_accounts
    return (claude_accounts if engine == "claude" else codex_accounts).binding


def _measured(engine: str, login: str) -> float | None:
    """Units per percent from the windows of the last two weeks."""
    since = time.time() - WEEKS
    with db.session() as con:
        samples = con.execute("SELECT at,used,resets_at FROM login_samples WHERE engine=? AND login=? AND at>=? ORDER BY at",
                              (engine, login, since)).fetchall()
        runs = con.execute("SELECT * FROM runs WHERE engine=? AND ts>=? AND session_id IS NOT NULL",
                           (engine, dt.datetime.fromtimestamp(since, dt.timezone.utc).isoformat())).fetchall()
    windows: dict = {}
    for s in samples:
        windows.setdefault(round(s["resets_at"] / 1800), []).append(s)
    whole = [w for w in windows.values() if w[-1]["used"] - w[0]["used"] >= 20 and w[-1]["resets_at"] < time.time()]
    if len(whole) < 3:
        return None
    owner, mine = {}, []
    for r in runs:
        sid = r["session_id"]
        if sid not in owner:
            owner[sid] = (_bindings(engine)(sid) or {}).get("email" if engine == "claude" else "name")
        if owner[sid] == login:
            end = dt.datetime.fromisoformat(r["ts"]).timestamp()
            mine.append((end - max(1, (r["duration_ms"] or 0) / 1000), end, units(engine, r)))
    found = []
    for w in whole[-8:]:
        a, z = w[0]["at"], w[-1]["at"]
        total = sum(u * max(0, min(e, z) - max(b, a)) / (e - b) for b, e, u in mine)
        found.append(total / (w[-1]["used"] - w[0]["used"]))
    return statistics.median(found)


def per_percent(engine: str, login: str, size: float = 1) -> float:
    prior = PER_PERCENT.get(engine, 140_000) * size
    try:
        found = _cached(("window", engine, login), 6 * 3600, lambda: _measured(engine, login))
    except Exception as exc:  # noqa: BLE001
        print(f"login size not learnt ({type(exc).__name__}: {exc})", flush=True)
        found = None
    # Work outside Herald shares the login, so a far-off figure is not believed.
    return min(max(found, prior / 3), prior * 3) if found else prior


# ------------------------------------------------------------ the logins

@dataclass
class Login:
    engine: str
    name: str            # the email for Claude, the profile's name for Codex
    used: float          # percent of the 5-hour window
    resets_at: float | None
    at: float
    size: float = 1

    @property
    def label(self) -> str:
        return f"{self.engine.capitalize()} login {self.name}"


def of(row) -> Login | None:
    """The short window of a row from claude_accounts or codex_accounts."""
    try:
        if "organizationUuid" in row:
            from . import claude_accounts as ca
            w = row["usage"]["fiveHour"]
            ends = dt.datetime.fromisoformat(w["resetsAt"].replace("Z", "+00:00")).timestamp() if w.get("resetsAt") else None
            return Login("claude", row["email"], float(w["pct"]), ends, time.time() - float(row["usageAgeSeconds"]), ca.capacity(row))
        w = min(row["windows"], key=lambda w: w.get("window_minutes") or 0)
        return Login("codex", row["name"], float(w["used_percent"]), w["resets_at"], row.get("sampled_at") or time.time())
    except (KeyError, TypeError, ValueError):
        return None


def logins(*, cached_only: bool = True) -> list[Login]:
    from . import claude_accounts, codex_accounts
    out = []
    for module in (claude_accounts, codex_accounts):
        try:
            if module.enabled():
                out += [found for row in module.accounts(cached_only=cached_only) if (found := of(row))]
        except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError):
            continue
    return out


def find(name: str) -> list[Login]:
    """"codex", "codex:second", or a login's own name."""
    engine, _, login = name.strip().partition(":")
    rows = logins()
    hits = [r for r in rows if r.engine == engine.casefold() and login.casefold() in ("", r.name.casefold())] or [
        r for r in rows if r.name.casefold() == name.strip().casefold()]
    if not hits:
        raise ValueError(f"No login called {name}. They are: " + ", ".join(f"{r.engine}:{r.name}" for r in rows))
    return hits


def moment(text: str, engine: str | None = None, now: float | None = None) -> float:
    """"45m", "8:30AM", "20:30", an ISO time, "reset" or "reset:codex:second"."""
    from .jobs import duration
    from .limitresume import GRACE_SECONDS
    text, now = text.strip(), now or time.time()
    if text.casefold().startswith("reset"):
        which = text.partition(":")[2] or engine
        if not which:
            raise ValueError("Say whose reset, for example reset:codex or reset:codex:second")
        ends = [r.resets_at for r in find(which) if r.resets_at and r.resets_at > now]
        if not ends:
            raise ValueError(f"No window of {which} is running, so there is no reset to wait for. It can start now.")
        return min(ends) + GRACE_SECONDS
    here = dt.datetime.fromtimestamp(now, config.tz())
    for form in ("%I:%M%p", "%I%p", "%H:%M"):
        try:
            clock = dt.datetime.strptime(text.replace(" ", "").upper(), form)
        except ValueError:
            continue
        at = here.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
        return (at if at > here else at + dt.timedelta(days=1)).timestamp()
    try:
        at = dt.datetime.fromisoformat(text)
        at = (at if at.tzinfo else at.replace(tzinfo=config.tz())).timestamp()
    except ValueError:
        try:
            return now + duration(text)
        except ValueError:
            raise ValueError(f"{text!r} is not a time, such as 45m, 8:30AM, 2026-12-27T08:30 or reset:codex") from None
    if at <= now:
        raise ValueError(f"{text} has passed")
    return at


def clock(at: float) -> str:
    when = dt.datetime.fromtimestamp(at, config.tz())
    today = dt.datetime.now(config.tz()).date()
    return config.clock(when) if when.date() == today else f"{when:%a} {config.clock(when)}"


# ------------------------------------------------------------ reserves

def reserve(con, topic: str, name: str, percent: float, match: str, until: float, note: str = "") -> dict:
    rows = find(name)
    if len(rows) != 1:
        raise ValueError("A reserve is on one login: " + ", ".join(f"{r.engine}:{r.name}" for r in rows))
    if not 0 < percent <= 90:
        raise ValueError("Reserve between 1 and 90 percent of the login's 5-hour window")
    if not match.strip():
        raise ValueError("Say which workers it is for: a worker's name, or a pattern such as sound*")
    if until - time.time() > 24 * 3600:
        raise ValueError("A reserve ends within a day, so that a forgotten one doesn't hold a login")
    taken = sum(r["percent"] for r in reserves(con) if (r["engine"], r["login"]) == (rows[0].engine, rows[0].name))
    if taken + percent > 90:
        raise ValueError(f"{taken:g} percent of that login is reserved already")
    row = dict(id=uuid.uuid4().hex[:6], engine=rows[0].engine, login=rows[0].name, percent=percent, match=match.strip(),
               topic=topic, until=until, note=note, created=time.time())
    con.execute(f"INSERT INTO login_reserves({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
    return row


def reserves(con, now: float | None = None) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM login_reserves WHERE until>? ORDER BY created", (now or time.time(),))]


def kept_from(rows: list[dict], login: Login, who: Demand | None) -> list[dict]:
    """The reserves on a login that are for somebody else."""
    return [r for r in rows if (r["engine"], r["login"]) == (login.engine, login.name)
            and not (who and r["topic"] == who.topic and fnmatch.fnmatchcase(who.name, r["match"]))]


def held(login: Login, who: Demand | None) -> tuple[float, float | None]:
    """(percent kept from this worker, when the first of it ends)."""
    try:
        with db.session() as con:
            rows = kept_from(reserves(con), login, who)
    except Exception as exc:  # noqa: BLE001 -- never a reason not to work
        print(f"login reserves unavailable ({type(exc).__name__}: {exc})", flush=True)
        rows = []
    return sum(r["percent"] for r in rows), min((r["until"] for r in rows), default=None)


# ------------------------------------------------------------ the forecast

_paths: dict = {}


def _codex_live(session: str) -> tuple[float, float, float] | None:
    """(at, used, resets_at) as Codex last told a running session, without asking
    the provider again."""
    path = _paths.get(session) or transcripts.find(session)
    if not path:
        return None
    _paths[session] = path
    with path.open("rb") as f:
        f.seek(max(0, path.stat().st_size - 2_000_000))
        lines = f.read().splitlines()
    for raw in reversed(lines):
        if b'"token_count"' not in raw:
            continue
        try:
            d = json.loads(raw)
            limits = d["payload"]["rate_limits"]
            if limits.get("limit_id") == "codex" and limits.get("primary"):
                return (dt.datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp(),
                        float(limits["primary"]["used_percent"]), float(limits["primary"]["resets_at"]))
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return None


def login_of(job) -> str | None:
    said = json.loads(job["account"] or "{}").get(job["engine"] + "_account_preference") or {}
    return said.get("email" if job["engine"] == "claude" else "name")


def sample(jobs: list[dict]) -> None:
    """Save where each login stands. Readings are refreshed only for a login that
    workers run on, and only when the saved one is old."""
    busy = {(j["engine"], login_of(j)) for j in jobs}
    rows = {(r.engine, r.name): r for r in logins()}
    stale = {e for e, n in busy if e == "claude" and ((e, n) not in rows or time.time() - rows[e, n].at > 240)}
    if stale:
        rows.update({(r.engine, r.name): r for r in logins(cached_only=False) if r.engine in stale})
    for j in jobs:
        key = (j["engine"], login_of(j))
        live = _codex_live(j["session"]) if j["engine"] == "codex" and j["session"] else None
        if live and (key not in rows or live[0] > rows[key].at):
            rows[key] = Login("codex", key[1], live[1], live[2], live[0])
    with db.session() as con:
        for r in rows.values():
            if r.resets_at and r.resets_at > time.time():
                con.execute("INSERT OR IGNORE INTO login_samples(engine,login,at,used,resets_at) VALUES(?,?,?,?,?)",
                            (r.engine, r.name, round(r.at), r.used, r.resets_at))
        con.execute("DELETE FROM login_samples WHERE at<?", (time.time() - 2 * WEEKS,))


@dataclass
class Outlook:
    login: Login
    workers: list
    rate: float                     # percent per minute at present
    empty_at: float | None          # None: not before the window resets
    reserves: list

    def reaches(self, percent: float) -> float | None:
        """When the login has used that much, if it does before its reset."""
        if self.login.used >= percent:
            return time.time()
        if self.rate <= 0:
            return None
        at = self.login.at + (percent - self.login.used) / self.rate * 60
        return max(at, time.time()) if not self.login.resets_at or at < self.login.resets_at else None


def outlook(con, now: float | None = None) -> list[Outlook]:
    now = now or time.time()
    jobs = [dict(r) for r in con.execute("SELECT * FROM agent_jobs WHERE state='running' AND suppressed=0")]
    kept, out = reserves(con, now), []
    names = con.execute("SELECT DISTINCT engine,login FROM login_samples WHERE at>?", (now - 3600,)).fetchall()
    sizes = {(r.engine, r.name): r.size for r in logins()}
    for engine, name in names:
        rows = con.execute("SELECT * FROM login_samples WHERE engine=? AND login=? AND at>? ORDER BY at",
                           (engine, name, now - 3600)).fetchall()
        last = rows[-1]
        if last["resets_at"] <= now:
            continue
        login = Login(engine, name, last["used"], last["resets_at"], last["at"], sizes.get((engine, name), 1))
        mine = [j for j in jobs if (j["engine"], login_of(j)) == (engine, name)]
        window = [r for r in rows if abs(r["resets_at"] - last["resets_at"]) < 900 and r["at"] >= last["at"] - SLOPE]
        length = (last["at"] - window[0]["at"]) / 60
        whole = per_percent(engine, name, login.size)
        # A worker that has just begun does not show in the readings yet.
        fresh = [j for j in mine if length < 6 or now - (j["started"] or now) < 360]
        grown = last["used"] - window[0]["used"]
        rate = grown / length if length >= 6 else 0
        rate += sum(demand(j).rate for j in fresh) / whole
        # Far faster than its kind shows within a minute or two: on 27 December a
        # worker that listened to recordings used 98 percent in six minutes.
        late = [r for r in window if r["at"] >= last["at"] - 360]
        span = (last["at"] - late[0]["at"]) / 60
        if span >= 1 and last["used"] - late[0]["used"] >= 8:
            rate = max(rate, (last["used"] - late[0]["used"]) / span)
        view = Outlook(login, mine, max(0, rate), None, [r for r in kept if (r["engine"], r["login"]) == (engine, name)])
        view.empty_at = view.reaches(100)
        out.append(view)
    return out


def describe(view: Outlook) -> str:
    login = view.login
    text = f"{login.label}: {login.used:.0f}% used"
    if view.rate >= .02:
        text += f", {view.rate * 60:.0f} points an hour"
    text += (", used up" if login.used >= 100 else f", runs out about {clock(view.empty_at)}" if view.empty_at else ", lasts until its reset") + (
        f" (resets {clock(login.resets_at)})" if login.resets_at else "")
    if view.workers:
        text += ". On it: " + ", ".join(w["name"] + {1: " (high)", -1: " (low)"}.get(w["priority"] or 0, "") for w in view.workers)
    for r in view.reserves:
        text += f". {r['percent']:g}% kept for {r['match']} until {clock(r['until'])} [{r['id']}]"
    return text


def to_pause(view: Outlook, asked: set, now: float | None = None) -> tuple[list[dict], float, str]:
    """(workers that should pause now, until when, why). The ones of the lowest
    priority go first, which leaves the rest to the others. When all rank the
    same all are asked: the limit would cut every one of them off mid-step."""
    now = now or time.time()
    login = view.login
    # Only an engine that takes a message during its turn can be asked.
    left = [w for w in view.workers if w["engine"] in ("claude", "codex") and w["session"]]
    for w in left:
        who = Demand(0, 0, w["name"], w["topic"])
        rows = kept_from(view.reserves, login, who)
        if rows:
            share = sum(r["percent"] for r in rows)
            at = view.reaches(100 - share)
            if at and at - now <= TIGHT / 2:
                those = [x for x in left if kept_from(view.reserves, login, Demand(0, 0, x["name"], x["topic"]))
                         and x["id"] not in asked]
                until = min(login.resets_at or 1e12, min(r["until"] for r in rows))
                return those, until, f"the rest of it is kept for {', '.join(sorted({r['match'] for r in rows}))}"
    if (not view.empty_at or view.empty_at - now > TIGHT or not login.resets_at
            or login.resets_at - view.empty_at < HARMLESS / 3):
        return [], 0, ""
    waiting = [w for w in left if w["id"] in asked]
    open_ = [w for w in left if w["id"] not in asked]
    if not open_ or waiting:  # let those that were asked end first
        return [], 0, ""
    lowest = min(w["priority"] or 0 for w in open_)
    return [w for w in open_ if (w["priority"] or 0) == lowest], login.resets_at, "it is nearly used up"
