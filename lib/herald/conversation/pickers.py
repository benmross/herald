"""Choices the person makes with buttons: model, thinking level, account,
which Claude session to restart, and moving a conversation to the Claude app.

Every picker is a message with buttons whose taps come back as callbacks with
a token (`model:<token>:<i>`). Menus are persisted in the core's state, bounded
and expiring, so a tap still works after a restart and a stale tap cannot
select the wrong entry from a newer catalog. Callback data strings are the
same on every surface.
"""
from __future__ import annotations

import re
import secrets
import subprocess
import threading
import time

from .. import activity, config, db, limitresume, think, topicstatus, tgtopics, tgturns
from .. import claude_accounts as accounts_mod
from .. import codex_accounts
from ..surfaces import Address, Inbound, MessageRef
from . import core as c

RC_PICKER_LIMIT = 8


def _handle_codex_account(state, key, ts, address: Address, wanted):
    try:
        rows = codex_accounts.accounts()
        session = ts.get('session_id')
        owner = codex_accounts.binding(session) if session else ts.get('codex_account_preference')
        if not wanted:
            lines = ['Codex accounts for this conversation:']
            for row in rows:
                current = owner == codex_accounts.identity(row)
                pct = codex_accounts.pressure(row)
                quota = f'{pct:g}% used in its fullest window' if pct is not None else row.get('error') or 'usage unavailable'
                lines.append(f"{row['number']}. {row['name']} ({row.get('email') or 'waiting for sign-in'})"
                             f"{' (current)' if current else ''}: {quota}")
            lines.append('Use /account second (or its number or email) to choose. The model, thinking level and conversation stay the same.')
            c.send(address, '\n'.join(lines), markup=False)
            return
        row = codex_accounts.target(rows, wanted)
        changed = owner != codex_accounts.identity(row)
        if session and changed:
            codex_accounts.switch(session, owner, row)
        elif not session:
            ts['codex_account_preference'] = codex_accounts.identity(row)
        limitresume.cancel(ts)
        ts['last_ts'] = time.time()
        c._checkpoint(state)
        c.send(address, ('Selected Codex account ' if changed else 'Already using Codex account ') + row['name']
               + '. Same model and thinking level. '
               + ('The conversation continues on this account.' if session else 'Your next message starts on this account.'),
               markup=False)
    except (codex_accounts.AccountError, OSError, RuntimeError, ValueError) as exc:
        c.send(address, 'Could not choose a Codex account: ' + str(exc), markup=False)


def _handle_account(state, key, ts, address: Address, wanted, *, private=False):
    """Called under the topic lock, between model turns; never starts a model."""
    if private:
        c.send(address, 'Use /private off before choosing an account.')
        return
    if topicstatus.resolved(ts)[0] == 'codex' and codex_accounts.enabled():
        _handle_codex_account(state, key, ts, address, wanted)
        return
    if topicstatus.resolved(ts)[0] != 'claude':
        c.send(address, 'This topic uses another provider. Use /claude first, then /account.')
        return
    if not accounts_mod.enabled():
        c.send(address, 'Claude account routing is not enabled. Enable engines.claude.accounts.enabled after setting up cswap.')
        return
    model = topicstatus.resolved(ts)[1]
    try:
        rows = accounts_mod.accounts()
        session = ts.get('session_id')
        owner = accounts_mod.binding(session) if session else ts.get('claude_account_preference')
        if not wanted:
            lines = ['Claude accounts for this conversation:']
            for row in rows:
                current = owner == accounts_mod.identity(row)
                pct = accounts_mod.pressure(row, model)
                quota = f'{pct:g}% used in its fullest applicable window' if pct is not None else 'usage unavailable'
                lines.append(f"{row['number']}. {row.get('alias') or row['email']}"
                             f"{' (current)' if current else ''}: {quota}")
            if not rows:
                lines.append('No saved accounts. Add subscription accounts in cswap first.')
            elif not owner:
                lines.append('No account selected yet.' if not session else 'This conversation uses the default login; ownership will be recorded on its next turn.')
            lines.append('Use /account 2 (or an email or alias) to choose. The conversation, model and thinking level stay; the next turn may rebuild the conversation cache.')
            c.send(address, '\n'.join(lines), markup=False)
            return
        target = accounts_mod.manual_target(rows, wanted, model)
        if session:
            # Record legacy ownership before moving; select never balances a resume.
            if owner is None:
                owner = accounts_mod.identity(accounts_mod.select(session, model))
            changed = accounts_mod.manual_switch(session, owner, target, model)
        else:
            changed = owner != accounts_mod.identity(target)
            ts['claude_account_preference'] = accounts_mod.identity(target)
        limitresume.cancel(ts)
        ts['last_ts'] = time.time()
        c._checkpoint(state)
        label = target.get('alias') or target['email']
        lead = f'Switched to Claude account {label}.' if changed else f'Already using Claude account {label}.'
        note = (' Same conversation, model and thinking level. The next turn may rebuild the conversation cache.'
                if session else ' Your next message starts the conversation on this account.')
        c.send(address, lead + note, markup=False)
    except (accounts_mod.AccountError, OSError, ValueError) as exc:
        c.send(address, 'Could not choose a Claude account: ' + str(exc), markup=False)


