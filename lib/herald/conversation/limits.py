"""Usage limits inside a conversation: the choice card, and continuing later.

When a turn stops at a provider's usage limit, the topic gets a card: switch
engine, switch Claude account, wait for the reset, or stop. A continuation is
saved in the topic's state, so it survives a restart, and is removed before
its turn starts so it cannot fire twice. See lib/herald/limitchoice.py and
lib/herald/limitresume.py. Everything here runs through the core (`c.`), so
the same card works on every surface.
"""
from __future__ import annotations

import json
import re
import sys
import threading
import time
import uuid

from .. import config, db, limitchoice, limitresume, tgturns
from .. import claude_accounts as accounts_mod
from ..surfaces import Address, Inbound, MessageRef
from . import core as c


def _address(ts_key: str, record: dict) -> Address | None:
    return c.address_for_key(ts_key, record.get("surface"))


def _record_ref(key: str, record: dict) -> MessageRef | None:
    address = _address(key, record)
    if address is None or not record.get("message_id"):
        return None
    return MessageRef(address, record["message_id"])


def _replace(ref: MessageRef | None, text: str) -> None:
    if ref is not None:
        c.replace(ref, text)


def _offer_limit_choice(ts: dict, address: Address, progress: str = "", request: str = "", *,
                        warning=False, hard_limit=False, inspection=None, pending_turn=None) -> list:
    with db.session() as con:
        record, text, keyboard = limitchoice.make(con, ts, progress, request, warning=warning,
                                                hard_limit=hard_limit, inspection=inspection)
    shown = c.send_buttons(address, text, keyboard)
    if shown:
        mid = shown[0]
        if record.get('default_action') == 'account_or_wait':
            record['default_at'] = time.time() + 60
        record.update(message_id=mid, chat_id=address.chat, thread_id=address.thread, text=text,
                      surface=address.surface)
        if pending_turn:
            record['pending_turn'] = pending_turn
        ts[limitchoice.KEY] = record
        return [mid]
    return c.send(address, "The usage limit paused this task, but the choice buttons "
                           "couldn't be sent. Nothing has been scheduled. Send a new "
                           "message to continue.")


def _codex_account_move(ts: dict, address: Address) -> list | None:
    """Continue on another Codex login when the owner hit a hard quota.

    Codex transcripts are shared between logins, so the same conversation
    resumes at once with its model and effort unchanged. Returns the posted
    note's ids, or None to fall back to the choice card.
    """
    from .. import codex_accounts
    if ts.get('engine') != 'codex' or not codex_accounts.switching_enabled():
        return None
    session = ts.get('session_id')
    before = codex_accounts.binding(session) if session else ts.get('codex_account_preference')
    try:
        row = codex_accounts.move_at_quota(session, ts.get('codex_account_preference'))
    except (codex_accounts.AccountError, OSError, ValueError) as exc:
        print(f"codex account move failed: {exc}", file=sys.stderr)
        return None
    if row is None:
        return None
    if not session:
        ts['codex_account_preference'] = codex_accounts.identity(row)
    if not limitresume.schedule(ts, time.time(), 'codex', address.chat, address.thread):
        return None
    ts[limitresume.KEY].update(surface=address.surface, codex_account=row['name'])
    old = (before or {}).get('name') or 'This'
    windows = '; '.join(f"{w['label']}: {100 - w['used_percent']:g}% left" for w in row.get('windows', []))
    return c.send(address, f"The {old} Codex account hit its usage limit, so I'm continuing this "
                           f"conversation on {row['name']} ({windows}). Same model, effort and "
                           "conversation. Send /stop to cancel.")


CODEX_ACCOUNT_CONTINUE = ("[Herald wrote this message, not the user. Your last turn stopped at a "
    "Codex usage limit, and this conversation now continues on another Codex account with the "
    "same model and transcript. Continue the work from where it stopped. First check what is "
    "already done (files, commits, the ledger) so nothing is repeated. Earlier approvals do not "
    "carry over.]")


def _limit_update(address: Address, text: str) -> Inbound:
    return c.local_inbound(address, text, limit_resume=True)


def _choice_update(record, text, key: str | None = None):
    pending = tgturns.get(record['pending_turn']) if record.get('pending_turn') else None
    if pending:
        if pending['status'] == 'done':
            return None
        inbound = c.inbound_from_payload(pending['payload'])
        if inbound is None:
            return None
        inbound.meta.update(turn_ids=list(dict.fromkeys([pending['id'], *inbound.meta.get('turn_ids', [])])),
                            limit_resume=True, account_checked=True)
        return inbound
    key = key or f"{record['chat_id']}:{record.get('thread_id') or 'main'}"
    address = _address(key, record)
    return _limit_update(address, text) if address else None


