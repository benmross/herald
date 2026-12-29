"""Subscription quotas, sampled without a model call.

CLI transports live in think.py. This module strictly interprets their data,
keeps the last successful reading separate from errors, and sends deterministic
reminders. A deadline is evidence of a date, not proof work is unfinished: only
open obligations are described as unfinished. Upcoming deadlines are worded as
dates on the calendar. No tokens-to-quota or dollars-to-quota conversion exists.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import math
import re
import time
from zoneinfo import ZoneInfo

from . import anchors, config, db, notify, think

SOURCE = "subscription_usage"


class UsageError(RuntimeError):
    pass


class UsageParseError(UsageError):
    pass


class UsageLoggedOut(UsageError):
    pass


class UsageBusy(UsageError):
    """Another process is reading this engine's usage right now."""


def _error(detail: str) -> UsageParseError:
    return UsageParseError("Cannot parse Claude /usage pane: " + detail +
                           ". The CLI layout may have changed; update the parser. "
                           "No fresh usage reading was saved.")


def _excerpt(block: str) -> str:
    """The quota lines of one section, for an error message. Only text from
    inside a quota section reaches here, never the pane's startup output."""
    text = " / ".join(line.strip(" █▌▏▎▍▋▊▉░▒▓") for line in block.splitlines() if line.strip(" █▌▏▎▍▋▊▉░▒▓"))
    return text[:160] or "nothing"


def _reset(text: str, now: dt.datetime) -> int:
    """Known CLI reset formats only. Refuse ambiguous or changed formats."""
    # Claude may append elapsed window progress after the reset timezone.
    text = re.sub(r"\s+·\s+(?:(?:\d+h(?: \d+m)?|\d+m) of 5h|day [1-7] of 7)$",
                  "", text.strip())
    zone = re.search(r"\s*\(([^)]+)\)$", text)
    if zone:
        try:
            now = now.astimezone(ZoneInfo(zone[1]))
        except (KeyError, ValueError):
            raise _error("unrecognised reset timezone") from None
        text = text[:zone.start()].strip()
    if text.startswith("in "):
        parts = re.findall(r"(\d+)\s*(h(?:ours?)?|m(?:in(?:utes?)?)?|s(?:ec(?:onds?)?)?)", text[3:])
        remainder = re.sub(r"\d+\s*(?:hours?|h|minutes?|mins?|m|seconds?|secs?|s)", "", text[3:]).strip()
        if parts and not remainder:
            seconds = sum(int(n) * {"h": 3600, "m": 60, "s": 1}[unit[0]] for n, unit in parts)
            return int(now.timestamp() + seconds)
    text = re.sub(r"\bat\s+", "", text, flags=re.I)
    text = re.sub(r"\s+(am|pm)\b", r"\1", text, flags=re.I)
    for fmt in ("%I:%M%p", "%I%p", "%H:%M"):
        try:
            clock = dt.datetime.strptime(text, fmt).time()
        except ValueError:
            continue
        result = dt.datetime.combine(now.date(), clock, now.tzinfo)
        if result <= now:
            result += dt.timedelta(days=1)
        return int(result.timestamp())
    for fmt in ("%b %d, %I:%M%p", "%b %d, %I%p", "%b %d %I:%M%p", "%b %d %I%p"):
        try:
            result = dt.datetime.strptime(f"{now.year} {text}", "%Y " + fmt).replace(tzinfo=now.tzinfo)
        except ValueError:
            continue
        if result < now - dt.timedelta(minutes=2):
            if now.month == 12 and result.month == 1:
                result = result.replace(year=result.year + 1)
            else:
                raise _error("reset date is in the past")
        return int(result.timestamp())
    for fmt in ("%a %I:%M%p", "%a %I%p"):
        try:
            parsed = dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
        result = dt.datetime.combine(now.date(), parsed.time(), now.tzinfo)
        weekday = time.strptime(text, fmt).tm_wday
        result += dt.timedelta(days=(weekday - now.weekday()) % 7)
        if result <= now:
            result += dt.timedelta(days=7)
        return int(result.timestamp())
    raise _error("unrecognised reset time")


