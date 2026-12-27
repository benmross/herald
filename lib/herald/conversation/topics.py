"""Owner-routed work and non-authoritative mail between topics in one chat.

The daemon alone knows private ingress and live turns. An agent can suggest
a control, but only a surface command or a matching owner tap executes it.
"""
from __future__ import annotations

import json
import secrets
import threading
import time

from .. import db, longrun, peers, tgturns, think, topicfiles, topicstatus, transcripts
from ..surfaces import Address, Button, SurfaceError
from . import core

FILE_ACTIONS = ("files", "link", "unlink")
ACTIONS = ("list", "show", "note", "run", "steer", "stop", "new", "model", "effort", *FILE_ACTIONS)
HELP = ("/topic list or /topic show NAME\n/topic note NAME message\n/topic run NAME request\n"
        "/topic steer NAME update\n/topic stop NAME or /topic new NAME\n"
        "/topic model NAME engine/model or /topic effort NAME level\n"
        "/topic files NAME, /topic link NAME file or /topic unlink NAME file\nUse the number for multiword names.")
_pending = {}
_guard = threading.Lock()


def directory(source, state):
    """Only topics on the same surface and chat. The app knows unused topics too."""
    surface = core.surface_of(source)
    if source.surface == "app":
        rows = [(surface.address_for(f"{source.chat}:{t['thread'] or 'main'}"), t["name"],
                 (t.get("last") or {}).get("date") or t["created"])
                for t in surface.store.topics() if not t["private"] and not t.get("bot")]
    else:
        rows = [(surface.address_for(key), ts.get("topic_name"), 0)
                for key, ts in state["threads"].copy().items() if key.startswith(f"{source.chat}:")]
        if not any(addr == source for addr, _, _ in rows):
            rows.append((source, None, 0))
    with db.session() as con:
        active = {r[0] for r in con.execute("""SELECT topic FROM agent_jobs
            WHERE state IN ('running','cancelling') AND suppressed=0
            UNION SELECT topic FROM device_jobs WHERE state='running'""")}
    out = {}
    for address, name, last in rows:
        if not address or address.chat != source.chat or core.is_private(address.key):
            continue
        ts = state["threads"].get(address.key, {})
        engine, model, effort = topicstatus.resolved(ts)
        at = max(last, ts.get("last_ts") or 0)
        out[address.key] = dict(number=address.conversation, name=name or ("General" if not address.thread else address.conversation),
                                engine=engine, model=model, effort=effort, working=address.key in core._live_turns or address.key in active,
                                last=longrun.clock(at) if at else None)
    if source.key not in out:
        raise ValueError("Unavailable in this conversation.")
    return out


def inspect(address, state, info):
    key = address.key
    ts = state["threads"].get(key, {})
    with db.session() as con:
        work = longrun.running(con, key)
        questions = [r[0] for r in con.execute("""SELECT question FROM questions WHERE chat_id=?
            AND thread_id IS ? AND state='pending' AND expires_at>?""", (address.chat, address.thread, time.time()))]
        row = con.execute("""SELECT payload FROM telegram_turns WHERE topic=? AND status='running'
            ORDER BY created_at DESC LIMIT 1""", (key,)).fetchone()
    payload = json.loads(row[0]) if row else {}
    task = "" if (payload.get("meta") or {}).get("agent_generation") else (payload.get("text") or "")[:600]
    path = transcripts.find(ts.get("session_id")) if ts.get("session_id") else None
    recent = [dict(request=t["user"][:400], reply=t["reply"][:700]) for t in transcripts.turns(path)[-3:]] if path else []
    run = longrun.get(key)
    if core.is_private(key):
        raise ValueError("Topic unavailable.")
    return dict(info, task=task or (ts.get("work") or {}).get("request"), run=longrun.text(run) if run else None,
                underway=work, questions=questions, recent=recent)


def mail(key):
    """What a new turn begins with. `peers.dispatch` brings notes into a turn that
    runs already; one never wakes an idle topic."""
    with db.session() as con:
        return [dict(r) for r in peers.pending(con, "topic/" + key)]


def label(info):
    return f"{info['name']} (#{info['number']})"


def file_request(key, action, body):
    """List, link or unlink the notes a topic's new sessions start with."""
    body = body.strip()
    force = body.endswith("--force")
    name = body.removesuffix("--force").strip()
    with db.session() as con:
        if action == "files":
            return topicfiles.describe(topicfiles.listing(con, key))
        if action == "unlink":
            return topicfiles.describe(topicfiles.unlink(con, key, name))
        try:
            return topicfiles.describe(topicfiles.link(con, key, name, force=force))
        except topicfiles.TooLarge as exc:
            raise ValueError(f"{exc} Add --force to link it anyway.") from exc


