"""Herald's one door out to Google.

Reading Google is spread across the collectors. Writing is not: every calendar
event, task, label or draft Herald creates goes through this module, and every
call here records a row in the `actions` table before it returns. That is what
makes CLAUDE.md's amber tier real -- "reversible actions that only the user sees,
in service of a standing instruction, never silent" -- because the dawn
snapshot reads that table and the digest reports what accumulated.

Two things are deliberately absent. There is no function that sends mail or
any other message, and none that shares a file or changes a permission: those
are red, and red actions live in red.py, which acts only on the user's tap.
tools/check.py and the tools/guard.py hook both enforce that split. And there is no delete for anything a person could miss: a calendar event
Herald manages is cancelled (retitled and greyed) rather than removed, because
Calendar has no trash and CLAUDE.md says trash, never delete.

The two deletes here are both about things no person could miss, and both
refuse rather than guess. `calendar_delete_own` takes back an event Herald
itself created, proven by a `calendar.create` row in the actions table; it is
undo. `calendar_delete_synced` removes a scraper-written, unedited event in a
category the user has ruled off one of Herald's own firehose calendars; it exists
because greying a whole category as CANCELLED would be false.

`tools/check.py` enforces the "only door" part: no other file may call a
mutating method on a Google service.

Calendar identity, carried over from the sync this replaced so the events it
already wrote are recognised natively:

  extendedProperties.private.syncKey   stable source id, e.g. "feed:12487837"
  extendedProperties.private.syncHash  hash of the fields WE last wrote

If a live event's fields still hash to syncHash, nobody has touched it since
the last write and it may be updated freely. If they differ, the user edited it by
hand: their summary, start, end and description win, and only location and the
source link are refreshed.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import os
import re
from email.message import EmailMessage

import functools
import inspect
from urllib.parse import urlsplit

from . import config, db, google, gtasks, mailfmt, private

TZ = "America/New_York"
CANCEL_PREFIX = "CANCELLED - "

# Fields the user's manual edits are allowed to own, and the ones refreshed anyway.
PROTECTED = ("summary", "start", "end", "description")
ALWAYS_REFRESH = ("location", "source")


# --------------------------------------------------------------------------
# Calendar
# --------------------------------------------------------------------------

def calendar_service():
    return google.service("calendar", "v3")


def calendar_id(name: str) -> str | None:
    """The id of a calendar the user can see, by its display name.

    Read from the gcal collector's facts first (free), then from the API.
    """
    with db.session() as con:
        row = con.execute(
            "SELECT external_id FROM facts WHERE source='gcal' AND kind='calendar'"
            " AND title = ?", (name,)).fetchone()
    if row:
        return row[0]
    page = None
    svc = calendar_service()
    while True:
        resp = svc.calendarList().list(pageToken=page, maxResults=250).execute()
        for cal in resp.get("items", []):
            if cal.get("summary") == name:
                return cal["id"]
        page = resp.get("nextPageToken")
        if not page:
            return None


def primary_calendar_name() -> str | None:
    """The display name of the account's primary calendar.

    Google accepts "primary" as an id, but calendars.roles is keyed by display
    name, and the primary calendar's display name is the account address.
    """
    with db.session() as con:
        row = con.execute(
            "SELECT title FROM facts WHERE source='gcal' AND kind='calendar'"
            " AND json_extract(data, '$.primary') = 1").fetchone()
    if row:
        return row[0]
    page = None
    svc = calendar_service()
    while True:
        resp = svc.calendarList().list(pageToken=page, maxResults=250).execute()
        for cal in resp.get("items", []):
            if cal.get("primary"):
                return cal.get("summary")
        page = resp.get("nextPageToken")
        if not page:
            return None


def field_hash(body: dict) -> str:
    parts = [
        body.get("summary") or "",
        (body.get("start") or {}).get("dateTime", "") or (body.get("start") or {}).get("date", ""),
        (body.get("end") or {}).get("dateTime", "") or (body.get("end") or {}).get("date", ""),
        body.get("location") or "",
        body.get("description") or "",
        body.get("colorId") or "",
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:20]


def summarize(ev: dict) -> dict:
    """Reduce a Google event to what a sync needs to reason about."""
    props = (ev.get("extendedProperties") or {}).get("private") or {}
    body = {
        "summary": ev.get("summary", "") or "",
        "start": ev.get("start", {}) or {},
        "end": ev.get("end", {}) or {},
        "location": ev.get("location", "") or "",
        "description": ev.get("description", "") or "",
        "colorId": ev.get("colorId", "") or "",
    }
    stored = props.get("syncHash", "")
    return {
        "id": ev["id"],
        "syncKey": props.get("syncKey", ""),
        "summary": body["summary"],
        "start": body["start"].get("dateTime") or body["start"].get("date"),
        "end": body["end"].get("dateTime") or body["end"].get("date"),
        "location": body["location"],
        "description": body["description"],
        "colorId": body["colorId"],
        "managed": bool(stored),
        "user_modified": bool(stored) and field_hash(body) != stored,
        "cancelled_since": props.get("cancelledSince", ""),
        "status": ev.get("status"),
    }


def calendar_event(cal_id: str, event_id: str) -> dict:
    """One live event, whole. Read only; amber.py checks attendees with it."""
    return calendar_service().events().get(calendarId=cal_id, eventId=event_id).execute()


def calendar_window(cal_id: str, lo: dt.datetime, hi: dt.datetime) -> list[dict]:
    """Every event on one calendar in [lo, hi), summarised. Read only."""
    svc = calendar_service()
    items, tok = [], None
    while True:
        r = svc.events().list(calendarId=cal_id, timeMin=lo.isoformat(),
                              timeMax=hi.isoformat(), singleEvents=True,
                              orderBy="startTime", showDeleted=False,
                              maxResults=250, pageToken=tok).execute()
        items += r.get("items", [])
        tok = r.get("nextPageToken")
        if not tok:
            break
    return [summarize(e) for e in items]


def _source_url(value: str | None) -> str | None:
    """Calendar source metadata requires an absolute HTTP(S) URL.

    Sources often supply a bare domain/path. Repair that unambiguous case;
    omit unusable optional metadata rather than failing the whole event sync.
    Do not strip path punctuation or change query strings (including signatures).
    """
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or re.search(r"[\s\x00-\x1f\x7f\\]", value):
        return None
    if value.startswith("//"):
        value = "https:" + value
    elif not re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:", value):
        # A relative path or a prose label is not a hostname to guess at.
        if "." not in value.split("/", 1)[0]:
            return None
        value = "https://" + value
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        if (parsed.scheme not in ("http", "https") or not host
                or parsed.username is not None or parsed.password is not None):
            return None
        # urlsplit validates IPv6 literals and ports on access, but not DNS names.
        if ":" not in host:
            labels = host.encode("idna").decode("ascii").rstrip(".").split(".")
            if any(not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?",
                                    label) for label in labels):
                return None
        if parsed.port is not None and parsed.port == 0:
            return None
    except (ValueError, UnicodeError):
        return None
    return value


def _calendar_source(body: dict) -> dict:
    """Also protect writes from callers that construct their own event bodies.

    Keep explicit source=None patches (clear metadata), and never mutate the
    caller's body or its nested source dictionary.
    """
    if "source" not in body or body["source"] is None:
        return body
    body = dict(body)
    source = body.pop("source")
    if isinstance(source, dict) and (url := _source_url(source.get("url"))):
        body["source"] = {**source, "url": url}
    return body


def build_event(*, summary: str, start: str, end: str | None, all_day: bool,
                location: str = "", description: str = "", color_id: str = "",
                sync_key: str, source_url: str | None = None,
                source_title: str | None = None,
                reminder_minutes: int | None = None) -> dict:
    """A Calendar event body carrying Herald's identity properties."""
    if all_day:
        # Google treats an all-day `end.date` as EXCLUSIVE, but sources carry
        # an inclusive last day ("runs through Oct 3"). Without this a
        # multi-day exhibition renders a day short.
        sd = dt.date.fromisoformat(start[:10])
        ed = dt.date.fromisoformat((end or start)[:10])
        end_is_midnight = (end or "")[11:16] in ("", "00:00")
        if ed <= sd or not end_is_midnight:
            ed = ed + dt.timedelta(days=1)
        s = {"date": sd.isoformat()}
        e = {"date": ed.isoformat()}
    else:
        if not end:
            end = (dt.datetime.fromisoformat(start) + dt.timedelta(hours=1)).isoformat()
        s = {"dateTime": start, "timeZone": TZ}
        e = {"dateTime": end, "timeZone": TZ}
    body = {
        "summary": summary,
        "location": location or "",
        "description": description or "",
        "start": s,
        "end": e,
        "transparency": "transparent",
    }
    if color_id:
        body["colorId"] = color_id
    if url := _source_url(source_url):
        body["source"] = {"title": (source_title or "Source")[:60], "url": url}
    if reminder_minutes is not None and reminder_minutes >= 0:
        body["reminders"] = {"useDefault": False,
                             "overrides": [{"method": "popup", "minutes": reminder_minutes}]}
    else:
        body["reminders"] = {"useDefault": False, "overrides": []}
    body["extendedProperties"] = {"private": {
        "syncKey": sync_key,
        "syncHash": field_hash(body),
    }}
    return body