def parse_claude(screen: str, now: dt.datetime | None = None) -> list[dict]:
    now = now or dt.datetime.now(config.tz())
    if re.search(r"API\s+usage\s+billing", screen, re.I):
        raise UsageLoggedOut("Claude was logged out of your subscription. "
                             "The header shows API usage billing. Sign in to Claude again.")
    if "showing last-known usage" in screen.lower():
        raise UsageError("Claude /usage is showing last-known usage, not a fresh reading. Retry later.")
    if re.search(r"(?:usage endpoint|usage request).*rate limited|failed to (?:load|fetch).*usage",
                 screen, re.I):
        raise UsageError("Claude /usage could not fetch fresh limits. Retry later.")
    # Match sections, never the unrelated percentages in activity breakdowns.
    headings = list(re.finditer(r"^\s*(Current [^\n]+)\s*$", screen, re.M))
    windows = []
    for i, heading in enumerate(headings):
        # A promotion may be noted after the name ("Current session · Up to 2x").
        label = re.sub(r"\s+·\s.*$", "", heading[1].strip())
        if label == "Current session":
            key, minutes = "session", 300
        elif label in ("Current week", "Current week (all models)"):
            key, minutes = "week", 10080
        elif re.fullmatch(r"Current week \([A-Za-z0-9][A-Za-z0-9 .-]*\)", label):
            # Model-specific buckets may omit the older "only" suffix.
            key, minutes = re.sub(r"\W+", "_", label.lower()).strip("_"), 10080
        else:
            raise _error("unrecognised quota heading")
        block = screen[heading.end():headings[i + 1].start() if i + 1 < len(headings) else len(screen)]
        # The final section is followed by unrelated usage percentages.
        block = re.split(r"\n\s*(?:What's contributing|Usage credits|Extra usage|Esc to cancel)", block)[0]
        values = re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)%\s+(used|remaining)\b", block)
        resets = re.findall(r"^\s*Resets\s+([^\n]+)", block, re.M)
        if (key == "session" and not resets
                and (not values or values == [("0", "used")] or values == [("100", "remaining")])):
            # The five-hour window starts at the first message after the last
            # one lapsed, so in between there is nothing to reset. The check
            # runs every half hour and kept landing in that gap.
            windows.append({"key": key, "label": label, "used_percent": 0.0,
                            "window_minutes": minutes, "resets_at": None})
            continue
        if len(values) != 1 or len(resets) != 1:
            raise _error(f"expected one percentage and reset time for {label} "
                         f"(saw: {_excerpt(block)})")
        percentage = float(values[0][0])
        if not 0 <= percentage <= 100:
            raise _error("percentage outside 0–100")
        if values[0][1] == "remaining":
            percentage = 100 - percentage
        reset = _reset(resets[0], now)
        if not now.timestamp() < reset <= now.timestamp() + (minutes + 2) * 60:
            raise _error("reset time falls outside its quota window")
        windows.append({"key": key, "label": label, "used_percent": percentage,
                        "window_minutes": minutes, "resets_at": reset})
    keys = [w["key"] for w in windows]
    if "session" not in keys or "week" not in keys or len(keys) != len(set(keys)):
        raise _error("expected unique current-session and current-week quotas")
    return windows


def parse_kiro(screen: str) -> list[dict]:
    """Kiro V3's monthly subscription credit pane, strictly parsed."""
    balance = re.search(r"Credits\s*\(([\d,.]+) of ([\d,.]+) covered in plan\)", screen)
    reset = re.search(r"Estimated Usage\s*\|\s*resets on (\d{4}-\d{2}-\d{2})", screen)
    if not balance or not reset:
        raise UsageParseError("Cannot parse Kiro /usage pane; no fresh reading saved")
    used, total = (float(n.replace(",", "")) for n in balance.groups())
    if total <= 0 or used < 0:
        raise UsageParseError("Kiro returned invalid credit values")
    resets = dt.datetime.fromisoformat(reset[1]).replace(tzinfo=config.tz()).timestamp()
    return [{"key": "monthly", "label": "Monthly credits", "used_percent": used / total * 100,
             "resets_at": resets, "window_minutes": None, "credits_used": used,
             "credits_total": total}]


