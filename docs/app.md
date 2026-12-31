# The app surface

The Herald app for iPhone and Mac talks to Herald through the `app` surface
(`lib/herald/surfaces/app/`). The surfaces daemon (`herald-telegram.service`,
which keeps its name) serves the app's API over HTTPS on a tailnet address,
keeps conversations in `native.db`, streams changes to the apps, and alerts
the phone through Apple Push Notification service. The conversation core is
the same one Telegram uses (see `surfaces.md`), so every command, picker,
approval, question, quiz, private session, limit choice and recovery works
the same way in the app.

The Mac app is at https://herald.benmross.com/#apps and its source, with the
iPhone app's, at https://github.com/benmross/herald-app. The iPhone app has no
public download yet. Everything on this page is the server side, which every
install has.

## Layout

| File | What it does |
|---|---|
| `__init__.py` | `AppSurface`: the Surface interface, keys, the control socket, the daemon's threads |
| `server.py` | The App API: device authorization, endpoints, the event stream, file downloads |
| `store.py` | `native.db`: threads, messages, files, the event sequence, turn events, notification rules |
| `apns.py` | Phone alerts |
| `relay.py` | Sealing alerts for the public app and handing them to a push relay |
| `importer.py` | The one-time (and idempotent) import of Telegram history |
| `pairing.py` | Device pins, one-time pairing codes and the device list (chat.db) |
| `admin.py` | `herald app setup`, `pair`, `devices` and `forget` |

## Settings

Everything specific to an install is configuration. Nothing about one
person's devices, addresses or developer account is in the program.

```json
"surfaces": {
  "enabled": ["app"],
  "primary": "app",
  "app": {
    "host": "100.64.0.10",
    "port": 8471,
    "devices": {"100.64.0.21": "phone", "100.64.0.22": "mac"},
    "cert_name": "server.example-tailnet.ts.net",
    "apns": {"team": "TEAMID1234", "bundle": "com.example.herald", "host": "sandbox"}
  }
}
```

- `host`: the tailnet address the API listens on. Required.
- `port`: default 8471.
- `devices`: optional. Each device's tailnet address and its name (`phone`,
  `mac`). When set, connections from any other address are dropped before
  TLS and each listed address pins the first token it presents. When empty
  (the default), any tailnet address may connect, and a device pairs with a
  one-time code. See Pairing a device.
- `tls`: default true. False is accepted only with a loopback `host`, for
  testing.
- `tls_cert`, `tls_key`: default `$HERALD_HOME/run/apple-chat/server.crt` and
  `server.key`.
- `cert_name`: the machine's tailnet name. When set, the certificate is
  renewed daily with `tailscale cert`.
- `data_dir`: default `~/.local/share/herald/apple-chat`. Holds `native.db`,
  `native-files/`, `chat.db` (device pins) and `control.sock`.
- `chat_id`: the chat a new store adopts. Default: `telegram.chat_id` from
  secrets if Telegram was ever set up, else `app`. Read once; see Keys.
- `import_history`: default true. Imports Telegram history on each start
  (idempotent).
- `apns`: `team` and `bundle` of the app, and `host` (`sandbox` for
  development builds and TestFlight builds signed for development,
  `production` for App Store and TestFlight distribution builds).

The APNs signing key is the secret `apple.apns`, an object with `id` (the key
id) and `key` (the `.p8` contents). Store it without pasting it in a chat:

```
herald secret request apple.apns --why 'phone alerts from the Herald app'
```

It is read when an alert is sent and is never logged. Both settings are for an
app you build and sign yourself. The public app needs neither: see Alerts for
the public app. With neither the key nor a relay, the app still works; the
phone just gets no alerts.

## TLS and the firewall

The app pins nothing but expects a valid certificate for the machine's tailnet
name:

```
tailscale cert --cert-file ~/.herald/run/apple-chat/server.crt \
  --key-file ~/.herald/run/apple-chat/server.key <machine>.<tailnet>.ts.net
```