def _select_model(ts: dict, engine: str, model: str, adjust=None) -> str:
    """Point the topic at a model and describe the result. `adjust(ts)` runs
    after the move and before the description, for the caller's effort rules."""
    limitresume.cancel(ts)
    before = ts.get("engine") or config.default_engine()
    switched = engine != before
    had = topicstatus.has_conversation(ts)
    dropped = None
    if switched:
        dropped = ts.get("effort") if ts.get("effort") not in (None, "auto") else None
        ts["effort"] = None
    ts.update(engine=engine, model=model, pinned=True)
    if switched:
        c._hand_off(ts, ts.get("session_id"), f"You switched from {before.capitalize()} to {engine.capitalize()}.")
        ts["last_ts"] = time.time()
    if adjust:
        adjust(ts)
    return (topicstatus.switch_note(ts, before, had, dropped) if switched else
            topicstatus.same_conversation_note(ts, f"Model set to {topicstatus.model_name(engine, model)}."))


def _move_to_app(state: dict, key: str, inbound: Inbound, ts: dict, pv, raw_name: str) -> None:
    """/app [name]: continue this topic's Claude conversation in the Claude app.

    Conversation turns are `claude -p` processes, which Remote Control cannot
    attach to, so "start here, continue in the Claude app" needs the
    conversation moved: the topic lets go of it (like /new, so the next
    message here starts fresh with a summary of it) and lib/herald/rcresume.py
    resumes the same session as a named background session with Remote
    Control. A reply to one of its old messages no longer resumes it here."""
    from .. import rcresume  # noqa: PLC0415
    address = inbound.address
    if pv is not None:
        c.send(address, "A private conversation stays here. /private off first.")
        return
    engine = ts.get("engine") or config.default_engine()
    if engine != "claude":
        c.send(address, f"Only a Claude conversation can move to the Claude app; this topic is on {engine}.")
        return
    session_id = ts.get("session_id")
    if not session_id:
        c.send(address, "This topic has no conversation yet. Send a message first, then /app.")
        return
    if any(a.get("service") == "telegram" and a.get("key") == key for a in activity.active()):
        c.send(address, "I'm still working on this topic. Wait for the reply or /stop, then send /app.")
        return
    name = rcresume.app_name(raw_name, tgtopics.base_name(ts.get("topic_name") or "") or f"telegram-{key}")
    c.agents.abandon(key, ts)
    tgturns.cancel(key)
    turns = ts.get("turns", 0)
    moved = dict(ts.get("moved_to_app") or {})
    moved[session_id] = name
    ts["moved_to_app"] = dict(list(moved.items())[-20:])
    ts["previous_session"] = session_id
    c.handoff.ended(ts, session_id, "The last session moved to the Claude app.")
    ts["session_id"] = None
    ts["turns"] = 0
    ts["last_ts"] = time.time()
    ts.pop("work", None)
    ts["handoff_from"] = session_id
    ts["handoff_after_new"] = True
    c._clear_context(ts)
    c._checkpoint(state)
    note = c.send(address, f"Moving this conversation to the Claude app as {name}…")
    c._remember_turn(address, key, session_id, ts, [*inbound.message_ids, *note], turns=turns)
    model, effort = ts.get("model"), ts.get("effort")

    def work() -> None:
        try:
            res = rcresume.move_to_app(session_id, name, model=model, effort=effort)
        except RuntimeError as e:
            c.send(address, f"Moving it failed: {e}. This topic now starts fresh; "
                            f"/resume {session_id} continues the old conversation here.")
            return
        where = (f"Open it on claude.ai or in the Claude app: {res['link']}" if res["link"] else
                 "It hasn't connected to claude.ai yet; give it a minute, then find it in the app's session list.")
        c.send(address, f"{name} now continues this conversation. {where} "
                        "Your next message here starts a fresh conversation that knows what that one was doing.")

    threading.Thread(target=work, name=f"app-move-{key}", daemon=True).start()