def parse_codex(payload: dict) -> list[dict]:
    buckets = payload.get("rateLimitsByLimitId")
    if buckets is None:
        buckets = {"codex": payload.get("rateLimits")}
    if not isinstance(buckets, dict) or not buckets:
        raise UsageParseError("Codex returned no subscription quota buckets")
    windows = []
    for bucket, data in buckets.items():
        if not isinstance(data, dict):
            raise UsageParseError("Codex returned an invalid subscription quota bucket")
        for name in ("primary", "secondary"):
            value = data.get(name)
            if value is None:
                continue
            try:
                used, minutes, reset = value["usedPercent"], value["windowDurationMins"], value["resetsAt"]
                if (any(isinstance(v, bool) or not isinstance(v, (int, float))
                        or not math.isfinite(v) for v in (used, minutes, reset))
                        or not 0 <= used <= 100 or minutes <= 0 or reset <= 0):
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                raise UsageParseError("Codex returned invalid quota percentage or reset fields") from None
            windows.append({"key": f"{bucket}:{name}", "label": f"{bucket} {minutes / 60:g}h",
                            "used_percent": used, "window_minutes": minutes, "resets_at": int(reset)})
    if not windows:
        raise UsageParseError("Codex returned no subscription quota windows; check its login/plan")
    return windows


def _saved(con, kind: str, key: str) -> dict | None:
    row = con.execute("SELECT data FROM facts WHERE source=? AND kind=? AND external_id=?",
                      (SOURCE, kind, key)).fetchone()
    return json.loads(row[0]) if row else None


def _save(con, kind: str, key: str, value: dict):
    db.put_fact(con, SOURCE, kind, external_id=key, ts=db.now(), data=value)


def refresh(con, engine: str) -> dict:
    if engine not in config.enabled_engines():
        raise UsageError(f"{engine} is not enabled")
    folder = config.HOME / "run"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / f"usage-{engine}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise UsageBusy(f"{engine} usage check is already running; retry shortly") from None
        try:
            from . import codex_accounts
            if engine == 'codex' and codex_accounts.enabled():
                windows = codex_accounts.snapshot()['windows']
            else:
                raw = think.subscription_usage(engine)
                windows = {"claude": parse_claude, "codex": parse_codex, "kiro": parse_kiro}[engine](raw)
            now = dt.datetime.now(config.tz()).timestamp()
            if any(w["resets_at"] is not None and w["resets_at"] <= now for w in windows):
                raise UsageError(f"{engine} returned expired quota windows; no fresh reading saved")
            snapshot = {"engine": engine, "sampled_at": now, "windows": windows}
            if engine == "kiro":
                reconcile_kiro(con, snapshot)
            _save(con, "snapshot", engine, snapshot)
            _save(con, "status", engine, {"ok": True, "checked_at": now})
            if (_saved(con, "alert", f"{engine}:logged_out") or {}).get("active"):
                _save(con, "alert", f"{engine}:logged_out", {"active": False})
            con.commit()
            return snapshot
        except Exception as exc:
            # Never persist raw CLI output or server errors with login data.
            message = str(exc) if isinstance(exc, (UsageError, RuntimeError)) else f"{type(exc).__name__} during usage check"
            _save(con, "status", engine, {"ok": False, "checked_at": dt.datetime.now().timestamp(),
                                          "error": message})
            con.commit()
            if isinstance(exc, UsageLoggedOut):
                raise UsageLoggedOut(message) from None
            raise UsageError(message) from None


def reconcile_kiro(con, snapshot):
    """Account balance covers every charge, including missing/cancelled receipts.

    Do not attribute the remainder to a particular run: this account can also
    be used directly in Kiro, and native balance updates may be delayed.
    """
    window = snapshot["windows"][0]
    reset = dt.datetime.fromtimestamp(window["resets_at"], config.tz())
    start = (reset - dt.timedelta(days=1)).replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
    known = con.execute("SELECT coalesce(sum(json_extract(data,'$.credits')),0) FROM facts "
        "WHERE source=? AND kind='consumption' AND ts>=? AND ts<=? "
        "AND json_extract(data,'$.engine')='kiro'", (SOURCE, start, db.now())).fetchone()[0]
    missing = con.execute("SELECT count(*) FROM facts WHERE source=? AND kind='attempt' AND ts>=? "
        "AND json_extract(data,'$.engine')='kiro' AND json_extract(data,'$.receipt_status')='missing'",
        (SOURCE, start)).fetchone()[0]
    total = window["credits_used"]
    summary = {"engine": "kiro", "sampled_at": snapshot["sampled_at"],
               "account_credits": total, "receipted_credits": known, "missing_receipts": missing,
               "unattributed_credits": max(0, total - known),
               "receipts_ahead_of_balance": max(0, known - total),
               "note": "Remainder may include other Kiro use, earlier runs or delayed billing; not assigned to individual runs."}
    _save(con, "reconciliation", "kiro", summary)