`herald app setup` runs this for you. The API listens only on the tailnet
address, never on a public interface. Three checks stand between a
connection and a conversation: the source address must be a tailnet address
(or one listed in `devices`, when that is set), the device token must match a
pinned digest, and a request carrying an `Origin` header (a browser) is
refused. Keep the port closed on every other interface; with a host firewall,
allow it only on `tailscale0` (with ufw, `herald root run --why '...' -- ufw
allow in on tailscale0 to any port 8471 proto tcp`). The data directory's
`chat.db` and the TLS directory are always secret paths, even when an
install's own `safety.secret_paths` replaces the shipped list, so a session
cannot read or rewrite device pins.

## Pairing a device

A device presents a token: the app generates a 64-character hex token, keeps
it in the Keychain, and sends it as `Authorization: Bearer` on every request.
Only its SHA-256 is kept, in `chat.db` (table `devices`). There are two ways
to pin one:

- **A one-time code** (any install). `herald app pair --name phone` prints an
  eight-character code, valid ten minutes and usable once, with a
  `herald://pair?url=<https base>&code=<code>` link (drawn as a QR code when
  `segno`, `qrcode` or `qrencode` is installed). The app sends the code with
  its token to `POST /v1/pair`. Codes are stored hashed. Five wrong codes in
  ten minutes lock pairing for ten minutes.
- **By address** (an install with `surfaces.app.devices`). The first token a
  listed address presents is pinned under that address's name; a different
  token from it is refused from then on.

`herald app devices` lists paired devices; `herald app forget <name>` removes
one with its push token and relay entry, so a reinstalled app can pair again.

The phone registers for alerts with `POST /v1/push-token`; every registered
device is alerted.

While someone uses Herald on a Mac, the phone's alerts wait (`attention.py`).
The Mac app sends `POST /v1/active` `{front, thread}` every 25 seconds and on a
change: `front` (Herald is the app in use) holds every alert, and `thread` (the
conversation on screen, or null) holds that one even with another app in front.
A held alert is dropped when its message is read, and sent about a minute after
the Mac is left if it is still unread. The app stops reporting after three
minutes without input, when the screen locks or sleeps, or with the setting off.

Reading on one device clears the other. The phone gets a silent push, which iOS
delivers only a few times an hour and not at all to an app that was swiped away,
so every alert also carries `read` (thread to last read message) and `resolved`
(answered requests), and the app's notification extension removes what they
cover.

## The API

Exactly the API the Native gateway served (the app repository's
`docs/NATIVE.md`), so app 3.0 needs no change: `GET /v1/bootstrap`,
`/v1/messages`, `/v1/stream` (Server-Sent Events, `resync` when a client is too
far behind), `POST /v1/send`, `/v1/upload`, `GET /v1/file/<id>` (with ranges),
`POST /v1/tap`, `/v1/topics`, `PATCH /v1/topics/<thread>`, `POST /v1/read`,
`/v1/location`, `GET /v1/tools`, `/v1/search`, `GET|PATCH /v1/settings`,
`POST /v1/push-token`. Thread 0 is General.

New:

- `GET /v1/events?thread=&turn=&since=` lists a conversation's turn events
  (oldest first), each `{seq, thread, turn, event, data, at}`.
- `GET /v1/events?thread=&page=1&turns=N[&before=SEQ]` returns
  `{events, older}`: the newest N whole turns before `before` (or the newest
  of all), oldest first, and whether earlier events remain. A device with no
  cached history renders this first and pages back with `before`.
- `GET /v1/builds` lists development builds on the over-the-air install page
  (`ios.ota_dir`, served at `ios.ota_url`), newest first, each with
  `{name, bundle, version, built, size, install}` where `install` is the
  itms-services link the app opens to install it.
- Alert pushes carry `content-available` so the app can catch up in the
  background before the alert is opened.
- Tool `input` and `output` text longer than 16,000 characters reaches
  clients cut, with a note of how much was left out; the database keeps it whole.