def _account_limit_choice(state, key, ts, record, action, *, automatic=False):
    """Resolve the account part of the shared limit card under its topic lock."""
    if action == 'keep' and not (automatic or record.get('mode') == 'warning' or record.get('current_ready')):
        return
    if action == 'account' and not automatic and not record.get('account'):
        return
    candidate = None
    ref = _record_ref(key, record)
    if action == 'account':
        frozen = record.get('model_snapshot') or {}
        with db.session() as con:
            inspected = limitchoice.account_plan(con, dict(ts, **frozen), hard=record.get('hard_limit', False))
        if c.is_private(key) or not limitchoice.current(ts, record):
            return
        if automatic and inspected.get('current_ready'):
            _account_limit_choice(state, key, ts, record, 'keep', automatic=True)
            return
        candidate = inspected.get('candidate')
        if candidate and not automatic and candidate['target'] != record['account']['target']:
            candidate = None
        if not candidate:
            if automatic:
                with db.session() as con:
                    at = limitchoice.wait_at(con, dict(ts, **frozen), earliest=True)
                if c.is_private(key) or not limitchoice.current(ts, record):
                    return
                ts.pop(limitchoice.KEY, None)
                queued = limitresume.schedule(ts, at, record['engine'], record['chat_id'], record.get('thread_id'))
                if queued and record.get('pending_turn'):
                    ts[limitresume.KEY]['pending_turn'] = record['pending_turn']
                if queued:
                    ts[limitresume.KEY]['reconsider_accounts'] = True
                    ts[limitresume.KEY]['source_ready_at'] = record['at']
                    if record.get('model_snapshot'):
                        ts[limitresume.KEY]['model_snapshot'] = record['model_snapshot']
                    if record.get('surface'):
                        ts[limitresume.KEY]['surface'] = record['surface']
                note = (f"No safe account switch is available, so I'll wait until {limitchoice.clock(at)}. Send /stop to cancel."
                        if queued else 'The continuation attempt limit was reached. Nothing is scheduled.')
                _replace(ref, record.get('text', '') + '\n\n' + note)
                c._checkpoint(state)
                return
            ts.pop(limitchoice.KEY, None)
            _replace(ref, record.get('text', '') + '\n\nThat account switch no longer passes the resume check.')
            address = _address(key, record)
            if address:
                _offer_limit_choice(ts, address, request=record.get('request', ''),
                                    warning=record.get('mode') == 'warning', hard_limit=record.get('hard_limit', False),
                                    pending_turn=record.get('pending_turn'))
            c._checkpoint(state)
            return
    if c.is_private(key) or not limitchoice.current(ts, record):
        return
    ts.pop(limitchoice.KEY, None)
    queued = limitresume.schedule(ts, time.time(), record['engine'], record['chat_id'], record.get('thread_id'))
    if queued:
        continuation = ts[limitresume.KEY]
        if record.get('pending_turn'):
            continuation['pending_turn'] = record['pending_turn']
        if candidate:
            continuation['account_request'] = {'target': candidate['target'], 'token': record['token'],
                                               'hard': record.get('hard_limit', False)}
        if record.get('model_snapshot'):
            continuation['model_snapshot'] = record['model_snapshot']
        if record.get('surface'):
            continuation['surface'] = record['surface']
        note = (f"{'One minute passed. ' if automatic else ''}Queued continuation on Claude account {candidate['target_label']}; "
                "I'll check capacity again just before starting." if candidate else 'Queued continuation on the current account.')
    else:
        note = 'The continuation attempt limit was reached. Nothing is scheduled.'
    _replace(ref, record.get('text', '') + '\n\n' + note)
    c._checkpoint(state)