def _projected(existing: dict, patch: dict) -> dict:
    """What the live event will look like after a partial patch."""
    def block(v):
        return {"dateTime": v} if "T" in (v or "") else {"date": v}
    return {
        "summary": patch.get("summary", existing["summary"]),
        "start": block(existing["start"]),
        "end": block(existing["end"]),
        "location": patch.get("location", existing["location"]),
        "description": patch.get("description", existing["description"]),
        "colorId": patch.get("colorId", existing["colorId"]),
    }


def merge_for_update(existing: dict, desired: dict) -> dict:
    """The merge policy for a hand-edited event: refresh only what is ours."""
    patch = {k: desired[k] for k in ALWAYS_REFRESH if k in desired}
    patch["extendedProperties"] = {"private": dict(desired["extendedProperties"]["private"])}
    patch["extendedProperties"]["private"]["syncHash"] = field_hash(_projected(existing, patch))
    return patch


def _log(con, actor: str, tier: str, kind: str, target: str, summary: str,
         ref: str | None, account: str | None = None) -> None:
    db.record_action(con, actor=actor, tier=tier, kind=kind, target=target,
                     summary=summary[:200], ref=ref, account=account)
    # Commit now, not when the caller's run ends. The Google write has
    # already happened; if the process is killed before the collector's
    # final commit, the audit row must not roll back with it. On 9 Sep 2026
    # a killed sync left 104 real events on the calendar with no record.
    con.commit()