- The stream carries each turn event as
  `{"type": "turn_event", "thread", "turn", "event", "data", "at"}`, where
  `event` is one of the types in `lib/herald/surfaces/model.py` (`EVENTS`):
  `turn.started`, `text`, `tool.started`, `tool.finished`, `thinking`,
  `agent.started`, `agent.finished`, `input.received`, `input.steered`,
  `request`, `request.resolved`, `notice`, `turn.ended`, `files`, `todos`.
  Clients that do not know `turn_event` ignore it. Turn events are kept for
  `telegram.log_days`.

Messages keep their kinds (`reply`, `interim`, `progress`, `request`,
`notice`, `system`) and turn ids. A steered message is not acknowledged with a
reply here: the core reports it as an `input.steered` event instead.

## Notifications

Per kind, a global default (reply, request and notice on; interim, progress
and system off), and per conversation a mode: `default`, `all`, `replies`,
`requests`, `none`. Edits never notify, except a progress card that becomes a
request. A turn whose answer went out only as narration notifies at its end
with its last narration. A private conversation's alert says only "New
message".

On iPhone, set `surfaces.app.apns.interim` to true to include mid-turn
messages in the phone defaults. Explicit notification settings and topic
modes take precedence. Progress, mid-turn messages and replies share a
collapse identifier per topic. The first update of a turn and its answer
request sound. Updates in between are passive. Requests, notices and
command responses each keep their own identifier.

The phone removes delivered alerts through the last message read in each
topic. A request stays until resolved. The server batches read receipts
from computers and request resolutions into background pushes. iOS may
delay or drop these, so the phone also checks read positions on reconnect.

## Alerts for the public app

Apple accepts an app's alerts only from whoever holds that app's signing key,
which the public app's publisher cannot hand out. The public app therefore
registers with a push relay that has the key, and your Herald sends its alerts
there, sealed so the relay cannot read them. There is nothing to set up. The
relay's code, what it can see and its limits are in
[`relay/`](../relay/README.md).

The app makes a random key, registers with the relay, and adds the result to
`POST /v1/push-token`:

```json
{"token": "<push token>",
 "relay": {"url": "https://relay.example.com", "handle": "...", "secret": "...", "key": "<base64url, 32 bytes>"}}
```

- The entry is kept in `chat.db` with the device pins, where sessions cannot
  read it. A body without `relay` puts the device back to direct alerts, and
  `herald app forget` removes the entry.
- The sealed text is the payload a direct alert would carry, padded to 512,
  1024 or 2048 bytes. A longer one has its text shortened. The relay sends "Herald:
  New message" with the box attached, and the app's notification extension
  replaces those words. If you see them on the phone, the app could not open
  the box; opening the app registers it again.
- The relay's address must be https on a public host name. Herald checks what
  the name resolves to at every send, connects to that address, and does not
  follow redirects.
- An alert that fails is not retried; the message is already in the app. After
  429 or 503 Herald sends that phone nothing until the time the relay gave.
  After 410 the registration is dead, so Herald drops the entry and the push
  token, and the phone gets no alerts until the app is opened again.