def _handle_limit_callback(inbound: Inbound, state: dict) -> None:
    cb = inbound.callback
    if not inbound.owner:
        c.answer(inbound, "Not your Herald.")
        return
    key = inbound.key
    match = re.fullmatch(r"limit:([0-9a-f]{16}):(switch|account|keep|wait|defaultwait|stop)", cb.data or "")
    c.answer(inbound)
    if not match:
        return
    ref = cb.ref
    with c._lock_for(key):
        ts = c.thread_state(state, key)
        record = ts.get(limitchoice.KEY)
        if (key in c._private or not record or record.get("token") != match[1]
                or ref is None or record.get("message_id") != ref.id
                or not limitchoice.current(ts, record)):
            if ref is not None:
                c.replace(ref, (cb.text or "This task was paused.") + "\n\nThis choice is no longer active.")
            return
        address = inbound.address
        action = match[2]
        if action in ('account', 'keep'):
            _account_limit_choice(state, key, ts, record, action)
            return
        if action == "defaultwait" and not record.get("default_target"):
            return
        if action == "switch":
            other = record.get("other")
            with db.session() as con:
                available = limitchoice.capacity(con, other) if other else None
            if not available:
                # Quota can change between displaying a card and tapping it.
                if not limitchoice.current(ts, record):
                    return
                ts.pop(limitchoice.KEY, None)
                c.replace(ref, "The other engine no longer has confirmed capacity. "
                               "This task is still paused.")
                _offer_limit_choice(ts, address, request=record.get("request", ""))
                return
        at = None
        if action in ("wait", "defaultwait"):
            with db.session() as con:
                at = limitchoice.wait_at(con, dict(ts, **(record.get('model_snapshot') or {}),
                                                   _account_warning=record.get('mode') == 'warning'))
        # /stop can cancel without acquiring the lock while a quota read runs.
        if not limitchoice.current(ts, record):
            return
        # Consume before scheduling or starting work. Duplicate and old taps
        # cannot launch another turn, including after a restart.
        limitresume.cancel(ts)
        if action == "stop":
            ts["last_ts"] = time.time()
            c.replace(ref, (cb.text or "") + "\n\nStopped. Nothing is scheduled.")
        elif action in ("wait", "defaultwait"):
            queued = limitresume.schedule(ts, at, record["engine"], address.chat, address.thread)
            target = record.get("default_target") if action == "defaultwait" else None
            if queued and target:
                ts[limitresume.KEY]["target"] = dict(target)
            elif queued and record.get('model_snapshot'):
                ts[limitresume.KEY]['model_snapshot'] = record['model_snapshot']
            if queued and record.get('pending_turn'):
                ts[limitresume.KEY]['pending_turn'] = record['pending_turn']
            if queued:
                ts[limitresume.KEY]['surface'] = address.surface
            shown = f" / {target['model']} in a new session" if target else ""
            note = (f"I'll continue on {record['engine'].capitalize()}{shown} "
                    f"{limitchoice.clock(at)}. Send /stop to cancel." if queued else
                    "This task has stopped at the limit too many times. Nothing is scheduled.")
            c.replace(ref, (cb.text or "") + "\n\n" + note)
        else:
            c._move_to(ts, other, key, "user chose to switch after a usage limit")
            ts["pinned"] = True
            c.replace(ref, (cb.text or "") + f"\n\nContinuing on {other.capitalize()}'s default model.")
        c._checkpoint(state)
        if action == "switch" and ts.get("last_ts") == record["last_ts"]:
            continuation = _choice_update(record, limitchoice.CONTINUE, key)
            if continuation:
                c.handle(continuation, state)


def _resume_after_limits(state: dict) -> None:
    """Give each topic whose limit has reset the message that continues it.
    Runs for the life of the daemon."""
    while True:
        time.sleep(1)
        try:
            if limitresume.import_requests(state.get("threads", {})):
                c._checkpoint(state)
            for key, ts in list(state.get("threads", {}).items()):
                record = ts.get(limitresume.KEY)
                if isinstance(record, dict) and record.get("at", 0) <= time.time():
                    _start_limit_worker(_run_limit_resume, state, key, record)
                choice = ts.get(limitchoice.KEY)
                if (isinstance(choice, dict) and choice.get('message_id') and choice.get('engine') == 'codex'
                        and choice.get('mode') != 'warning'
                        and time.time() - choice.get('codex_checked_at', 0) >= 300):
                    _start_limit_worker(_codex_card_move, state, key, choice)
                if isinstance(choice, dict) and choice.get('message_id'):
                    due = choice.get('default_at', choice.get('at'))
                    if isinstance(due, (int, float)) and due <= time.time():
                        _start_limit_worker(_default_limit_choice, state, key, choice)
        except Exception as e:                                # noqa: BLE001
            print(f"limit continuation loop error: {e}", file=sys.stderr)


_limit_workers = set()
_limit_workers_lock = threading.Lock()


def _start_limit_worker(function, state, key, record):
    marker = function.__name__, key
    with _limit_workers_lock:
        if marker in _limit_workers:
            return
        _limit_workers.add(marker)

    def run():
        try:
            function(state, key, record)
        finally:
            with _limit_workers_lock:
                _limit_workers.discard(marker)
    threading.Thread(target=run, daemon=True).start()


def _codex_card_move(state: dict, key: str, record: dict) -> None:
    """A Codex limit card left waiting (from before automatic moves, or when
    no login had room) moves as soon as another login can take the work."""
    try:
        with c._lock_for(key):
            ts = c.thread_state(state, key)
            if c.is_private(key) or not limitchoice.current(ts, record):
                return
            record['codex_checked_at'] = time.time()
            address = _address(key, record)
            if address is None:
                return
            ts.pop(limitchoice.KEY, None)
            if _codex_account_move(ts, address) is None:
                ts[limitchoice.KEY] = record
                return
            c._checkpoint(state)
        _replace(_record_ref(key, record), (record.get('text') or 'This task was paused.')
                 + '\n\nMoved to another Codex account with usage left.')
    except Exception as e:                                    # noqa: BLE001
        print(f"codex account move error: {e}", file=sys.stderr)


