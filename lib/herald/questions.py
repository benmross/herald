"""Questions in the asking conversation, with durable answers and consent.

An answer goes back to the session that asked and to no other. A question
asked from a conversation turn may wake that same topic; any other asker reads
its answer with `result` or `wait`. Questions go through the surface layer:
`chat_id` and `thread_id` are the conversation's address (surfaces/model.py).

Ordinary answers are choices or explicit replies to the question message.
Consent requires the owner's Approve button. Neither grants a safety override
nor executes the action described in the question.
"""

from __future__ import annotations

import json
import os
import time

from . import approvals, config, db, notify, private, red, tgtext
from .surfaces.model import Button, Outbound

CALLBACK = "question"


def get(question_id: int) -> dict:
    with db.session() as con:
        row = con.execute("SELECT * FROM questions WHERE id=?", (question_id,)).fetchone()
        if row is None:
            raise ValueError("question does not exist")
        result = dict(row)
        if result["state"] == "pending" and result["expires_at"] <= time.time():
            con.execute("UPDATE questions SET state='expired' WHERE id=? AND state='pending'",
                        (question_id,))
            if result["approval_id"]:
                con.execute("UPDATE approvals SET state='expired' WHERE id=? AND state='pending'",
                            (result["approval_id"],))
            result["state"] = "expired"
    result["options"] = json.loads(result["options"])
    return result


def result(question_id: int) -> dict:
    row = get(question_id)
    # Consume affirmative consent through red.py exactly once, recording a
    # receipt. A crash after the tap but before consumption is recoverable.
    if row["approval_id"] and row["state"] == "answered" and row["answer"] == "Approve":
        approval = approvals.get(row["approval_id"])
        if approval and approval["state"] == approvals.APPROVED:
            try:
                red.execute(row["approval_id"], actor=row["actor"])
            except PermissionError:
                # Another reader may have claimed the same receipt.
                if (approvals.get(row["approval_id"]) or {}).get("state") != approvals.DONE:
                    raise
        receipt = db.query("SELECT id FROM actions WHERE approval_id=? AND kind='consent'",
                           (row["approval_id"],))
        row["approved"] = bool(receipt)
    else:
        row["approved"] = False
    return row


def asked_from(own, address) -> bool:
    """Whether the question lands in the asking process's own conversation.

    Only then may an answer re-enter that conversation as a message. A
    terminal, remote or scheduled session has no topic: its question is shown
    in Updates (or wherever `--telegram-thread` says), which is somebody else's
    conversation. Waking it hands the answer to a session that never asked. On
    25 Nov 2026 that session read an approval for a deploy and performed it
    from the question text, while the session that had asked was still
    waiting to do the same thing from its own working tree.
    """
    return own is not None and address is not None and own.key == address.key


def request(question: str, *, options: list[str] | None = None, approval: bool = False,
            actor: str = "session", timeout: int = 86400, wake: bool = True,
            thread_id=None) -> dict:
    private.refuse("A question")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("a question needs text")
    if not 1 <= timeout <= 604800:
        raise ValueError("timeout must be between 1 second and 7 days")
    options = list(options or [])
    if approval and options:
        raise ValueError("approval questions use fixed Approve / Decline buttons")
    if approval:
        options = ["Approve", "Decline"]
    if len(options) > 8 or len(set(options)) != len(options):
        raise ValueError("use at most eight distinct options")
    if any(not isinstance(o, str) or not o.strip() or len(o) > 80 for o in options):
        raise ValueError("each option must contain 1 to 80 characters")
    text = red.render("consent", {"question": question}) if approval else question
    if not approval:
        text += "\n\nTap a choice or reply to this message." if options else "\n\nReply to this message."
    if len(text.encode("utf-16-le")) // 2 > tgtext.LIMIT - 100:
        raise ValueError("the complete question must fit one message")
    own = notify.own_address()
    address = notify.target(thread_id) if thread_id is not None else (own or notify.unprompted_address())
    if address is None:
        raise RuntimeError("no surface is configured to ask on")
    wake = wake and asked_from(own, address)
    with db.session() as con:
        approval_id = None
        if approval:
            approval_id = con.execute(
                "INSERT INTO approvals (ts,actor,kind,target,summary,payload,state)"
                " VALUES (?,?,'consent',?,?,?,'pending')",
                (db.now(), actor, f"{address.surface}:{address.key}", question,
                 json.dumps({"question": question}))).lastrowid
        question_id = con.execute(
            "INSERT INTO questions (ts,actor,question,options,chat_id,thread_id,approval_id,wake,expires_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (db.now(), actor, question, json.dumps(options), address.chat, address.thread,
             approval_id, int(wake), time.time() + timeout)).lastrowid
    try:
        from . import surfaces
        try:
            refs = surfaces.get(address.surface).send(address, Outbound(
                markdown=text, plain=True, kind="request",
                buttons=[[Button(option, f"{CALLBACK}:{question_id}:{i}")] for i, option in enumerate(options)]))
        except surfaces.SurfaceError as exc:
            # Callers (`herald ask`) report a RuntimeError as "not delivered".
            raise RuntimeError("could not deliver the question") from exc
        if not refs or refs[0].id is None:
            raise RuntimeError("could not deliver the question")
        with db.session() as con:
            con.execute("UPDATE questions SET message_id=? WHERE id=?", (refs[0].id, question_id))
    except Exception:
        with db.session() as con:
            con.execute("UPDATE questions SET state='expired' WHERE id=?", (question_id,))
            if approval_id:
                con.execute("UPDATE approvals SET state='expired' WHERE id=? AND state='pending'",
                            (approval_id,))
        raise
    return get(question_id)