def calendar_insert(con, *, actor: str, cal_id: str, cal_name: str, body: dict,
                    tier: str = "amber") -> dict:
    body = _calendar_source(body)
    ev = calendar_service().events().insert(calendarId=cal_id, body=body,
                                               sendUpdates="none").execute()
    start = body["start"].get("dateTime") or body["start"].get("date")
    _log(con, actor, tier, "calendar.create", cal_name,
         f"added '{body.get('summary', '')}' on {start[:16]}", f"gcal:{cal_id}:{ev['id']}")
    return ev


def calendar_update(con, *, actor: str, cal_id: str, cal_name: str,
                    event_id: str, body: dict, tier: str = "amber") -> dict:
    body = _calendar_source(body)
    ev = calendar_service().events().update(calendarId=cal_id, eventId=event_id,
                                            body=body, sendUpdates="none").execute()
    _log(con, actor, tier, "calendar.update", cal_name,
         f"updated '{body.get('summary', '')}'", f"gcal:{cal_id}:{event_id}")
    return ev


def calendar_patch(con, *, actor: str, cal_id: str, cal_name: str,
                   event_id: str, patch: dict, what: str,
                   tier: str = "amber", quiet: bool = False) -> dict:
    """A partial update. `quiet` skips the audit row for identity-only
    patches (stamping a syncKey onto an event) that change nothing the user sees."""
    patch = _calendar_source(patch)
    ev = calendar_service().events().patch(calendarId=cal_id, eventId=event_id,
                                           body=patch, sendUpdates="none").execute()
    if not quiet:
        _log(con, actor, tier, "calendar.update", cal_name, what,
             f"gcal:{cal_id}:{event_id}")
    return ev


def calendar_cancel(con, *, actor: str, cal_id: str, cal_name: str,
                    existing: dict, sync_key: str, color_id: str = "8",
                    tier: str = "amber") -> dict | None:
    """Mark a managed event cancelled: retitle and grey, never delete.

    The stored hash is recomputed for the cancelled shape, so an event that
    later reappears in its source is restored cleanly instead of being treated
    as a hand edit and left saying CANCELLED forever.
    """
    if existing["summary"].startswith(CANCEL_PREFIX):
        return None
    since = existing.get("cancelled_since") or dt.date.today().isoformat()
    patch = {"summary": CANCEL_PREFIX + existing["summary"], "colorId": color_id}
    props = {"syncKey": sync_key, "cancelledSince": since,
             "syncHash": field_hash(_projected(existing, patch))}
    patch["extendedProperties"] = {"private": props}
    ev = calendar_service().events().patch(calendarId=cal_id, eventId=existing["id"],
                                           body=patch, sendUpdates="none").execute()
    _log(con, actor, tier, "calendar.cancel", cal_name,
         f"marked '{existing['summary']}' cancelled", f"gcal:{cal_id}:{existing['id']}")
    return ev


def calendar_restore(con, *, actor: str, cal_id: str, cal_name: str,
                     existing: dict, color_id: str = "6",
                     tier: str = "amber") -> dict | None:
    """Undo calendar_cancel: drop the prefix and the grey. Used by repairs
    and by a sync when a source turns out not to have dropped the event."""
    if not existing["summary"].startswith(CANCEL_PREFIX):
        return None
    patch = {"summary": existing["summary"][len(CANCEL_PREFIX):], "colorId": color_id}
    props = {"syncKey": existing["syncKey"], "cancelledSince": "",
             "syncHash": field_hash(_projected(existing, patch))}
    patch["extendedProperties"] = {"private": props}
    ev = calendar_service().events().patch(calendarId=cal_id, eventId=existing["id"],
                                           body=patch, sendUpdates="none").execute()
    _log(con, actor, tier, "calendar.restore", cal_name,
         f"restored '{patch['summary']}' (was marked cancelled)",
         f"gcal:{cal_id}:{existing['id']}")
    return ev