Failures are in the surfaces daemon's log as `app: relayed notification
unavailable` with the error's type, never with the entry or the text.

## Private conversations

A private conversation is unrecorded on this surface too. Its messages,
files and turn events are held in the daemon's memory only and dropped when
`/private off` ends it or the daemon restarts (the core forgets private
sessions then, and the store follows). A send into a private conversation
from another process goes through the control socket for that reason, and
is refused if the daemon is not running.

## Keys

A conversation is `Address("app", chat, thread)` and its key is
`"<chat>:<thread or main>"`, which is what the core stores sessions, topic
choices, turn journals and approval waits under.

The first time the store is opened it records its chat in `native.db`'s
`meta` table and keeps it. If Telegram was set up, that is the Telegram forum's
chat id, so the app's thread N has exactly the key its Telegram topic had
(`"-100…:N"`, General `"-100…:main"`). Every session, model choice, pending
continuation and saved conversation of that topic continues in the app
without a migration. The surface marks such keys as adopted (`owns`), so if
Telegram and the app are both enabled, these keys resolve to the app. Both
can run at once: each answers what is sent on it, a topic's session is shared
under its one key, and anything raised by key from a turn's own process (a
question, an approval, `herald notify` into the topic) shows in the app. Use
one of them per topic while both run.

An install that never used Telegram gets the chat `app` and keys `app:N` and
`app:main`.

Message ids continue above every id Telegram issued in the chat. Imported
Telegram messages keep their real ids, and the core files a turn's messages
for reply-to-resume under the chat id (`scope`), so replying in the app to an
imported message resumes the session that wrote it.

## Other processes

A cycle, `herald notify` or `herald ask` runs in its own process and sends
through its own `AppSurface`. While the daemon runs, those sends go to its
control socket (`control.sock`, mode 0600), which returns the message's id
at once and streams and pushes it like any other. When the daemon is down,
the sender writes to `native.db` directly and leaves an `announce` row; the
daemon streams and pushes those when it starts. Ids are allocated by one
atomic statement, so the two never collide.

## History

On each start the daemon imports what Telegram holds and the store does not
yet: `telegram_log` rows of the forum (with their final edits, deletions and
topic renames), and before the log began, the user text and final answers of
recorded Telegram engine sessions. Private rows and every session whose tool
calls touched CMSC132 files are never imported. The old app's own `chat.db`
conversations are imported read-only. Imported history is plain messages; its
turn structure was never recorded.

## Moving from the Native gateway

The gateway (`herald-apple.service` in the app repository) and this surface
use the same `native.db` and `chat.db`, so the cutover keeps every thread,
message, file, device pin, push token and notification setting.

1. Set the app surface's settings (`surfaces.app.host`, `devices`,
   `cert_name`, `apns`) with `herald config set`.
2. Stop and disable the gateway: `systemctl --user disable --now herald-apple.service`.
3. Unset the gateway setting: `herald config set telegram.api_base null`.
4. Make the app the surface: `herald config set surfaces.enabled '["app"]'`
   and `herald config set surfaces.primary app`.
5. `herald restart` (it runs `herald check` first).

The Telegram bot stays set up. With Telegram disabled, its lifeline answers
anything sent there with where Herald is, and `/telegram` switches back.

## Switching to the app

For an install that uses Telegram today. Telegram keeps working throughout;
nothing changes for it until the last, optional step.

1. Get the iPhone or Mac app (see the top of this page).
2. `herald app setup`. It finds this machine's Tailscale address and name,
   fetches the certificate with `tailscale cert`, writes `surfaces.app`,
   enables the app beside Telegram, explains the firewall step, and prints a
   pairing code. If `tailscale cert` is refused, it says what to do: make
   this user Tailscale's operator through `herald root run`, or turn on
   MagicDNS and HTTPS certificates in the Tailscale admin console. Then run it
   again.
3. `herald restart herald-telegram.service` (it runs `herald check` first;
   from inside a conversation turn, add `--defer`).
4. In the app, pair with the code or scan the QR code. A new code:
   `herald app pair`.
5. When the app is where you want digests, alerts, questions and approvals:
   `herald surfaces primary app`, then restart as in step 3.
6. Optional: `herald surfaces disable telegram`. Its lifeline then points
   anyone writing to the bot at the app, and `/telegram` there switches back.

`herald surfaces status` shows what is enabled, which surface is primary and
why a surface cannot start. Its commands refuse an order that would break
delivery: a surface that cannot start yet is not enabled, the primary cannot
be disabled, and a surface must be enabled before it becomes primary.

Conversations continue across the switch. The app adopts the Telegram
forum's chat id, so each topic's session, model choice and saved
conversations carry on in the app (see Keys), and Telegram's history is
imported.

## Keeping Telegram

Nothing requires the app. An install updating from v0.6.0 keeps
`surfaces.enabled ["telegram"]` (the default), Telegram stays primary, its
topics keep their keys and sessions, and replies v0.6.0 had queued are moved
to the surface outbox and delivered (migration 0015, which `herald update`
runs and the surfaces daemon also applies on start). Running both is fine:
with the app enabled beside Telegram, unprompted messages go to the primary
only, and each conversation lives on one surface (with an adopted chat id,
the app's).

To go back from the app: `herald surfaces enable telegram`, `herald surfaces
primary telegram`, optionally `herald surfaces disable app`, and restart. Or
send `/telegram` to the bot while Telegram is disabled.

Rollback: `herald config set surfaces.enabled '["telegram"]'`,
`herald config set surfaces.primary telegram`, `herald restart`. Messages
sent in the app stay in `native.db` for the next switch.

Root approvals are unaffected: `herald-rootd` keeps its own Telegram bot,
which goes back to Telegram itself once `telegram.api_base` is unset. Its
threads from the gateway era stay in the app, read-only.

## Additions for the timeline client (11 December 2026)

Designed in the app repository's `docs/UX.md`. All endpoints keep the existing
auth (except `POST /v1/pair`, which has none); old clients ignore what they do
not use. Built on 11 December 2026; "Changes while building the server" at
the end lists where the server differs from the first version of this
section.

### Pairing any install

An address allowlist (`devices`) only fits one person's tailnet. A device can
also pair with a one-time code, so other installs need no IP configuration:

- `herald app pair [--name phone]` prints a code (eight characters,
  valid ten minutes, single use) and a `herald://pair?url=<https base>&code=<code>`
  link (also as a QR code in the terminal).