def _resume_rc_session(state: dict, key: str, address: Address, query: str) -> None:
    """/resume <name>: restart a stopped Herald-started Claude session (one that
    claude.ai cannot restart by itself) on its claude.ai conversation. A name
    that fits several sessions, or no name, gets a picker. Runs off the
    dispatch thread, because finding and restarting a session takes seconds."""
    from .. import rcresume  # noqa: PLC0415

    def work() -> None:
        try:
            rows = rcresume.sessions()
        except RuntimeError as e:
            c.send(address, f"I couldn't list Claude sessions: {e}")
            return
        found = rcresume.find(query, rows)
        if len(found) == 1 and query:
            c.send(address, f"Restarting {found[0]['name']}…")
            try:
                c.send(address, rcresume.outcome_text(rcresume.resume(found[0])))
            except RuntimeError as e:
                c.send(address, f"Restarting {found[0]['name']} failed: {e}")
            return
        if not found:
            names = ", ".join(r["name"] for r in rcresume.latest_per_name(rows)[:5])
            c.send(address, f"No session Herald started is named like “{query}”. Recent ones: {names}. "
                            "Sessions you started on claude.ai restart on their own when you open them.")
            return
        choices = found[:RC_PICKER_LIMIT]
        token = secrets.token_hex(8)
        buttons = [[(f"{r['name']} · {rcresume.when(r)}" + (" · running" if r["running"] else ""),
                     f"rcresume:{token}:{i}")] for i, r in enumerate(choices)]
        more = len(found) - len(choices)
        prompt = (f"Which one? “{query}” fits {len(found)} sessions." if query else
                  "Which session should I restart? Most recent first.")
        if more > 0:
            prompt += f" {more} older ones aren't shown; add more of the name to narrow it."
        shown = c.send_buttons(address, prompt, buttons)
        if shown:
            # Not under the topic lock, which a running turn holds for its whole
            # length. The next checkpoint persists the menu.
            menus = state.setdefault("rc_resume_menus", {})
            for old, menu in list(menus.items()):
                if time.time() - menu.get("created", 0) > 86400:
                    menus.pop(old, None)
            menus[token] = {"key": key, "message_id": shown[0], "created": time.time(),
                            "choices": [{"id": r["id"], "name": r["name"]} for r in choices]}

    threading.Thread(target=work, name=f"rc-resume-{key}", daemon=True).start()


def _handle_rc_resume_callback(inbound: Inbound, state: dict) -> None:
    from .. import rcresume  # noqa: PLC0415
    cb = inbound.callback
    if not inbound.owner:
        c.answer(inbound, "Not your Herald.")
        return
    match = re.fullmatch(r"rcresume:([0-9a-f]{16}):(\d+)", cb.data or "")
    menu = (state.get("rc_resume_menus") or {}).get(match[1]) if match else None
    key = inbound.key
    ref = cb.ref
    if (not menu or menu.get("selected") or menu.get("key") != key or ref is None
            or menu.get("message_id") != ref.id
            or time.time() - menu.get("created", 0) > 86400 or int(match[2]) >= len(menu["choices"])):
        c.answer(inbound, "Send /resume again for a fresh list.")
        return
    menu["selected"] = True
    choice = menu["choices"][int(match[2])]
    c.answer(inbound, f"Restarting {choice['name']}")
    c.replace(ref, f"Restarting {choice['name']}…")
    address = inbound.address

    def work() -> None:
        try:
            row = next((r for r in rcresume.sessions() if r["id"] == choice["id"]), None)
            if row is None:
                c.replace(ref, f"{choice['name']} is no longer in Claude's session list.")
                return
            c.replace(ref, rcresume.outcome_text(rcresume.resume(row)))
        except RuntimeError as e:
            c.send(address, f"Restarting {choice['name']} failed: {e}")

    threading.Thread(target=work, name=f"rc-resume-{key}", daemon=True).start()