def calendar_delete_own(con, *, actor: str, cal_id: str, cal_name: str,
                        event_id: str, summary: str, tier: str = "amber") -> bool:
    """Delete an event, but only one Herald itself created.

    This is the one delete in the module and it exists for undo: on
    9 September 2026 a sync ran against half-migrated facts and created 51
    duplicates, and greying duplicates of Herald's own making would have left
    them cluttering the calendar for no one's benefit. The guard is the
    actions table: if no `calendar.create` row references the event, this
    refuses, because then it might be something the user made.
    """
    ref = f"gcal:{cal_id}:{event_id}"
    own = con.execute("SELECT 1 FROM actions WHERE kind='calendar.create' AND ref=?",
                      (ref,)).fetchone()
    if not own:
        return False
    calendar_service().events().delete(calendarId=cal_id, eventId=event_id, sendUpdates="none").execute()
    _log(con, actor, tier, "calendar.delete", cal_name,
         f"deleted Herald's own duplicate '{summary}'", ref)
    return True


def calendar_delete_approved(con, *, actor: str, cal_id: str, cal_name: str,
                             event_id: str, summary: str) -> None:
    """Delete an event the user named and approved with a tap.

    The third delete, and the only one that reaches events Herald did not
    create: ones the user typed in, or ones early sessions made before creates
    were logged. Callable only from inside red.py's `calendar.delete`
    performer (`red.acting()`), so the tap that lists this event is the only
    way here. Google keeps a deleted event in the calendar's trash for 30
    days, and attendees are not told.
    """
    from . import red  # noqa: PLC0415
    approval_id = red.acting()
    if approval_id is None:
        raise PermissionError("calendar_delete_approved runs only inside an approved "
                              "calendar.delete; use `herald act calendar-delete`")
    calendar_service().events().delete(calendarId=cal_id, eventId=event_id,
                                       sendUpdates="none").execute()
    db.record_action(con, actor=actor, tier="red", kind="calendar.delete", target=cal_name,
                     summary=f"deleted '{summary}' (approved)"[:200],
                     ref=f"gcal:{cal_id}:{event_id}", approval_id=approval_id)
    con.commit()


def calendar_delete_synced(con, *, actor: str, cal_id: str, cal_name: str,
                           event: dict, reason: str, key_prefixes: tuple[str, ...],
                           tier: str = "amber") -> bool:
    """Delete a scraper-written event the user has asked never to see again.

    The second delete in this module, and narrower than it sounds.
    `calendar_delete_own` is undo: events Herald itself created. This is the
    other case, raised on 9 September 2026 -- a machine-filled events calendar is a firehose Herald owns and keeps deterministically,
    and when the user rules a whole category off it, the ones already there have to
    go too or the rule only applies to the future. Greying them with
    CANCELLED would be a lie: they are not cancelled, they are unwanted, and
    a calendar full of false cancellations is worse than one with none.

    Three conditions, all required. The event must be **managed** -- it
    carries a syncHash, so a sync wrote it and no person did. It must be
    **unmodified** since that write, so the user has not edited it. And its
    syncKey must start with one of `key_prefixes`, which the caller sets to
    its own scraper sources; that is what keeps this away from `manual:`
    schedules and the `email:` events the scout cycle extracts. Anything
    failing a condition is refused, and the caller is expected to say so
    rather than pretend it went.
    """
    if not event.get("managed") or event.get("user_modified"):
        return False
    if not (event.get("syncKey") or "").startswith(key_prefixes):
        return False
    ref = f"gcal:{cal_id}:{event['id']}"
    calendar_service().events().delete(calendarId=cal_id, eventId=event["id"], sendUpdates="none").execute()
    _log(con, actor, tier, "calendar.delete", cal_name,
         f"removed '{event['summary']}' ({reason})", ref)
    return True


# --------------------------------------------------------------------------
# Tasks
# --------------------------------------------------------------------------

def _tasklist_id(svc, name: str) -> str | None:
    page = None
    while True:
        resp = svc.tasklists().list(maxResults=100, pageToken=page).execute()
        for tl in resp.get("items", []):
            if tl.get("title") == name:
                return tl["id"]
        page = resp.get("nextPageToken")
        if not page:
            return None


def _task_user_request(statement: str) -> str:
    """Require an interactive request, retained in the audit row.

    This is a caller contract, not authentication of the quoted statement.
    Cycles only get amber.task_create; they cannot use these interactive doors.
    """
    if os.environ.get("HERALD_ACTOR"):
        raise PermissionError("task completion and new lists require an interactive request")
    if not isinstance(statement, str) or not statement.strip():
        raise ValueError("quote the user's explicit request; do not infer it")
    return statement.strip()