def request(source, state, action, target="", body="", *, propose=False, origin=None):
    topics = directory(source, state)
    if action == "list":
        return list(topics.values())
    hits = [source.key] if target in ("", ".") and action in FILE_ACTIONS else [
        k for k, v in topics.items() if v["number"] == target.removeprefix("#")]
    if not hits:
        hits = [k for k, v in topics.items() if v["name"].casefold() == target.casefold()]
    if len(hits) != 1:
        raise ValueError("Choose a unique topic from /topic list.")
    key = hits[0]
    dest = core.surface_of(source).address_for(key)
    if action == "show":
        return inspect(dest, state, topics[key])
    if action in FILE_ACTIONS and dest:
        if core.is_private(key) or core.is_private(source.key):
            raise ValueError("Topic unavailable.")
        # An agent changes its own topic at once and says so there. Another
        # topic's sessions are the owner's to change: a command, or a tap.
        if action == "files" or not propose or key == source.key:
            text = file_request(key, action, body)
            if propose and action != "files":
                core.send(dest, text)
            return text if key == source.key else f"{label(topics[key])}\n{text}"
        if action == "link":
            topicfiles.resolve(body.strip().removesuffix("--force"))
    if source.key == key or action not in ACTIONS or not dest:
        raise ValueError(HELP)
    body = body.strip()
    if bool(body) != (action in ("note", "run", "steer", "model", "effort", "link", "unlink")) or len(body) > 2400:
        raise ValueError(HELP)
    who, where = label(topics[source.key]), label(topics[key])
    if action == "note":
        now = time.time()
        with db.session() as con:
            con.execute("BEGIN IMMEDIATE")
            if con.execute("SELECT count(*) FROM agent_messages WHERE recipient=? AND offered IS NULL",
                           ("topic/" + key,)).fetchone()[0] >= 8:
                raise ValueError("That topic already has eight unread notes.")
            con.execute("INSERT INTO agent_messages(sender,recipient,body,created,expires) VALUES(?,?,?,?,?)",
                        (who, "topic/" + key, body, now, 253402300799))
        core.send(dest, f"Note from {who}\n{body}", durable=True)
        return (f"Sent to {where}, which reads it in the turn it is running." if key in core._live_turns else
                f"Left a note for {where}. It doesn't wake the topic, which reads it when its next turn starts.")
    if propose:
        nonce = secrets.token_hex(12)
        with _guard:
            for token in list(_pending):
                if _pending[token][0] < time.time():
                    del _pending[token]
            if len(_pending) >= 64:
                raise ValueError("Too many outstanding topic controls.")
            ids = core.send_buttons(source, f"{action.capitalize()} in {where}?\n{body}",
                                    [[Button("Confirm", "topic:" + nonce), Button("Cancel", "skiptopic:" + nonce)]])
            if not ids:
                raise ValueError("Could not show the topic control.")
            _pending[nonce] = (time.time() + 600, source, ids[0], action, dest.conversation, body,
                               state["threads"].get(key, {}).get("agent_generation"),
                               state["threads"].get(source.key, {}).get("agent_generation"))
        return "Waiting for your tap in this conversation."
    if not origin:
        raise ValueError("An owner command or tap is required.")
    notice = f"From {who} · {action}\n{body}"
    if action == "stop":
        core.send(dest, notice)
        return f"{where}: " + core._handle_stop(core.local_inbound(dest, "/stop"), key, state)
    if action in ("run", "steer"):
        event = core.local_inbound(dest, f"Owner request from topic {source.conversation} (message {origin}). "
            "No approvals carry over. Only the following request is yours to handle.\n\n" + body,
            routed=source.to_dict(), herald_input=True, causes=[{"text": f"Request from {who}"}])
        if action == "steer":
            if not core._try_steer(event, key, state):
                raise ValueError("No active turn accepted the update.")
            core.send(dest, notice)
            return f"Steered {where}."
    lock = core._lock_for(key)
    if not lock.acquire(blocking=False):
        raise ValueError("That topic is busy. Use steer to update its turn or stop to interrupt it.")
    try:
        if core.is_private(key) or core.is_private(source.key):
            raise ValueError("Topic unavailable.")
        if action == "model":
            engine, sep, model = body.partition("/")
            if not sep:
                engine, model = topics[key]["engine"], body
            think.resolve_engine(engine)
            if not any(r["model"] == model for r in think.available_models(engine)):
                raise ValueError("Unknown model for that engine.")
            command = f"/{engine} {model}"
        elif action == "effort":
            think.normalize_effort(body)
            command = "/effort " + body
        elif action == "new":
            command = "/new"
        if core.is_private(key) or core.is_private(source.key):
            raise ValueError("Topic unavailable.")
        core.send(dest, notice)
        if action == "run":
            longrun.user_wrote(key)
            try:
                core.handle(event, state)
            except Exception as exc:
                core._failed_turn(key, exc)
                raise ValueError("The destination turn was interrupted.") from exc
            if not event.meta.get("result_sent"):
                return f"Check {where} for the pending request or error."
            return None
        core.handle(core.local_inbound(dest, command), state)
        engine, model, effort = topicstatus.resolved(state["threads"][key])
        if action == "effort" and state["threads"][key].get("effort") != body.lower():
            raise ValueError("That effort was not applied.")
        return f"{where} · {'new conversation · ' if action == 'new' else ''}{engine} {model or 'default'} · {effort or 'auto'}"
    finally:
        lock.release()