def _show_effort_picker(state: dict, key: str, ref: MessageRef, choice: dict,
                        *, selection_note: str | None = None) -> None:
    """Thinking levels for `choice`'s model. With `selection_note`, `ref` is the
    model picker being answered and is rewritten; otherwise `ref` is the
    person's message and a new picker is sent to its conversation."""
    address = ref.address
    if "efforts" not in choice or (choice["engine"] == "kiro" and choice.get("capabilities_version") != 1):
        text = "Thinking levels unavailable. Run /models again for a fresh list."
        if selection_note is not None:
            c.replace(ref, selection_note + "\n\n" + text)
        else:
            c.send(address, text)
        return
    if not choice["efforts"]:
        text = "This model has no adjustable thinking level."
        if selection_note is not None:
            c.replace(ref, selection_note + "\n\n" + text)
        else:
            c.send(address, text)
        return
    ts = c.topic_state(state, key)
    current = topicstatus.thinking(ts)
    levels = ["auto", *dict.fromkeys(choice["efforts"])]
    menus = state.setdefault("effort_menus", {})
    for token, menu in list(menus.items()):
        if time.time() - menu.get("created", 0) > 86400:
            menus.pop(token, None)
    token = secrets.token_hex(8)
    native = choice.get("default_effort")
    buttons = [((f"Default ({native})" if native else "Default") if level == "auto" else level,
                f"effort:{token}:{i}") for i, level in enumerate(levels)]
    text = (f"Choose a thinking level for {topicstatus.model_name(choice['engine'], choice['model'])}. "
            f"Current: {current}.")
    keyboard = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    message_id = None
    if selection_note is not None:
        if c.replace(ref, selection_note + "\n\n" + text, keyboard):
            message_id = ref.id
    else:
        shown = c.send_buttons(address, text, keyboard)
        message_id = shown[0] if shown else None
    if message_id is not None:
        menus[token] = {"key": key, "message_id": message_id, "created": time.time(),
                        "engine": choice["engine"], "model": choice["model"], "choices": levels}
    while len(menus) > 50:
        menus.pop(min(menus, key=lambda token: menus[token]["created"]))


def _choose_model(state: dict, key: str, ref: MessageRef, choice: dict, *, edit_picker: bool = False) -> None:
    config.reload()
    # Old persisted menus predate effort metadata. Refresh the selected engine
    # without invalidating their stable model identifiers.
    if "efforts" not in choice or (choice["engine"] == "kiro" and choice.get("capabilities_version") != 1):
        try:
            choice = next((r for r in think.available_models(choice["engine"])
                           if r["model"] == choice["model"]), choice)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            pass
    if choice["engine"] not in config.enabled_engines():
        text = f"{choice['engine']} is disabled. Reopen /models to choose an enabled provider."
        if edit_picker:
            c.replace(ref, text)
        else:
            c.send(ref.address, text)
        return
    ts = c.topic_state(state, key)

    def adjust(ts: dict) -> None:
        if "efforts" in choice:
            ts["effort_caps"] = choice
            configured = config.get(f"engines.{choice['engine']}.effort")
            if (choice["engine"] == "kiro" and configured in choice["efforts"]
                    and ts.get("effort") != "auto" and ts.get("effort") not in choice["efforts"]):
                ts.pop("effort", None)  # Use the configured effort, not an accidental CLI default.
            elif ts.get("effort") is None and configured in choice["efforts"]:
                pass  # the configured level applies to this model too
            elif ts.get("effort") not in choice["efforts"]:
                ts["effort"] = "auto"
        else:
            ts.pop("effort_caps", None)

    note = _select_model(ts, choice["engine"], choice["model"], adjust)
    c._sync_topic_name(ts, key, ref.address)
    if not edit_picker:
        c.send(ref.address, note)
    _show_effort_picker(state, key, ref, choice, selection_note=note if edit_picker else None)


def _model_catalog() -> tuple[list[dict], list[str]]:
    """Refresh the enabled first-party catalogs in parallel, without inference."""
    from concurrent.futures import ThreadPoolExecutor
    rows, errors = [], []
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = {engine: pool.submit(think.available_models, engine) for engine in config.enabled_engines()}
        for engine, job in jobs.items():
            try:
                rows.extend(job.result())
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                errors.append(f"{engine.capitalize()} model list unavailable. Try /models again.")
    return rows, errors