- `POST /v1/pair` {code, name, token} with no Authorization header: a valid
  code pins the token's digest under a new device name and returns
  {device, bootstrap}. Wrong or expired codes get 403; five failures in ten
  minutes lock pairing for ten minutes.
- When `devices` is empty, any tailnet address may pair with a code; when it is
  set, listed addresses still pair by first token as before.
- `herald app devices` lists paired devices; `herald app forget <name>` removes one.

```
POST /v1/pair  {"code": "K7MQ-2WXA", "name": "phone", "token": "<64 hex>"}
200 {"device": "phone", "bootstrap": {...same as GET /v1/bootstrap...}}
403 {"error": "that code is wrong, used or expired"}
400 {"error": "the device token must be 64 lowercase hex characters"}
429 {"error": "pairing is locked after too many wrong codes", "retry_after": 412}
```

The code is matched without regard to case, spaces or dashes. A name already
taken gets a suffix (`phone-2`). A token paired by code is accepted from any
address the server admits.

### Session context

`GET /v1/context?thread=` returns what the context panel shows:
{engine, model, effort, account, session: {id, started, turns},
context: {tokens, window}, cwd, machine, branch, running: {turn, started, step}|null,
requests: [pending request cards], outputs: [{path, action, turn, at, file_id?}],
todos: [{text, state}], agents: [{id, description, state}], private}.
`GET /v1/usage` returns subscription limits as structured data
{engines: [{engine, account, windows: [{name, used_pct, resets_at}]}]}.

```
GET /v1/context?thread=1042
{"engine": "claude", "model": "opus", "effort": "high", "effort_label": "high",
 "account": null,
 "session": {"id": "6f1c...", "started": 1765450000.0, "turns": 12},
 "context": {"tokens": 84211, "window": 200000},
 "cwd": "/home/user/herald", "machine": "server", "branch": "main",
 "running": {"turn": "a1b2c3d4e5f60718", "started": 1765465000.2, "step": 6},
 "private": false,
 "requests": [{"message": 5120, "kind": "approval", "prompt": "Send it?",
               "options": [{"text": "Yes, do it", "data": "approve:31"}, {"text": "No", "data": "deny:31"}],
               "turn": null, "at": 1765465010.0}],
 "outputs": [{"path": "/home/user/notes.md", "action": "edited", "turn": "a1b2...", "at": 1765465004.1},
             {"path": "/tmp/report.pdf", "action": "sent", "turn": null, "at": 1765465020.5, "file_id": "N..."}],
 "todos": [{"text": "Read the syllabus", "state": "completed"}, {"text": "Add the dates", "state": "in_progress"}],
 "agents": [{"id": "toolu_01...", "description": "Search the mail", "state": "running"}],
 "queued": [{"id": 3, "thread": 1042, "text": "and the quiz?", "at": 1765465030.0}]}
```