def rpc(token, action, target, body):
    """Bind the local CLI to the daemon's actual main turn, never a claimed topic."""
    with db.session() as con:
        row = con.execute("SELECT topic,generation FROM agent_peers WHERE token=? AND worker IS NULL",
                          (peers.fingerprint(token),)).fetchone()
    if not row or core.is_private(row["topic"]):
        raise ValueError("Use a live nonprivate main conversation.")
    key = row["topic"]
    live = core._live_turns.get(key)
    if not live or live.address.surface != "app" or core.state["threads"][key].get("agent_generation") != row["generation"]:
        raise ValueError("The requesting conversation changed.")
    if action not in ("list", "show", "note", "files") and not (action in FILE_ACTIONS and target in ("", ".")):
        turn = tgturns.get(core._running_turns.get(key))
        payload = json.loads(turn["payload"]) if turn else {}
        if not payload.get("ref") or (payload.get("meta") or {}).get("herald_input"):
            raise ValueError("Only a direct user turn can propose a control.")
    return request(live.address, core.state, action, target, body, propose=True)


def handle(inbound, state):
    if not inbound.owner or inbound.edited or not inbound.ref or core.is_private(inbound.key):
        return
    try:
        if inbound.callback:
            kind, _, nonce = inbound.callback.data.partition(":")
            with _guard:
                item = _pending.get(nonce)
                if not item or item[1:3] != (inbound.address, inbound.ref.id):
                    raise ValueError("That topic control is unavailable.")
                del _pending[nonce]
            core.clear_buttons(inbound.ref)
            core.answer(inbound)
            if kind != "topic":
                return
            until, source, _, action, target, body, generation, sender = item
            key = f"{source.chat}:{target}"
            if (until < time.time() or state["threads"].get(key, {}).get("agent_generation") != generation
                    or state["threads"].get(source.key, {}).get("agent_generation") != sender):
                raise ValueError("That control expired or the conversation changed.")
        else:
            _, action, target, body = (inbound.text.strip().split(None, 3) + ["", "", ""])[:4]
            if action not in ACTIONS:
                raise ValueError(HELP)
        result = request(inbound.address, state, action, target, body, origin=inbound.ref.id)
        if isinstance(result, list):
            result = "\n".join(f"{label(t)} · {t['engine']} · {'working' if t['working'] else 'idle'} · {t['last'] or 'unused'}"
                               for t in result)
        elif isinstance(result, dict):
            result = "\n".join([f"{label(result)} · {result['engine']} {result['model'] or ''} · {result['effort'] or 'auto'}",
                                result["task"] or "", result["run"] or "", *([] if result["run"] else result["underway"]),
                                *result["questions"],
                                *(f"{r['request']}\n{r['reply']}" for r in result["recent"])])
        if result and not core.is_private(inbound.key):
            core.send(inbound.address, result)
    except (ValueError, RuntimeError, OSError, SurfaceError) as exc:
        core.send(inbound.address, str(exc))


def handle_files(inbound):
    """/files, /files link NAME [--force], /files unlink NAME. Answered without a model."""
    if not inbound.owner or inbound.edited:
        return
    _, action, body = (inbound.text.strip().split(None, 2) + ["", ""])[:3]
    try:
        if action not in ("", "link", "unlink"):
            raise ValueError("Use /files, /files link NAME or /files unlink NAME.")
        if action and core.is_private(inbound.key):
            raise ValueError("Private mode saves nothing. Leave it before linking or unlinking files.")
        text = file_request(inbound.key, action or "files", body)
    except (ValueError, OSError) as exc:
        text = str(exc)
    core.send(inbound.address, text)


def report(dest, state, sources, result):
    """Reply as a visible message only. A result never starts another turn."""
    if core.is_private(dest.key):
        return
    for source in set(sources):
        if source.chat != dest.chat or source.surface != dest.surface or core.is_private(source.key):
            continue
        name = state["threads"].get(dest.key, {}).get("topic_name") or dest.conversation
        text = result.text if result.ok else ("Stopped." if result.cancelled else "Turn failed. See the destination topic.")
        core.send(source, f"From {name}\n{text or '(no reply)'}", durable=True)