def _handle_models(inbound: Inbound, state: dict) -> None:
    if not inbound.owner:
        return
    address = inbound.address
    key = inbound.key
    config.reload()
    rows, errors = _model_catalog()
    ts = c.topic_state(state, key)
    if inbound.general:
        c._general_defaults(ts)
    arg = (inbound.text or "").strip().split(None, 1)
    selector = arg[1].strip() if len(arg) > 1 else ""
    if selector:
        matches = [r for r in rows if selector in (r["model"], r["engine"] + "/" + r["model"])]
        if len(matches) == 1:
            with c._lock_for(key):
                _choose_model(state, key, inbound.ref or MessageRef(address, None), matches[0])
            return
        c.send(address, "Choose a model below, or use /models engine/model.")
    lines = [topicstatus.now(ts), "Tap a model to switch, or use /models engine/model."]
    for vendor in config.enabled_engines():
        vendor_rows = [r for r in rows if r["engine"] == vendor]
        if vendor_rows:
            lines += ["", vendor.capitalize()]
            lines += [f"{r['name']}: {vendor}/{r['model']}" for r in vendor_rows]
    lines += ["", *errors] if errors else []
    c.send(address, "\n".join(lines))
    menus = state.setdefault("model_menus", {})
    # Bounded, persisted menus survive a restart without stale taps selecting
    # the wrong entry from a newer catalog.
    for token, menu in list(menus.items()):
        if time.time() - menu.get("created", 0) > 86400:
            menus.pop(token, None)
    group = secrets.token_hex(8)
    for offset in range(0, len(rows), 40):
        choices = rows[offset:offset + 40]
        token = secrets.token_hex(8)
        buttons = [(f"{r['engine'].capitalize()}: {r['name']}", f"model:{token}:{i}")
                   for i, r in enumerate(choices)]
        keyboard = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        shown = c.send_buttons(address, "Choose your model:", keyboard)
        if shown:
            menus[token] = {"key": key, "group": group, "message_id": shown[0],
                            "created": time.time(), "choices": choices}
    while len(menus) > 50:
        menus.pop(min(menus, key=lambda token: menus[token]["created"]))


def _handle_model_callback(inbound: Inbound, state: dict) -> None:
    cb = inbound.callback
    if not inbound.owner:
        c.answer(inbound, "Not your Herald.")
        return
    match = re.fullmatch(r"model:([0-9a-f]{16}):(\d+)", cb.data or "")
    menu = (state.get("model_menus") or {}).get(match[1]) if match else None
    key = inbound.key
    ref = cb.ref
    if (not menu or menu.get("selected") or menu.get("key") != key or ref is None
            or menu.get("message_id") != ref.id
            or time.time() - menu.get("created", 0) > 86400 or int(match[2]) >= len(menu["choices"])):
        c.answer(inbound, "Run /models again for a fresh list.")
        return
    # Acknowledge before waiting for a running turn's topic lock. Changing
    # its model must not race the turn writing back its session pointer.
    c.answer(inbound, "Switching after the current turn.")
    surface = c.surface_of(inbound.address)
    with c._lock_for(key):
        if menu.get("selected"):
            return  # Another tap on this message already won the topic lock.
        # Every page from this /models invocation is one choice. Consume all
        # pages under the topic lock before doing network I/O, so a queued tap
        # on another page cannot replace the selection.
        siblings = [m for m in state["model_menus"].values()
                    if m.get("key") == key and m.get("group") == menu.get("group")]
        for sibling in siblings:
            sibling["selected"] = True
        for sibling in siblings:
            if sibling["message_id"] == ref.id:
                continue
            other = MessageRef(inbound.address, sibling["message_id"])
            if not surface.delete(other):
                surface.clear_buttons(other)
        choice = menu["choices"][int(match[2])]
        _choose_model(state, key, ref, choice, edit_picker=True)


def _handle_effort_callback(inbound: Inbound, state: dict) -> None:
    cb = inbound.callback
    if not inbound.owner:
        c.answer(inbound, "Not your Herald.")
        return
    match = re.fullmatch(r"effort:([0-9a-f]{16}):(\d+)", cb.data or "")
    menu = (state.get("effort_menus") or {}).get(match[1]) if match else None
    key = inbound.key
    ref = cb.ref
    if (not menu or menu.get("selected") or menu.get("key") != key or ref is None
            or menu.get("message_id") != ref.id
            or time.time() - menu.get("created", 0) > 86400 or int(match[2]) >= len(menu["choices"])):
        c.answer(inbound, "Run /effort for a fresh picker.")
        return
    c.answer(inbound, "Updating after the current turn.")
    with c._lock_for(key):
        if menu.get("selected"):
            return
        menu["selected"] = True
        ts = c.topic_state(state, key)
        if ts.get("engine") != menu["engine"] or ts.get("model") != menu["model"]:
            c.replace(ref, "Your model changed. Use /effort for its current choices.")
            return
        level = menu["choices"][int(match[2])]
        limitresume.cancel(ts)
        ts["effort"] = level
        c.replace(ref, c._effort_note(ts))