def tasklist_create(con, *, actor: str, title: str, user_request: str) -> dict:
    """Create a list only on an explicit conversational request, never a cycle."""
    request = _task_user_request(user_request)
    title = title.strip()
    if not title:
        raise ValueError("a task list needs a title")
    svc = google.service("tasks", "v1")
    if _tasklist_id(svc, title):
        raise ValueError(f"a Google Tasks list named {title!r} already exists")
    result = svc.tasklists().insert(body={"title": title}).execute()
    _log(con, actor, "green", "tasklist.create", title,
         f"created task list '{title[:60]}'. User request: {request}",
         f"gtask-list:{result['id']}")
    db.put_fact(con, "gtasks", "list", external_id=result["id"], title=result["title"])
    con.commit()
    return result


def _task_status(con, *, actor: str, list_name: str, task_id: str,
                 status: str, user_statement: str, tier: str) -> dict:
    statement = _task_user_request(user_statement)
    if tier not in ("green", "amber"):
        raise ValueError("private task changes must be green or amber")
    svc = google.service("tasks", "v1")
    lid = _tasklist_id(svc, list_name)
    if not lid:
        raise ValueError(f"no Google Tasks list named {list_name!r}")
    if not task_id or "::" in task_id:
        raise ValueError("task_id must be Google's task id within the named list")
    existing = svc.tasks().get(tasklist=lid, task=task_id).execute()
    if existing.get("deleted"):
        raise ValueError("the task has been deleted")
    # Assigned tasks may be visible in Docs or Chat to other people.
    if existing.get("assignmentInfo"):
        raise PermissionError("assigned tasks are not private Google Tasks")
    if existing.get("status") == status:
        gtasks.store_task(con, list_id=lid, list_name=list_name, task=existing)
        con.commit()
        return existing
    body = {"status": status, "completed": (
        dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        if status == "completed" else None)}
    task = svc.tasks().patch(tasklist=lid, task=task_id, body=body).execute()
    verb = "completed" if status == "completed" else "reopened"
    action = "complete" if status == "completed" else "reopen"
    _log(con, actor, tier, f"task.{action}", list_name,
         f"{verb} task '{existing.get('title', '')[:60]}'. User statement: {statement}",
         f"gtask:{lid}:{task_id}")
    gtasks.store_task(con, list_id=lid, list_name=list_name, task=task)
    con.commit()
    return task


def task_complete(con, *, actor: str, list_name: str, task_id: str,
                  user_statement: str, tier: str = "amber") -> dict:
    """Complete a private task after the user explicitly says it is done."""
    return _task_status(con, actor=actor, list_name=list_name, task_id=task_id,
                        status="completed", user_statement=user_statement, tier=tier)


def task_reopen(con, *, actor: str, list_name: str, task_id: str,
                user_statement: str, tier: str = "amber") -> dict:
    """Reopen a private task on the user's explicit request."""
    return _task_status(con, actor=actor, list_name=list_name, task_id=task_id,
                        status="needsAction", user_statement=user_statement, tier=tier)


def task_create(con, *, actor: str, list_name: str, title: str,
                notes: str | None = None, due: str | None = None,
                tier: str = "amber") -> dict:
    """Add a task to one of the user's lists. `due` is a bare ISO date.

    The list must already exist. For an explicitly requested new list, call
    tasklist_create first; background cycles cannot invent lists.
    """
    svc = google.service("tasks", "v1")
    lid = _tasklist_id(svc, list_name)
    if not lid:
        raise ValueError(f"no Google Tasks list named {list_name!r}")
    body = {"title": title}
    if notes:
        body["notes"] = notes
    if due:
        body["due"] = f"{due[:10]}T00:00:00.000Z"
    task = svc.tasks().insert(tasklist=lid, body=body).execute()
    _log(con, actor, tier, "task.create", list_name,
         f"added task '{title}'" + (f" due {due[:10]}" if due else ""),
         f"gtask:{lid}:{task['id']}")
    # The insert response is authoritative. Store it without another network
    # request that could fail after the write and invite a duplicate retry.
    db.put_fact(con, "gtasks", "list", external_id=lid, title=list_name)
    gtasks.store_task(con, list_id=lid, list_name=list_name, task=task)
    con.commit()
    return task


# --------------------------------------------------------------------------
# Gmail: labels and drafts. No sending.
# --------------------------------------------------------------------------

def gmail_service():
    return google.service("gmail", "v1")


def gmail_label_id(name: str, *, create: bool = False, con=None,
                   actor: str = "herald") -> str | None:
    svc = gmail_service()
    for lb in svc.users().labels().list(userId="me").execute().get("labels", []):
        if lb.get("name") == name:
            return lb["id"]
    if not create:
        return None
    lb = svc.users().labels().create(userId="me", body={
        "name": name, "labelListVisibility": "labelShow",
        "messageListVisibility": "show"}).execute()
    if con is not None:
        _log(con, actor, "amber", "gmail.label.create", name,
             f"created label '{name}'", f"gmail-label:{lb['id']}")
    return lb["id"]