def _due(value: str) -> dt.datetime | None:
    try:
        result = (dt.datetime.combine(dt.date.fromisoformat(value), dt.time.max)
                  if len(value) == 10 else dt.datetime.fromisoformat(value.replace("Z", "+00:00")))
        return result.replace(tzinfo=config.tz()) if result.tzinfo is None else result
    except (ValueError, TypeError):
        return None


def upcoming_work(con, now: dt.datetime) -> list[dict]:
    """Use recorded open loops and dates, without asserting submission state."""
    horizon = now + dt.timedelta(hours=float(config.get("usage.work_horizon_hours", 24)))
    rows = con.execute("SELECT text title, due, 'open obligation' evidence FROM commitments "
                       "WHERE status='open' AND due IS NOT NULL UNION ALL "
                       "SELECT title, due, 'calendar deadline' evidence FROM deadlines "
                       "WHERE status='live' AND kind IN ('due','quiz','test') "
                       "AND substr(due,1,10) >= ?", (now.date().isoformat(),)).fetchall()
    result = []
    for row in rows:
        when = _due(row["due"])
        if when and now <= when <= horizon:
            result.append({"title": row["title"], "due": when, "evidence": row["evidence"],
                           "date_only": len(row["due"]) == 10})
    return sorted(result, key=lambda r: r["due"])


def reminders(con, snapshot: dict) -> int:
    """One alert per threshold and reset window. No inference or task blocking."""
    now = dt.datetime.now(config.tz())
    if now.timestamp() - snapshot["sampled_at"] > float(config.get("usage.max_age_minutes", 45)) * 60:
        return 0
    work = upcoming_work(con, now)
    lead = dt.timedelta(hours=float(config.get("usage.work_lead_hours", 2)))
    regular = config.get("usage.thresholds", [80, 95])
    early = float(config.get("usage.work_threshold", 60))
    sent = 0
    for window in snapshot["windows"]:
        if window["resets_at"] is None:
            continue
        reset = dt.datetime.fromtimestamp(window["resets_at"], config.tz())
        if reset <= now:
            continue
        relevant = [w for w in work if w["due"] - lead <= reset]
        thresholds = [*regular, *([early] if relevant else [])]
        crossed = sorted({float(t) for t in thresholds if window["used_percent"] >= float(t)})
        key = f"{snapshot['engine']}:{window['key']}:{window['resets_at']}"
        prior = _saved(con, "alert", key) or {"threshold": -1}
        if not crossed or crossed[-1] <= prior["threshold"]:
            continue
        body = (f"You have used {window['used_percent']:g}% of your {snapshot['engine'].capitalize()} "
                f"allowance ({window['label']}). It resets {reset.strftime('%a %d %b')} "
                f"at {config.clock(reset)}.")
        if relevant:
            item = relevant[0]
            prefix = "Your calendar shows" if item["evidence"] == "calendar deadline" else "You still have"
            when = item['due'].strftime('%a %d %b')
            if not item['date_only']:
                when += f" at {config.clock(item['due'])}"
            body += f" {prefix} {item['title']} due {when}."
        if notify.tell("Usage reminder", body) != "nowhere":
            _save(con, "alert", key, {"threshold": crossed[-1]})
            con.commit()
            sent += 1
    return sent


