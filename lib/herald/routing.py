"""Auto: which provider a Telegram topic continues on when its own is at a limit.

The default rule is that a failure stays a failure. Auto is the exception an
install opts into at setup: a topic keeps its provider while that works, and
moves only at a turn boundary, for a verified quota limit, to another provider
the install enabled. It reads cached quota and never makes a model call to
decide. It buys nothing: a provider at its limit is left, not topped up. Native
sessions do not cross providers, so a move always starts a new session from the
topic's saved work. Engines still start only from `think.py`.
"""
from __future__ import annotations

import datetime as dt
import json

from . import config, db, usage


def enabled(ts: dict) -> bool:
    return (bool(config.get("engines.auto.enabled", False)) and not ts.get("pinned")
            and len(config.enabled_engines()) > 1)


def _limit_until(con, engine: str, now: float) -> float | None:
    """When a saved reading says this provider's limit lifts, if it is at one."""
    from . import claude_accounts
    if engine == "claude" and claude_accounts.enabled():
        return None  # The provider snapshot measures only the default login.
    row = con.execute("SELECT data FROM facts WHERE source=? AND kind='snapshot' AND external_id=?",
                      (usage.SOURCE, engine)).fetchone()
    if not row:
        return None
    snapshot = json.loads(row[0])
    if now - snapshot["sampled_at"] > float(config.get("usage.max_age_minutes", 45)) * 60:
        return None
    limit = float(config.get("engines.auto.limit_percent", 99))
    resets = [w["resets_at"] for w in snapshot["windows"]
              if w["resets_at"] and w["resets_at"] > now and w["used_percent"] >= limit]
    return max(resets) if resets else None


def alternative(con, engine: str) -> str | None:
    now = dt.datetime.now(config.tz()).timestamp()
    return next((e for e in config.enabled_engines()
                 if e != engine and _eligible(con, e, now) and _limit_until(con, e, now) is None), None)


def _eligible(con, engine, now):
    from . import claude_accounts
    if engine == "claude" and claude_accounts.enabled():
        try:
            claude_accounts.select(None, config.get("engines.claude.model"))
            return True
        except (claude_accounts.AccountError, OSError, ValueError):
            return False
    if engine != "kiro":
        return True
    # A newly enabled credit plan must be sampled before Auto can use it.
    row = con.execute("SELECT data FROM facts WHERE source=? AND kind='snapshot' AND external_id=?",
                      (usage.SOURCE, engine)).fetchone()
    if not row:
        return False
    snapshot = json.loads(row[0])
    return (now - snapshot["sampled_at"] <= float(config.get("usage.max_age_minutes", 45)) * 60
            and any(w.get("credits_total", 0) > w.get("credits_used", 0)
                    and (w.get("resets_at") or 0) > now for w in snapshot["windows"]))


def before_turn(con, engine: str) -> tuple[str, float] | None:
    """(Provider to move to, when the limit lifts), or None to stay."""
    from . import claude_accounts
    from . import codex_accounts
    if engine == 'codex' and codex_accounts.enabled():
        # A provider aggregate may refer to another conversation's login.
        return None
    if engine == "claude" and claude_accounts.enabled():
        # The old snapshot measures the default login, which may not own this
        # conversation. Let the selected account run; a real quota failure
        # still offers the normal switch/wait/stop choice.
        return None
    until = _limit_until(con, engine, dt.datetime.now(config.tz()).timestamp())
    other = alternative(con, engine) if until else None
    return (other, until) if other else None


def record(con, key: str, source: str, target: str, why: str) -> None:
    db.put_fact(con, usage.SOURCE, "route", external_id=f"{key}:{db.now()}", ts=db.now(),
                data={"topic": key, "from": source, "to": target, "why": why})
    con.commit()