def gmail_label(con, *, actor: str, message_id: str, label: str,
                remove: bool = False, subject: str = "",
                tier: str = "amber") -> dict:
    """Add (or remove) one label on one message. Creates the label if needed."""
    lid = gmail_label_id(label, create=not remove, con=con, actor=actor)
    if not lid:
        raise ValueError(f"no Gmail label named {label!r}")
    body = {"removeLabelIds": [lid]} if remove else {"addLabelIds": [lid]}
    msg = gmail_service().users().messages().modify(userId="me", id=message_id,
                                                    body=body).execute()
    verb = "removed" if remove else "applied"
    _log(con, actor, tier, "gmail.label", label,
         f"{verb} '{label}' on '{subject[:60]}'" if subject else f"{verb} '{label}'",
         f"gmail:{message_id}")
    return msg


def gmail_draft(con, *, actor: str, to: str, subject: str, body: str,
                thread_id: str | None = None, in_reply_to: str | None = None,
                cc: str | None = None, tier: str = "green",
                attachments: list[str] | None = None,
                draft_id: str | None = None) -> dict:
    """Create or replace a Gmail draft. Green: only the user sees it until sent.

    With `draft_id`, replace that draft in place. Callers must preserve any
    desired recipients, threading and attachments in the supplied content.

    `attachments` are local file paths. A draft that carries the file is the
    whole point when the user asked to send one, and without this the only
    way to attach was a raw Gmail call, which the guard blocks.
    """
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subject
    if cc:
        msg["Cc"] = cc
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    mailfmt.set_body(msg, body)
    for path in attachments or []:
        import mimetypes
        from pathlib import Path as _Path
        f = _Path(path)
        ctype, _ = mimetypes.guess_type(f.name)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        msg.add_attachment(f.read_bytes(), maintype=maintype, subtype=subtype,
                           filename=f.name)
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    payload = {"message": {"raw": raw}}
    if thread_id:
        payload["message"]["threadId"] = thread_id
    drafts = gmail_service().users().drafts()
    if draft_id is not None:
        if not isinstance(draft_id, str) or not draft_id.strip():
            raise ValueError("draft_id must be a nonempty string")
        draft = drafts.update(userId="me", id=draft_id, body=payload).execute()
    else:
        draft = drafts.create(userId="me", body=payload).execute()
    verb = "updated draft" if draft_id is not None else "drafted"
    _log(con, actor, tier, "gmail.draft", to,
         f"{verb} '{subject[:60]}' to {to}", f"gmail-draft:{draft['id']}")
    return draft


# --------------------------------------------------------------------------
# Gmail trash, Drive and Docs: logged versions of what conversations do.
#
# Sized from real use, not guessed: across every past session, conversations
# made 12 documents().batchUpdate, 7 files().create, 3 files().update and 3
# documents().create calls through runtime scripts, none of them logged. The
# tools/guard.py hook now blocks those raw calls, so these exist to make the
# logged path the easy one rather than leave a session with nowhere to go.
#
# None of them can share. There is no permissions call anywhere in this file,
# and drive_update accepts a name and content only, because a files().update
# body can also flip sharing-related flags.
#
# The Drive and Docs writes take `account`, for a second authorized Google
# account such as a school one (since 4 Dec 2026). None is the main
# account, so every existing caller is unchanged, and the account is recorded
# on the actions row. A second account holds other people's files far more
# often than the main one does (team folders, shared docs), so there these
# functions also refuse to touch anything that account does not own outright
# or that is shared with anyone: they make and edit private files, and
# putting one where others can see it stays red, outside this module.
# --------------------------------------------------------------------------

def gmail_trash(con, *, actor: str, message_id: str, subject: str = "",
                tier: str = "amber") -> dict:
    """Move one message to Trash. Recoverable, which is why it is amber."""
    msg = gmail_service().users().messages().trash(userId="me", id=message_id).execute()
    _log(con, actor, tier, "gmail.trash", "Trash",
         f"trashed '{subject[:60]}'" if subject else "trashed a message",
         f"gmail:{message_id}")
    return msg


def _account(account: str | None) -> str | None:
    """The account a write will actually reach, so the log row cannot be wrong.

    The credentials helper also honours GOOGLE_AGENT_ACCOUNT for a whole
    script; a caller that set it and passed nothing still writes there.
    None is the main account.
    """
    return account or os.environ.get("GOOGLE_AGENT_ACCOUNT") or None


def _require_private(account: str | None, file_id: str) -> None:
    """On a second account, refuse a file it does not own or that anyone else can see."""
    if account is None:
        return
    meta = drive_service(account).files().get(
        fileId=file_id, fields="name,ownedByMe,shared",
        supportsAllDrives=True).execute()
    if not meta.get("ownedByMe") or meta.get("shared"):
        raise PermissionError(
            f"refusing to write '{meta.get('name', file_id)}' on the {account} account: "
            "gwrite writes only files that account owns and has not shared")


