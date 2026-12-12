# The app surface

The Herald app for iPhone and Mac talks to Herald through the `app` surface
(`lib/herald/surfaces/app/`). The surfaces daemon (`herald-telegram.service`,
which keeps its name) serves the app's API over HTTPS on a tailnet address,
keeps conversations in `native.db`, streams changes to the apps, and alerts
the phone through Apple Push Notification service. The conversation core is
the same one Telegram uses (see `surfaces.md`), so every command, picker,
approval, question, quiz, private session, limit choice and recovery works
the same way in the app.

## Layout

| File | What it does |
|---|---|
| `__init__.py` | `AppSurface`: the Surface interface, keys, the control socket, the daemon's threads |
| `server.py` | The App API: device authorization, endpoints, the event stream, file downloads |
| `store.py` | `native.db`: threads, messages, files, the event sequence, turn events, notification rules |
| `apns.py` | Phone alerts |
| `importer.py` | The one-time (and idempotent) import of Telegram history |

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
- `devices`: each paired device's tailnet address and its name (`phone`,
  `mac`). Connections from any other address are dropped before TLS.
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

It is read when an alert is sent and is never logged. Without it, the app
still works; the phone just gets no alerts.

## TLS and the firewall

The app pins nothing but expects a valid certificate for the machine's tailnet
name:

```
tailscale cert --cert-file ~/.herald/run/apple-chat/server.crt \
  --key-file ~/.herald/run/apple-chat/server.key <machine>.<tailnet>.ts.net
```

The API listens only on the tailnet address, never on a public interface.
Three checks stand between a connection and a conversation: the source
address must be in `devices`, the device token must match the digest pinned
for that device, and a request carrying an `Origin` header (a browser) is
refused. Keep the port closed on every other interface; with a host firewall,
allow it only on `tailscale0`. Add the data directory's `chat.db` to
`safety.secret_paths` so a session cannot read or rewrite device pins.

## Pairing a device

A device pairs by presenting its token: the app generates a 64-character hex
token, keeps it in the Keychain, and sends it as `Authorization: Bearer` on
every request. The first token a listed address presents is pinned (its
SHA-256 in `chat.db`, table `devices`); a different token from that address is
refused from then on. To pair again (a reinstalled app), delete that device's
row while the daemon is stopped:

```
sqlite3 ~/.local/share/herald/apple-chat/chat.db "DELETE FROM devices WHERE name='phone'"
```

The phone registers for alerts with `POST /v1/push-token`.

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
Telegram and the app are both enabled, these keys resolve to the app. Running
both against the same forum is not useful; keep one of them enabled.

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

Rollback: `herald config set surfaces.enabled '["telegram"]'`,
`herald config set surfaces.primary telegram`, `herald restart`. Messages
sent in the app stay in `native.db` for the next switch.

Root approvals are unaffected: `herald-rootd` keeps its own Telegram bot,
which goes back to Telegram itself once `telegram.api_base` is unset. Its
threads from the gateway era stay in the app, read-only.

## Additions for the timeline client (11 December 2026)

Designed in the app repository's `docs/UX.md`. All endpoints keep the existing
auth; old clients ignore what they do not use.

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

### Session context

`GET /v1/context?thread=` returns what the context panel shows:
{engine, model, effort, account, session: {id, started, turns},
context: {tokens, window}, cwd, machine, branch, running: {turn, started, step}|null,
requests: [pending request cards], outputs: [{path, action, turn, at, file_id?}],
todos: [{text, state}], agents: [{id, description, state}], private}.
`GET /v1/usage` returns subscription limits as structured data
{engines: [{engine, account, windows: [{name, used_pct, resets_at}]}]}.

### Session controls (no chat messages)

`POST /v1/session` {thread, model?, effort?, account?, engine?, new?: bool,
resume?: session_id} applies the same changes as /model, /effort, /account,
/claude, /codex, /new and /resume, and answers {context}. The change is
recorded as a `notice` turn event (rendered as a divider), not a message.
`GET /v1/models` lists {engine, models: [{id, label, efforts}]}.

### Inbox

Unprompted deliveries (digests, alerts, opportunity pushes, `herald notify`
messages and files) and pending questions and approvals form an inbox:

- `GET /v1/inbox?before=&limit=` → {items: [{id, kind: notice|request|file,
  title, markdown, buttons?, files?, at, state: new|seen|done, thread?,
  message_id?}]}, newest first.
- `PATCH /v1/inbox/<id>` {state}.
- Stream event `{"type": "inbox", item}` on new or changed items.
- Inbox items still live in the Updates topic for clients that do not know
  the inbox.

### Sending during a turn

`POST /v1/send` takes `queue: true` to hold the message until the running
turn ends (then it is sent as usual); queued messages are listed in
`/v1/context` as `queued` and removable with `DELETE /v1/queue/<id>`.
Unqueued messages sent during a turn steer it, reported by `input.received`
and `input.steered` {message_id, step} events.

### Turn shape

The client groups each turn's events by `turn`: text segments (merged by
segment id), tool calls (by id, nested under an agent when `parent` is set),
thinking, agents, requests, and `turn.ended` {state, answer segment, usage,
context, ms}. Messages with kind `progress` and `interim` are hidden when a
turn has events; turns from before events existed render from messages.