def _by(surface: str) -> str:
    """Who answered, as recorded: Telegram's owner by user id, as before."""
    if surface == "telegram":
        return f"telegram:{config.secret('telegram.user_id')}"
    return f"{surface}:owner"


def answer(question_id: int, text: str, *, by: str, owner: bool, chat, thread, message_id,
           choice: int | None = None) -> dict | None:
    """Called by the conversation core only. Binds the owner (as the surface
    authorised them), the conversation and the message."""
    if not owner:
        return None
    row = get(question_id)
    if (str(chat) != str(row["chat_id"]) or message_id != row["message_id"]
            or (thread or None) != (row["thread_id"] or None)):
        return None
    if choice is not None:
        if not 0 <= choice < len(row["options"]):
            return None
        text = row["options"][choice]
    elif row["approval_id"]:
        return None  # A text reply, including "yes", cannot grant consent.
    if not text.strip():
        return None
    who = _by(by)
    with db.session() as con:
        won = con.execute(
            "UPDATE questions SET state='answered',answer=?,answered_at=?,answered_by=?"
            " WHERE id=? AND state='pending' AND expires_at>?",
            (text, db.now(), who, question_id, time.time())).rowcount
        if not won:
            return None
        if row["approval_id"]:
            state = approvals.APPROVED if choice == 0 else approvals.DENIED
            won = con.execute(
                "UPDATE approvals SET state=?,decided_at=?,decided_by=? WHERE id=? AND state='pending'",
                (state, db.now(), who, row["approval_id"])).rowcount
            if not won:
                raise PermissionError("the consent request is no longer pending")
    return result(question_id)


def reply(chat, thread, reply_to, text: str, *, by: str, owner: bool) -> dict | None:
    """A typed reply to a question's message answers it."""
    rows = db.query("SELECT id FROM questions WHERE chat_id=? AND message_id=?", (chat, reply_to))
    if not rows:
        return None
    return answer(rows[0]["id"], text or "", by=by, owner=owner, chat=chat, thread=thread,
                  message_id=reply_to)


def _process_token(pid: int) -> str:
    """`pid:starttime`, so a recycled pid is not mistaken for the waiter."""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as file:
            stat = file.read()
        return f"{pid}:{stat.rsplit(')', 1)[1].split()[19]}"
    except (OSError, IndexError):
        return str(pid)


def waiter_alive(token: str | None) -> bool:
    """Whether the process that said it would wait for this answer still is."""
    if not token:
        return False
    try:
        pid = int(token.split(":", 1)[0])
        os.kill(pid, 0)
    except (ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    return ":" not in token or _process_token(pid) == token


def wait(question_id: int) -> dict:
    """Block until the question is answered or expires.

    The waiter is recorded rather than switching off the topic wake. Until
    9 Dec 2026 a wait set `wake=0`, so the answer went only to this process.
    When it died first (a Telegram turn's scope is stopped when the turn
    ends, and a nohup or setsid job inside it goes too), the tap said "the
    session that asked will pick it up" and nothing ever did: a TestFlight
    upload approval was stranded that way. Now the bridge wakes the topic
    unless this waiter is still alive to collect the answer itself.
    """
    with db.session() as con:
        con.execute("UPDATE questions SET waiter=? WHERE id=? AND state='pending'",
                    (_process_token(os.getpid()), question_id))
    while True:
        row = result(question_id)
        if row["state"] != "pending":
            return row
        time.sleep(1)