def drive_service(account: str | None = None):
    return google.service("drive", "v3", account=account)


def _media(path: str | None, content: str | bytes | None, mime_type: str | None):
    from googleapiclient.http import MediaFileUpload, MediaInMemoryUpload  # noqa: PLC0415
    if path is not None:
        return MediaFileUpload(path, mimetype=mime_type, resumable=False)
    if content is not None:
        data = content.encode() if isinstance(content, str) else content
        return MediaInMemoryUpload(data, mimetype=mime_type or "text/plain",
                                   resumable=False)
    return None


def drive_folder(con, *, actor: str, name: str, create: bool = True,
                 account: str | None = None) -> str | None:
    """Id of a top-level folder by name, created (and logged) if missing."""
    account = _account(account)
    svc = drive_service(account)
    q = ("mimeType='application/vnd.google-apps.folder' and trashed=false "
         f"and name='{name.replace(chr(39), chr(92) + chr(39))}'")
    if account:
        # Only a folder this account owns: a same-named team folder shared
        # with it would put the new file in front of everyone in it.
        q += " and 'me' in owners"
    found = svc.files().list(q=q, fields="files(id,shared)",
                             pageSize=1).execute().get("files", [])
    if found:
        if account and found[0].get("shared"):
            raise PermissionError(f"refusing to use folder '{name}' on the {account} "
                                  "account: it is shared")
        return found[0]["id"]
    if not create:
        return None
    folder = svc.files().create(
        body={"name": name, "mimeType": "application/vnd.google-apps.folder"},
        fields="id").execute()
    _log(con, actor, "amber", "drive.folder", name, f"created folder '{name}'",
         f"drive:{folder['id']}", account)
    return folder["id"]


def drive_create(con, *, actor: str, name: str, path: str | None = None,
                 content: str | bytes | None = None, mime_type: str | None = None,
                 folder: str | None = None, convert_to: str | None = None,
                 tier: str = "amber", account: str | None = None) -> dict:
    """Upload a file into the user's Drive, private to them.

    `folder` is a top-level folder name, created if missing. Replaces a file of
    the same name in that folder rather than stacking duplicates.

    `convert_to` is a Google mime type, and makes Drive convert the upload into
    a native editable file rather than an attachment the user has to open in
    something else: `application/vnd.google-apps.presentation`, `.document` or
    `.spreadsheet`. Still amber: the file is private to them either way.

    `account` names a second authorized Google account; None is the main one.
    """
    account = _account(account)
    svc = drive_service(account)
    parent = (drive_folder(con, actor=actor, name=folder, account=account)
              if folder else None)
    media = _media(path, content, mime_type)
    if parent:
        q = (f"'{parent}' in parents and trashed=false and "
             f"name='{name.replace(chr(39), chr(92) + chr(39))}'")
        existing = svc.files().list(q=q, fields="files(id)", pageSize=1).execute().get("files", [])
        if existing:
            _require_private(account, existing[0]["id"])
            f = svc.files().update(fileId=existing[0]["id"], media_body=media,
                                   fields="id,name,webViewLink").execute()
            _log(con, actor, tier, "drive.update", folder,
                 f"replaced '{name}'", f"drive:{f['id']}", account)
            return f
    body = {"name": name}
    if convert_to:
        body["mimeType"] = convert_to
    if parent:
        body["parents"] = [parent]
    f = svc.files().create(body=body, media_body=media,
                           fields="id,name,webViewLink").execute()
    _log(con, actor, tier, "drive.create", folder or "My Drive",
         f"uploaded '{name}'", f"drive:{f['id']}", account)
    return f


def drive_update(con, *, actor: str, file_id: str, name: str | None = None,
                 path: str | None = None, content: str | bytes | None = None,
                 mime_type: str | None = None, tier: str = "amber",
                 account: str | None = None) -> dict:
    """Replace a file's content and/or rename it. Nothing else, deliberately."""
    account = _account(account)
    body = {"name": name} if name else {}
    media = _media(path, content, mime_type)
    if not body and media is None:
        raise ValueError("drive_update needs a new name or new content")
    _require_private(account, file_id)
    f = drive_service(account).files().update(fileId=file_id, body=body or None,
                                       media_body=media,
                                       fields="id,name,webViewLink").execute()
    what = " and ".join(x for x in (("renamed" if name else ""),
                                    ("new content" if media is not None else "")) if x)
    _log(con, actor, tier, "drive.update", f.get("name", file_id),
         f"{what}: '{f.get('name', '')}'", f"drive:{file_id}", account)
    return f


def drive_trash(con, *, actor: str, file_id: str, name: str = "",
                tier: str = "amber", account: str | None = None) -> dict:
    """Move a file to Drive's trash. Never files().delete, which is permanent."""
    account = _account(account)
    _require_private(account, file_id)
    f = drive_service(account).files().update(fileId=file_id, body={"trashed": True},
                                       fields="id,name").execute()
    _log(con, actor, tier, "drive.trash", "Trash",
         f"trashed '{name or f.get('name', file_id)}'", f"drive:{file_id}", account)
    return f