def collect(con) -> dict:
    # Reminders are opt-in. Anchoring is on by default, so it reads quota on
    # installs that never asked for reminders, and stays silent when it cannot.
    watching = bool(config.get("usage.enabled", False))
    plan = anchors.current(con) if anchors.enabled() else None
    if not watching and not plan:
        return {}
    counts = {"readings": 0, "reminders": 0}
    errors = []
    snapshots = {}
    logged_out = []
    for engine in config.enabled_engines():
        previous = _saved(con, "status", engine)
        try:
            snapshots[engine] = refresh(con, engine)
            counts["readings"] += 1
            if watching:
                counts["reminders"] += reminders(con, snapshots[engine])
        except UsageLoggedOut as exc:
            logged_out.append(f"{engine}: {exc}")
            key = f"{engine}:logged_out"
            if not (_saved(con, "alert", key) or {}).get("active"):
                if notify.tell(f"{engine.capitalize()} was logged out", str(exc)) != "nowhere":
                    _save(con, "alert", key, {"active": True})
                    con.commit()
        except UsageBusy:
            continue    # the other check saves the reading; nothing failed
        except UsageError as exc:
            if not watching:
                continue
            errors.append(f"{engine}: {exc}")
            # A changed screen is reported on its first failure, then deduped.
            if not previous or previous.get("ok") or previous.get("error") != str(exc):
                notify.tell(f"{engine.capitalize()} usage check failed", str(exc))
    if "claude" in config.enabled_engines():
        logged_out += _claude_account_logins(con)
    counts["windows_opened"] = anchors.maintain(con, snapshots, plan)
    if errors:
        raise UsageError("; ".join(errors))
    if logged_out:
        # Known missing authentication is partial coverage, not a collector
        # crash. Keep probing so signing back in recovers automatically.
        counts["_sync"] = {"complete": False, "pending": len(logged_out),
                           "reason": "; ".join(logged_out)}
    return counts


def _claude_account_logins(con) -> list[str]:
    """Alert once per stored Claude account whose login died.

    The /usage probe only sees the default login. A second account in cswap
    whose refresh token was revoked showed as "usage unavailable" for days
    with no message (18-20 Dec 2026), so it could neither be routed to nor
    repaired. Signing in again clears the alert."""
    from . import claude_accounts
    if not claude_accounts.enabled():
        return []
    try:
        rows = claude_accounts.accounts()
    except claude_accounts.AccountError:
        return []
    missing = []
    for row in rows:
        key = f"claude-account:{row.get('organizationUuid')}:logged_out"
        alerted = (_saved(con, "alert", key) or {}).get("active")
        if row.get("usageStatus") != "relogin_required" or row.get("disabled"):
            if alerted:
                _save(con, "alert", key, {"active": False})
                con.commit()
            continue
        label = row.get("alias") or row.get("email") or f"account {row.get('number')}"
        missing.append(f"claude account {label}: signed out")
        if not alerted and notify.tell(
                f"Claude account {label} was logged out",
                f"Its saved login expired and cannot renew, so Herald cannot read its usage "
                f"or run on it. Sign in again with: cswap login {row.get('number')}") != "nowhere":
            _save(con, "alert", key, {"active": True})
            con.commit()
    return missing


def window_start(resets_at, minutes=None) -> float | None:
    """When a window began. Without a length it is a calendar month (Kiro)."""
    if not resets_at:
        return None
    if minutes:
        return resets_at - minutes * 60
    ends = dt.datetime.fromtimestamp(resets_at, config.tz())
    last_month = ends.replace(day=1) - dt.timedelta(days=1)
    return last_month.replace(day=min(ends.day, last_month.day)).timestamp()


def reading(engine: str, *, cached_only: bool = False) -> dict:
    """One engine's subscription windows as data, from the reading `report`
    prints: refreshed through the CLI when stale (unless `cached_only`).
    {engine, account, sampled_at, stale, windows: [{name, used_pct, resets_at}], error?}"""
    out = {"engine": engine, "account": None, "sampled_at": None, "stale": False, "windows": []}
    with db.session() as con:
        snapshot = _saved(con, "snapshot", engine)
        status = _saved(con, "status", engine)
        now = dt.datetime.now(config.tz()).timestamp()
        if not cached_only and (not snapshot or not status or not status.get("ok")
                                or now - snapshot["sampled_at"] > 300):
            try:
                snapshot = refresh(con, engine)
            except UsageError as exc:
                out["error"] = str(exc)
            status = _saved(con, "status", engine)
    if status and not status.get("ok"):
        out["error"] = status.get("error") or "usage check failed"
    if not snapshot:
        out.setdefault("error", "no usage reading available")
        return out
    now = dt.datetime.now(config.tz()).timestamp()
    out["sampled_at"] = snapshot["sampled_at"]
    out["account"] = snapshot.get("account")
    out["stale"] = (now - snapshot["sampled_at"] > float(config.get("usage.max_age_minutes", 45)) * 60
                    or any(w["resets_at"] is not None and w["resets_at"] <= now for w in snapshot["windows"]))
    for window in snapshot["windows"]:
        item = {"name": window["label"], "used_pct": window["used_percent"], "resets_at": window["resets_at"]}
        minutes = window.get("window_minutes")
        if minutes or window.get("key") == "monthly":
            item["starts_at"] = window_start(window["resets_at"], minutes)
        if "credits_total" in window:
            item.update(credits_used=window["credits_used"], credits_total=window["credits_total"])
        out["windows"].append(item)
    return out