- `effort` is the level the next turn uses (null when the engine decides);
  `effort_label` is how /context words it ("Default (high)").
- `account` is the subscription account's alias or address when account
  routing is on, else null. `session.started` is null for a session older
  than this server that has no recorded run.
- `topic_files`: the notes linked to the topic, {files: [{path, words, bytes,
  changed, forced, missing}], words, warn_words, max_words, warning}.
  `GET /v1/topic-files` returns {available: [{path, title, words, changed, sections: [{name, words}]}]}, the
  notes that can be linked, whole or as `path#section name`. `POST /v1/topic-files` {thread, action: link|unlink,
  path, force?} returns the new `topic_files`. Over the size limit nothing is linked
  and the answer has `too_large`, the reason; send it again with `force: true`.
- `requests`: questions, approvals and choices still showing buttons.
  `todos`: the running turn's plan, else the latest one recorded. `agents`:
  the running turn's subagents, else those of the latest turn that had any.
  `worker_sessions` groups managed agent IDs that share a saved session,
  oldest run first. Single runs and private conversations contribute no groups.
  `outputs`: up to 200, oldest first.

```
GET /v1/usage            (?cached=1: saved readings only, no CLI call)
{"engines": [
  {"engine": "claude", "account": "work", "current": true, "sampled_at": 1765464900.0,
   "windows": [{"name": "5-hour", "used_pct": 38.0, "resets_at": 1765472400.0},
               {"name": "Weekly", "used_pct": 61.0, "resets_at": 1765800000.0}]},
  {"engine": "codex", "account": null, "sampled_at": 1765464000.0, "stale": false,
   "windows": [{"name": "codex 5h", "used_pct": 12.0, "resets_at": 1765470000}]},
  {"engine": "kiro", "account": null, "sampled_at": null, "stale": false, "windows": [],
   "error": "no usage reading available"}]}
```

Entries are per engine, or per account where account routing is on. A
reading older than five minutes is refreshed through the engine's CLI first,
as /usage does; `stale` says the reading is older than `usage.max_age_minutes`
or a window has already reset; `error` says why there are no windows. Kiro's
monthly window also has `credits_used` and `credits_total`.

### Session controls (no chat messages)

`POST /v1/session` {thread, model?, effort?, account?, engine?, new?: bool,
resume?: session_id} applies the same changes as /model, /effort, /account,
/claude, /codex, /new and /resume, and answers {context}. The change is
recorded as a `notice` turn event (rendered as a divider), not a message.
`GET /v1/models` lists {engine, models: [{id, label, efforts}]}.

```
POST /v1/session {"thread": 1042, "model": "sonnet", "effort": "high"}
200 {"context": {...as GET /v1/context...}}
200 {"context": {...}, "pending": true}       a turn is running: applied when it ends
400 {"error": "nothing to change"}            or "engine", "resume: not a saved conversation of this topic"
404 {"error": "not found"}                    no such thread

GET /v1/models
{"engines": [{"engine": "claude", "default": "opus",
              "models": [{"id": "opus", "label": "Opus", "efforts": ["low", "medium", "high", "max"],
                          "default_effort": "high"}, ...]}],
 "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"],
 "errors": []}
```

- Changes apply in this order: new or resume, engine and model, effort,
  account. A model without an engine means the conversation's current engine.
  A model from `/v1/models` goes through the /models selection (which also
  records its thinking levels); any other goes through /claude, /codex or
  /kiro with that model.
- Each change emits `notice` {kind, text} with kind `session` (new),
  `resume`, `model` (engine, model, effort) or `account`, and its text is
  what the typed command would have replied. A refusal (for example /account
  in a private conversation) is a notice too.
- While a turn runs in the conversation the change waits for it, exactly as
  a typed command does; the answer is immediate with `pending: true` and the
  current context, and the notices arrive when it applies.
