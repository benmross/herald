"""A conversation's session, as data, and changes to it without chat messages.

The app's context panel shows what a conversation runs on and lets the person
change it in place of typing /models, /effort, /account, /claude, /codex,
/new and /resume. Those changes go through exactly the code the typed
commands run (`core.handle`, `pickers._choose_model`), on the calling thread
under the topic's lock; while they run, what the commands would have said in
the conversation is recorded as a `notice` turn event instead
(`core._controlled`). Telegram never calls this module, so typed commands
there behave as they always have.

`usage()` is /usage as data: every enabled engine's subscription windows from
the same readings `usage.report` prints.
"""
from __future__ import annotations

import datetime as dt
import re
import socket
import subprocess
import threading
import time

from .. import config, db, think, topicstatus
from ..surfaces import Address, Inbound, MessageRef

CATALOG_SECONDS = 300
_catalog: dict = {"at": 0.0, "rows": None, "errors": []}
_catalog_lock = threading.Lock()
_branch: dict = {"at": 0.0, "value": None}


def _core():
    from . import core
    return core


def _git_branch() -> str | None:
    """The branch of the directory turns run in, cached for a minute."""
    if time.monotonic() - _branch["at"] < 60:
        return _branch["value"]
    try:
        out = subprocess.run(["git", "-C", str(config.ROOT), "rev-parse", "--abbrev-ref", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        value = out.stdout.strip() if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        value = None
    _branch.update(at=time.monotonic(), value=value or None)
    return _branch["value"]


def _topic(key: str) -> tuple[dict, bool]:
    c = _core()
    pv = c._private.get(key)
    if pv is not None:
        return pv, True
    return ((c.state or {}).get("threads") or {}).get(key) or {}, key in c._ingress_private


def _session(ts: dict, private: bool) -> dict:
    session_id = ts.get("session_id")
    started, turns = ts.get("session_started"), ts.get("turns", 0) or 0
    if session_id and not private:
        try:
            with db.session() as con:
                row = con.execute("SELECT min(ts), count(*) FROM runs WHERE session_id=?",
                                  (session_id,)).fetchone()
            if row and row[1]:
                turns = max(turns, row[1])
                if started is None and row[0]:
                    started = dt.datetime.fromisoformat(row[0]).timestamp()
        except Exception:  # noqa: BLE001 -- the panel shows what it can
            pass
    return {"id": session_id, "started": started, "turns": turns}


def session_info(address: Address) -> dict:
    """What a conversation runs on now: engine, model, thinking level,
    account, session, context, where its turns run, and the turn running."""
    c = _core()
    key = address.key
    ts, private = _topic(key)
    engine, model, effort = topicstatus.resolved(ts)
    tokens = ts.get("context_tokens")
    if not tokens and engine == "claude" and not private and ts.get("context_window"):
        from .. import limitchoice
        with db.session() as con:
            tokens = limitchoice.last_context(con, ts)
    live = c._live_turns.get(key)
    window = ts.get("context_window")
    now = getattr(live, "context", None)
    if now:
        tokens, window = now["tokens"], now["window"] or window
    running = None
    if live is not None:
        running = {"turn": live.turn, "started": time.time() - live.elapsed, "step": live._steps}
    return {"engine": engine, "model": model, "effort": effort,
            "effort_label": topicstatus.thinking(ts),
            "account": None if private else c._account_label(ts, engine),
            "session": _session(ts, private),
            "context": {"tokens": tokens, "window": window},
            "cwd": str(config.ROOT), "machine": socket.gethostname(), "branch": _git_branch(),
            "running": running, "private": bool(private),
            "todos": list(getattr(live, "todos", None) or []) if live is not None else None}


def _account_count(engine: str) -> int:
    try:
        if engine == "codex":
            from .. import codex_accounts
            return len(codex_accounts.configured()) if codex_accounts.enabled() else 0
        if engine == "claude":
            from .. import claude_accounts
            return len(claude_accounts.accounts(cached_only=True)) if claude_accounts.enabled() else 0
    except Exception:  # noqa: BLE001 -- a sidebar label never fails a request
        return 0
    return 0


def topic_runtimes(addresses: list) -> dict:
    """Engine and, where the engine has several logins, the account each
    conversation draws on, for the app's sidebar. Cheap: saved bindings and
    cached readings only."""
    c = _core()
    counts: dict = {}
    out = {}
    for address in addresses:
        ts, private = _topic(address.key)
        engine = topicstatus.resolved(ts)[0]
        item = {"engine": engine}
        if not private:
            if engine not in counts:
                counts[engine] = _account_count(engine)
            if counts[engine] > 1:
                item["account"] = c._account_label(ts, engine)
        out[address.key] = item
    return out


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

def catalog(refresh: bool = False) -> tuple[list[dict], list[str]]:
    """The enabled engines' model lists (no inference), cached for five minutes."""
    from . import pickers
    with _catalog_lock:
        if refresh or _catalog["rows"] is None or time.monotonic() - _catalog["at"] > CATALOG_SECONDS:
            rows, errors = pickers._model_catalog()
            _catalog.update(at=time.monotonic(), rows=rows, errors=errors)
        return list(_catalog["rows"]), list(_catalog["errors"])


def models() -> dict:
    rows, errors = catalog()
    engines = []
    for engine in config.enabled_engines():
        listed = [{"id": r["model"], "label": r.get("name") or r["model"],
                   "efforts": list(r.get("efforts") or []), "default_effort": r.get("default_effort")}
                  for r in rows if r["engine"] == engine]
        engines.append({"engine": engine, "models": listed,
                        "default": config.get(f"engines.{engine}.model")})
    return {"engines": engines, "efforts": list(think.EFFORTS), "errors": errors}


# ---------------------------------------------------------------------------
# Changes
# ---------------------------------------------------------------------------

_WORD = re.compile(r"[A-Za-z0-9@._+:/-]{1,200}")
FIELDS = ("engine", "model", "effort", "account", "new", "resume")


def _validate(changes: dict) -> dict:
    out = {}
    for name in ("engine", "model", "effort", "account", "resume"):
        value = changes.get(name)
        if value in (None, ""):
            continue
        if not isinstance(value, str) or not _WORD.fullmatch(value):
            raise ValueError(name)
        out[name] = value
    if changes.get("new"):
        out["new"] = True
    if "engine" in out and out["engine"] not in config.ENGINE_NAMES:
        raise ValueError("engine")
    if out.get("new") and out.get("resume"):
        raise ValueError("new and resume are exclusive")
    if not out:
        raise ValueError("nothing to change")
    return out


def _message(address: Address, text: str) -> Inbound:
    return Inbound(kind="message", address=address, owner=True, text=text,
                   general=address.thread is None, meta={"control": True})


def _run(address: Address, changes: dict) -> None:
    """Carry out the changes, in the order a person would type them. Caller
    holds the topic lock; notices replace the commands' messages."""
    c = _core()
    from . import pickers
    state = c.state
    key = address.key
    keys = getattr(c._controls, "keys", None)
    c._controls.keys = {**(keys or {}), key: "session"}
    try:
        if changes.get("new"):
            c.handle(_message(address, "/new"), state)
        if changes.get("resume"):
            c._controls.keys[key] = "resume"
            c.handle(_message(address, f"/resume {changes['resume']}"), state)
        if changes.get("engine") or changes.get("model"):
            c._controls.keys[key] = "model"
            ts = c.topic_state(state, key)
            engine = changes.get("engine") or topicstatus.resolved(ts)[0]
            model = changes.get("model")
            choice = None
            if model:
                try:
                    rows, _ = catalog()
                    choice = next((r for r in rows if r["engine"] == engine and r["model"] == model), None)
                except Exception:  # noqa: BLE001 -- the typed command path still works
                    choice = None
            if choice is not None:
                # /models engine/model: also records the model's thinking levels.
                pickers._choose_model(state, key, MessageRef(address, None), choice)
            else:
                # /claude, /codex or /kiro, with the model when one was named.
                c.handle(_message(address, f"/{engine} {model}".strip() if model else f"/{engine}"), state)
        if changes.get("effort"):
            c._controls.keys[key] = "model"
            c.handle(_message(address, f"/effort {changes['effort']}"), state)
        if changes.get("account"):
            c._controls.keys[key] = "account"
            c.handle(_message(address, f"/account {changes['account']}"), state)
    finally:
        if keys:
            c._controls.keys = keys
        else:
            c._controls.keys = {}
        c._checkpoint(state)


def apply(address: Address, changes: dict) -> dict:
    """Apply session changes to a conversation. While a turn runs in it, they
    apply when it ends, as typed commands would (`pending` True; the notices
    arrive then)."""
    c = _core()
    if c.state is None:
        raise RuntimeError("the conversation core is not running")
    changes = _validate(changes)
    key = address.key
    if changes.get("resume") and key not in c._private:
        with db.session() as con:
            found = con.execute("SELECT 1 FROM telegram_sessions WHERE session_id=? AND topic=?",
                                (changes["resume"], key)).fetchone()
        if not found:
            raise ValueError("resume: not a saved conversation of this topic")
    lock = c._lock_for(key)
    if lock.acquire(blocking=False):
        try:
            _run(address, changes)
        finally:
            lock.release()
        return {"context": session_info(address), "pending": False}

    def later():
        with lock:
            try:
                _run(address, changes)
            except Exception as exc:  # noqa: BLE001 -- reported in the log; the turn is unaffected
                print(f"session change failed ({type(exc).__name__})", flush=True)

    threading.Thread(target=later, name=f"control-{key}", daemon=True).start()
    return {"context": session_info(address), "pending": True}


# ---------------------------------------------------------------------------
# Usage
# ---------------------------------------------------------------------------

def _iso(value) -> float | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def usage(*, cached: bool = False) -> dict:
    """Subscription limits per engine and account, from the readings /usage
    prints. `cached` reads saved readings only; otherwise a stale reading is
    refreshed through the engine's CLI, as /usage does."""
    from .. import claude_accounts, codex_accounts
    from .. import usage as usage_mod
    out = []
    for engine in config.enabled_engines():
        if engine == "claude" and claude_accounts.enabled():
            try:
                for row in claude_accounts.accounts(cached_only=cached):
                    known = claude_accounts.pressure(row) is not None
                    out.append({"engine": engine, "account": row.get("alias") or row.get("email"),
                                "current": bool(row.get("active")),
                                "sampled_at": (time.time() - row["usageAgeSeconds"]
                                               if known and row.get("usageAgeSeconds") is not None else None),
                                "windows": [{"name": {"fiveHour": "5-hour", "sevenDay": "Weekly"}.get(n, n),
                                             "used_pct": float(w["pct"]), "resets_at": _iso(w.get("resetsAt")),
                                             "starts_at": usage_mod.window_start(
                                                 _iso(w.get("resetsAt")), 300 if n == "fiveHour" else 10080)}
                                            for n, w in claude_accounts.windows(row)] if known else [],
                                **({} if known else {"error": "usage unavailable or stale"})})
            except (claude_accounts.AccountError, OSError, ValueError, KeyError) as exc:
                out.append({"engine": engine, "account": None, "windows": [], "error": str(exc)})
            continue
        if engine == "codex" and codex_accounts.enabled():
            try:
                for row in codex_accounts.accounts(cached_only=cached):
                    known = codex_accounts.pressure(row) is not None
                    out.append({"engine": engine, "account": row.get("name"), "current": None,
                                "sampled_at": row.get("sampled_at"),
                                "windows": [{"name": {"codex 5h": "5-hour", "codex 168h": "Weekly"}.get(w["label"], w["label"]),
                                             "used_pct": float(w["used_percent"]), "resets_at": w["resets_at"],
                                             "starts_at": usage_mod.window_start(w["resets_at"], w["window_minutes"])
                                             if w.get("window_minutes") else None} for w in row.get("windows") or []]
                                if known else [],
                                **({} if known else {"error": row.get("error") or "usage unavailable or stale"})})
            except (codex_accounts.AccountError, OSError, ValueError, KeyError) as exc:
                out.append({"engine": engine, "account": None, "windows": [], "error": str(exc)})
            continue
        out.append(usage_mod.reading(engine, cached_only=cached))
    return {"engines": out}