def docs_service(account: str | None = None):
    return google.service("docs", "v1", account=account)


def doc_create(con, *, actor: str, title: str, tier: str = "amber",
               account: str | None = None) -> dict:
    """A new, private Google Doc in the root of that account's My Drive."""
    account = _account(account)
    doc = docs_service(account).documents().create(body={"title": title}).execute()
    _log(con, actor, tier, "docs.create", title, f"created doc '{title}'",
         f"gdoc:{doc['documentId']}", account)
    return doc


def doc_batch_update(con, *, actor: str, doc_id: str, requests: list,
                     summary: str, title: str = "", tier: str = "amber",
                     account: str | None = None) -> dict:
    """Apply Docs API requests. `summary` is the one line the digest will show."""
    account = _account(account)
    _require_private(account, doc_id)
    out = docs_service(account).documents().batchUpdate(
        documentId=doc_id, body={"requests": requests}).execute()
    _log(con, actor, tier, "docs.update", title or doc_id, summary[:200],
         f"gdoc:{doc_id}", account)
    return out


def sheets_service():
    return google.service("sheets", "v4")


def sheet_create(con, *, actor: str, title: str, tier: str = "amber") -> dict:
    """A new spreadsheet in the user's Drive, private to them."""
    ss = sheets_service().spreadsheets().create(
        body={"properties": {"title": title}},
        fields="spreadsheetId,spreadsheetUrl,sheets.properties").execute()
    _log(con, actor, tier, "sheets.create", title, f"created sheet '{title}'",
         f"gsheet:{ss['spreadsheetId']}")
    return ss


def sheet_batch_update(con, *, actor: str, sheet_id: str, requests: list,
                       summary: str, title: str = "", tier: str = "amber") -> dict:
    """Apply Sheets API requests: cells, formatting, tables, validation.

    One door for values and structure alike, because updateCells writes values
    as a request, so `values().update` never needs its own. `summary` is the
    one line the digest will show.
    """
    out = sheets_service().spreadsheets().batchUpdate(
        spreadsheetId=sheet_id, body={"requests": requests}).execute()
    _log(con, actor, tier, "sheets.update", title or sheet_id, summary[:200],
         f"gsheet:{sheet_id}")
    return out


# --------------------------------------------------------------------------
# Contacts
#
# Found by the audit's own scanner rather than by anyone looking: a personal
# tool that fills in addresses people have texted the user wrote straight to
# Google Contacts with people().updateContact(), and had since the day it was
# written. The old check.py regex did not know the People API existed, so it
# was invisible. Amber, because only the user sees their own contacts.
# --------------------------------------------------------------------------

def contact_set_address(con, *, actor: str, resource_name: str, etag: str,
                        formatted: str, display: str = "",
                        tier: str = "amber") -> dict:
    """Put a home address on one existing contact. Never creates a contact.

    `etag` is the one read alongside the contact, so an entry the user edited
    in between is rejected by the API rather than silently overwritten.
    """
    person = google.service("people", "v1").people().updateContact(
        resourceName=resource_name, updatePersonFields="addresses",
        body={"etag": etag,
              "addresses": [{"formattedValue": formatted, "type": "home"}]},
    ).execute()
    who = display or resource_name
    _log(con, actor, tier, "contacts.update", who,
         f"added a home address to '{who}'", f"contact:{resource_name}")
    return person

# --------------------------------------------------------------------------
# Small shared helpers for syncs
# --------------------------------------------------------------------------

def norm_title(t: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (t or "").lower())[:36]


def same_start(a: str | None, b: str | None) -> bool:
    """Compare two starts that may be a date or a datetime.

    An all-day event reads back as "2026-08-31" while a source may carry
    "2026-08-31T00:00:00-04:00"; comparing raw fails and the event gets
    duplicated on every run instead of adopted.
    """
    a, b = (a or ""), (b or "")
    if not a or not b:
        return False
    if len(a) == 10 or len(b) == 10:
        return a[:10] == b[:10]
    return a[:16] == b[:16]


# --------------------------------------------------------------------------
# Private sessions write nothing. Every write in this module takes `actor`,
# because every write is logged under one, so that parameter is what marks a
# function as a write. Wrapping by that rule, here at the bottom, covers a
# function added later without anyone having to remember this exists. The
# refusal comes before the Google call: the actions row a private session
# could not write is not what stops it.
# --------------------------------------------------------------------------

def _refusing_in_private(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        private.refuse(f"gwrite.{fn.__name__}")
        return fn(*args, **kwargs)
    return wrapper


for _name, _fn in list(globals().items()):
    if inspect.isfunction(_fn) and _fn.__module__ == __name__ \
            and "actor" in inspect.signature(_fn).parameters:
        globals()[_name] = _refusing_in_private(_fn)