- Typed commands in the app, and every command on Telegram, still reply with
  messages.

### Inbox

The inbox is the Updates conversation as clients show it. Every message
Herald posts there outside a turn is an item: digests, alerts, opportunity
pushes, obligation cards, and files, questions and approvals no conversation
asked for. Clients that support it leave that conversation out of their list
and open its notifications in the inbox.

- `GET /v1/inbox?before=&limit=` → {items: [{id, kind: notice|request|file,
  title, markdown, buttons?, files?, at, state: new|seen|done, thread?,
  message_id?}]}, newest first by `at`. `before` is the id of the last item held.
- `PATCH /v1/inbox/<id>` {state}. Seen or done also marks the message behind
  it read, which clears its notification on the other device.
- Stream event `{"type": "inbox", item}` on new or changed items.
- Inbox items still live in the Updates topic for clients that do not know
  the inbox.

```
GET /v1/inbox?limit=2
{"items": [
  {"id": 41, "kind": "request", "title": "Send the email to the landlord?",
   "markdown": "Send the email to the landlord?", "at": 1765465010.0, "state": "new",
   "buttons": [[{"text": "Yes, do it", "data": "approve:31"}, {"text": "No", "data": "deny:31"}]],
   "thread": 9, "message_id": 5120},
  {"id": 40, "kind": "file", "title": "report.pdf", "markdown": "Weekly report", "at": 1765464000.0,
   "state": "seen", "files": [{"file_id": "N...", "name": "report.pdf", "mime": "application/pdf",
                               "size": 18233, "kind": "document"}], "thread": 9, "message_id": 5101}],
 "needs_you": 1}

PATCH /v1/inbox/40 {"state": "done"}   → {"item": {...}}     400 for another state, 404 for no such item
```

- `before` is an item id; `limit` defaults to 50 (at most 200). `needs_you`
  counts requests not yet done.