def report(con, engines=None, *, force: bool = False, cached_only: bool = False) -> tuple[str, bool]:
    lines, failed = [], False
    for engine in engines or config.enabled_engines():
        now = dt.datetime.now(config.tz()).timestamp()
        if engine not in config.enabled_engines():
            lines.append(f"{engine}: ERROR: provider is not enabled")
            failed = True
            continue
        if engine == "claude":
            from . import claude_accounts
            if claude_accounts.enabled():
                try:
                    text, account_failed = claude_accounts.report(cached_only=cached_only)
                    lines.append(text)
                    failed |= account_failed
                except (claude_accounts.AccountError, OSError, ValueError) as exc:
                    lines.append(f"claude: ERROR: {exc}")
                    failed = True
                continue
        if engine == 'codex':
            from . import codex_accounts
            if codex_accounts.enabled():
                try:
                    text, account_failed = codex_accounts.report(cached_only=cached_only)
                    lines.append(text)
                    failed |= account_failed
                except (codex_accounts.AccountError, OSError, ValueError) as exc:
                    lines.append(f'codex: ERROR: {exc}')
                    failed = True
                continue
        snapshot = _saved(con, "snapshot", engine)
        status = _saved(con, "status", engine)
        if not cached_only and (force or not snapshot or not status or not status.get("ok")
                                or now - snapshot["sampled_at"] > 300):
            try:
                snapshot = refresh(con, engine)
            except UsageError as exc:
                lines.append(f"{engine}: ERROR: {exc}")
                failed = True
            status = _saved(con, "status", engine)
        now = dt.datetime.now(config.tz()).timestamp()
        if status and not status["ok"]:
            message = f"{engine}: ERROR: {status['error']}"
            if message not in lines:
                lines.append(message)
            failed = True
        if not snapshot:
            lines.append(f"{engine}: no usage reading available")
            failed = True
            continue
        age = max(0, int((now - snapshot["sampled_at"]) / 60))
        stale = age > float(config.get("usage.max_age_minutes", 45)) or any(
            w["resets_at"] is not None and w["resets_at"] <= now for w in snapshot["windows"])
        lines.append(f"{engine} ({'STALE, ' if stale or status and not status['ok'] else ''}sampled {age}m ago)")
        for window in snapshot["windows"]:
            if "credits_total" in window:
                reset = dt.datetime.fromtimestamp(window["resets_at"], config.tz())
                lines.append(f"  {window['credits_used']:g} / {window['credits_total']:g} credits used; "
                             f"estimated reset {reset.strftime('%a %d %b')}")
                continue
            if window["resets_at"] is None:
                lines.append(f"  {window['label']}: not started; begins with the next message")
                continue
            reset = dt.datetime.fromtimestamp(window["resets_at"], config.tz())
            lines.append(f"  {window['label']}: {window['used_percent']:g}% used; "
                         f"resets {reset.strftime('%a %d %b')} {config.clock(reset)}")
        failed = failed or stale
        if engine == "kiro":
            accounting = _saved(con, "reconciliation", "kiro")
            if accounting and accounting.get("missing_receipts"):
                lines.append(f"  {accounting['missing_receipts']} run(s) without native credit receipts; "
                             "their spend remains included in the account balance")
    plan = anchors.describe(con)
    return "\n".join([*lines, *([plan] if plan else [])]), failed