def _default_limit_choice(state: dict, key: str, record: dict) -> None:
    """Honor this card's declared default; old saved cards keep reset/wait."""
    try:
        with c._lock_for(key):
            ts = c.thread_state(state, key)
            if c.is_private(key) or not limitchoice.current(ts, record):
                return
            if record.get('mode') == 'warning':
                return  # Silence is not a near-limit account choice.
            if record.get('default_action') == 'account_or_wait':
                if time.time() < record['default_at']:
                    return
                _account_limit_choice(state, key, ts, record, 'account', automatic=True)
                return
            ts.pop(limitchoice.KEY, None)
            if not limitresume.schedule(ts, time.time(), record["engine"], record["chat_id"], record.get("thread_id")):
                note = "\n\nNo choice was made, and this task has already stopped at the limit too many times in a row. Nothing is scheduled."
            else:
                if record.get('pending_turn'):
                    ts[limitresume.KEY]['pending_turn'] = record['pending_turn']
                if record.get('surface'):
                    ts[limitresume.KEY]['surface'] = record['surface']
                note = (f"\n\nNo choice was made by the reset, so I'm continuing on "
                        f"{record['engine'].capitalize()} in the same session. Send /stop to cancel.")
            c._checkpoint(state)
        try:
            _replace(_record_ref(key, record), (record.get("text") or "This task was paused.") + note)
        except Exception as e:                                # noqa: BLE001
            print(f"limit card update error: {e}", file=sys.stderr)
    except Exception as e:                                    # noqa: BLE001
        print(f"limit default choice error: {e}", file=sys.stderr)


def _run_limit_resume(state: dict, key: str, record: dict) -> None:
    try:
        with c._lock_for(key):
            ts = c.thread_state(state, key)
            # /stop or a new message can win while the worker waits for this
            # lock. Check the live record here, before consuming it.
            if ts.get(limitresume.KEY) is not record or c.is_private(key):
                return
            ts.pop(limitresume.KEY)
            if record.get('reconsider_accounts') and ts.get('engine') == 'claude' and accounts_mod.enabled():
                from .. import claude_accounts
                decision = dict(ts, **(record.get('model_snapshot') or {}))
                try:
                    owner = claude_accounts.select(ts.get('session_id'), decision.get('model') or config.get('engines.claude.model'))
                    pct = claude_accounts.pressure(owner, decision.get('model') or config.get('engines.claude.model'))
                    recovered = pct is not None and pct < 100 and time.time() >= record.get('source_ready_at', float('inf'))
                    current_ready = (pct is not None and (pct < 90 or recovered) and owner.get('usageAgeSeconds', 1e9) <= 300)
                except (claude_accounts.AccountError, OSError, ValueError):
                    current_ready = False
                if not current_ready:
                    with db.session() as con:
                        candidate = limitchoice.account_plan(con, decision, hard=True).get('candidate')
                        retry_at = limitchoice.wait_at(con, decision, earliest=True) if not candidate else None
                    if candidate:
                        record['account_request'] = {'target': candidate['target'], 'token': uuid.uuid4().hex,
                                                     'hard': True}
                    else:
                        ts[limitresume.KEY] = dict(record, at=retry_at)
                        return
            target = record.get("target")
            if target:
                if ts.get("engine") != record["engine"]:
                    return
                if target.get("fresh"):
                    c._hand_off(ts, ts.get("session_id"), "You chose to start fresh after a usage limit.")
                ts.update(model=target["model"], effort=target.get("effort"), pinned=True)
                ts.pop("effort_caps", None)
            last_ts = ts.get("last_ts")
            c._checkpoint(state)
            address = _address(key, record)
            if address is None:
                return
            if not record.get('codex_account'):
                c.send(address, "The scheduled continuation is starting. I'll check where the work stopped.")
            if ts.get("last_ts") == last_ts:
                update = _choice_update(record, CODEX_ACCOUNT_CONTINUE if record.get('codex_account')
                                        else limitchoice.ACCOUNT_CONTINUE if record.get('account_request')
                                        else limitresume.PROMPT, key)
                if update:
                    update.meta['account_checked'] = True
                    if record.get('model_snapshot'):
                        update.meta['model_snapshot'] = record['model_snapshot']
                    if record.get('account_request'):
                        update.meta['account_request'] = record['account_request']
                    c.handle(update, state)
    except Exception as e:                                    # noqa: BLE001
        print(f"limit continuation error: {e}", file=sys.stderr)
    finally:
        c._checkpoint(state)


__all__ = ["_offer_limit_choice", "_codex_account_move", "_handle_limit_callback", "_resume_after_limits",
           "_run_limit_resume", "_default_limit_choice", "_account_limit_choice", "_choice_update",
           "json"]