- A request item follows its message: tapping it (`POST /v1/tap` with its
  `message_id` and a button's `data`) or answering it any other way removes
  its buttons and makes the item `done`. Its markdown follows edits too (an
  approval's outcome is appended there).
- Items come from `surfaces.deliver` (everything `herald notify`, digests and
  alerts send), unprompted files, and every question and approval wherever it
  was asked. A conversation's own replies, pickers and quizzes are not items;
  nor is anything in a private conversation.

### Sending during a turn

`POST /v1/send` takes `queue: true` to hold the message until the running
turn ends (then it is sent as usual); queued messages are listed in
`/v1/context` as `queued` and removable with `DELETE /v1/queue/<id>`.
Unqueued messages sent during a turn steer it, reported by `input.received`
and `input.steered` {message_id, step} events.

```
POST /v1/send {"thread": 1042, "text": "and the quiz?", "queue": true}
200 {"queued": {"id": 3, "thread": 1042, "text": "and the quiz?", "at": 1765465030.0}}
    (with reply_to and files when given; nothing running: the usual {"message", "messages"})
DELETE /v1/queue/3   → {"ok": true, "removed": {...the item...}}   404 when already sent or removed
stream {"type": "queue", "thread": 1042, "queued": [...the conversation's queue...]}
```

When the turn ends, each queued message is sent as its own message, oldest
first, and appears in the stream as any message does. Files are claimed when
queued, so an upload does not expire while it waits. A private
conversation's queue is held in memory only.

### Turn shape

The client groups each turn's events by `turn`: text segments (merged by
segment id), tool calls (by id, nested under an agent when `parent` is set),
thinking, agents, requests, and `turn.ended` {state, answer segment, usage,
context, ms}. Messages with kind `progress` and `interim` are hidden when a
turn has events; turns from before events existed render from messages.

The data of each event is listed in `lib/herald/surfaces/model.py`
(`EVENTS`). In particular:

- `text` {segment, markdown, interim, agent?}: a segment is sent as soon as
  its text arrives and again, under the same number, when it turns out to be
  the answer (`interim` false) or grows into a reply given before background
  work finished. Replace by segment.
- `tool.started` {id, agent, parent, name?, summary?, input?, can_background?} and
  `tool.finished` {id, agent, parent, name?, state, ms?, output?}: a call's
  one-line summary arrives first, then its full input, then its output, all
  under the call's id; `parent` (and `agent`, the same value) is the id of the
  subagent that made it, or null.
  When `can_background` is true, show Background until the call finishes.
  Send `POST /v1/background` with the numeric `thread`, the event's `turn`
  and the call ID as `tool`. Only a live Claude Bash call can accept this
  request. A true `backgrounded` means Claude confirmed the switch. If the
  reply is false or times out, check the timeline before retrying.
  A message sent during a Claude turn does this by itself for a command that
  has run five seconds, or reaches five while the message is unread. Calls of
  the same step queued behind it are not run: they finish with `state` `held`,
  and the model makes them again when the command is done, if they are still
  wanted. Show `held` as waiting, not as failed.
- `agent.thinking` {id, seconds?, text?}: a managed worker's thinking. `id` is
  the worker. A worker's `text`, `tool.started` and `tool.finished` events carry
  the same data as the conversation's own, with outputs cut at 16,000 characters.
- `input.received` {message, message_id, step} and `input.steered`
  {message, message_id, step, after}: `message` is every id the input
  merged, `message_id` the first.
- `files` {path, action: created|edited|sent, file_id?, name?, agent?}: from
  Write/Edit calls, Codex file changes, and files sent into the conversation
  (`file_id` downloads with `GET /v1/file/<id>`).
- `todos` {items: [{text, state: pending|in_progress|completed}], agent?}:
  Claude's TodoWrite and Codex's plan updates.
- `turn.ended` {state, answer: [message ids], segment, ms, usage: {cost_usd,
  input_tokens, output_tokens, cache_read, cache_write, credits?}, context:
  {tokens, window}, model, cost_usd, context_tokens, context_window, error?}.

### Brief events

`brief=1` on `GET /v1/events` and `/v1/stream` cuts every string in a tool
call's `input` and `output` to 1,500 characters and adds `more: true` to an event
that lost some. `GET /v1/tool?thread=&turn=&tool=` answers that call's whole
`{input, output}`, for when it is opened. Without the parameter nothing changes.

### Images a model viewed

`GET /v1/viewed?thread=&turn=&tool=` answers `{files: [...]}`, the images that
step looked at, each a file whose `file_id` works with `GET /v1/file/<id>`. They
are read from the engine's own transcript, as scaled for the model; nothing is
copied. `viewed.py` keeps an index (`viewed.db`, about 0.4 KB a step) and
updates it every 15 minutes and when a newer step is opened. Claude's Read and
Codex's image view are covered. A Codex script that views several files may
return the whole set for each when they cannot be told apart. Private
conversations and credential paths return nothing.

### Changes while building the server

- `POST /v1/pair`: 400 for a malformed token or name and 429 {retry_after}
  while locked; a taken name gets a suffix; codes ignore case, spaces and
  dashes.
- `/v1/context` also has `effort_label` and `queued`; `requests` entries are
  {message, kind, prompt, options, turn, at}.
- `/v1/usage` entries also have `sampled_at`, `stale` (single-account
  engines), `current` (Claude accounts) and `error`; `?cached=1` avoids a CLI
  call.
- `/v1/models` is {engines: [{engine, default, models: [{id, label, efforts,
  default_effort}]}], efforts, errors}.
- `POST /v1/session` answers `pending: true` while a turn runs (the change
  applies when it ends, as a typed command would).
- `/v1/inbox` also returns `needs_you`; `PATCH` answers {item}.
- A queued send answers {queued: item}; `DELETE /v1/queue/<id>` answers {ok,
  removed}; the stream has `{"type": "queue", thread, queued}`.
- `input.received` and `input.steered` keep `message` (all ids) beside
  `message_id`; `turn.ended` keeps `answer`, `context_tokens` and
  `context_window` beside `segment`, `usage` and `context`.
