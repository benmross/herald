# Surfaces

A surface is somewhere the person talks to Herald: Telegram, the Herald app,
later Signal, Messages or Discord. Herald's conversation core does not know
which one it is talking through. Each surface is an adapter that turns its
platform's events into Herald's inbound events and renders Herald's outbound
messages in whatever its platform supports.

Status: built on 11 December 2026. Telegram and the app (`docs/app.md`) are
built in; an extension can add others. Before this, the conversation core
lived inside `bin/herald-telegram` and spoke Telegram's Bot API directly, and
the app worked by pretending to be Telegram's Bot API server.

## Goals

- Adding a surface means writing one adapter and its settings. The
  conversation core, notify, questions, approvals, quizzes, private mode,
  limits, recovery and the outbox need no change.
- Several surfaces can run at once. Each conversation belongs to one surface.
  Unprompted messages (digests, alerts, approvals, questions, files from
  `herald notify`) go to the primary surface, then to each fallback.
- A Telegram-only install behaves exactly as before: the same Bot API calls,
  the same topic keys, the same stored state.

## Layers

```
herald-telegram.service (bin/herald-telegram → lib/herald/conversation/daemon.py)
  ├─ conversation core        lib/herald/conversation/
  │    core.py      topics, turns, commands, approvals, steering, recovery, dispatch
  │    working.py   a running turn: progress, narration, the turn event stream
  │    pickers.py   model, effort, account and session pickers
  │    limits.py    usage-limit cards and continuations
  │    commands.py, prompts.py
  ├─ registry                  lib/herald/surfaces/__init__.py
  └─ adapters                  lib/herald/surfaces/<name>.py or <name>/
       telegram   Bot API long-poll, HTML, inline keyboards, forum topics (tgapi.py is its transport)
       app        HTTPS + SSE for the iPhone and Mac apps, native.db, APNs
       lifeline   while Telegram is off: answers its bot and offers /telegram to switch back

notify / questions / approvals / study / red / cycles / collectors → the registry
```

The unit, process and lock keep the name `herald-telegram`, so restarts, the
watchdog, worker-parent tracking and deferred restarts work unchanged. Turns
keep the run label `telegram` and the activity service `telegram`: both mean
"a conversation turn" to the code that reads them (the engine profile, the
safety mode for `safety.surfaces.telegram`, `herald latency`), whichever
surface the turn came from.

## Keys

A conversation is `Address(surface, chat, thread)`; `thread` None is the
surface's main conversation (Telegram's General). The core stores a topic's
session, state, turn journal, approval waits and reply-to-resume records
under `address.key`, which is `"{chat}:{thread or 'main'}"`.

- Telegram: `chat` is the chat id, so keys are byte-identical to the keys
  stored before surfaces (`-1001234567890:57`, `-1001234567890:main`).
- Other surfaces: `chat` is the surface's name (`app:57`, `signal:main`).
- A surface may adopt another surface's chat id so its conversations keep
  their stored keys. The app does this with the Telegram chat id it imported
  its history from, so app thread 57 is key `-1001234567890:57` and every
  session continues after moving from Telegram. `Surface.owns(key)` says a
  key is adopted; `surfaces.for_key` asks owners first, so with both Telegram
  and the app enabled, adopted keys go to the app.

## The model (lib/herald/surfaces/model.py)

- `Inbound`: `kind` (`message` or `callback`), `address`, `owner` (the
  surface's verdict that the person sent it), `ref`, `text`, `attachments`
  (fetched by `Surface.fetch`), `reply_to`, `quote`, `location`, `callback`
  (`id`, `data`, `ref`, the tapped text), `topic_name`, `date`, `group` (a
  multi-file message), `edited`, `general`, `uid` (for the turn journal) and
  `meta` (the core's bookkeeping; a surface never sets it). It serializes to
  the turn journal and back, so a turn interrupted by a restart resumes.
- `Outbound`: `markdown` (always the source), `kind`, `turn`, `buttons`
  (`[[Button(text, data | url)]]`), `reply_to`, `silent`, and two escapes:
  `html` (already rendered Telegram-style HTML, used only by Telegram) and
  `plain` (literal text, never formatted). Files go through
  `Surface.send_file`, not `Outbound`.
- Kinds: `reply` (a turn's answer or failure), `interim` (narration and
  mid-turn replies), `progress` (status cards), `request` (questions,
  approvals, pickers), `notice` (digests, alerts, `herald notify`) and
  `system` (answers to commands). Each surface decides how a kind notifies.
- `Progress` and `AgentProgress`: a running turn's status and a subagent's
  card as data. Telegram renders them as the edited HTML card it always had.
- `Capabilities`: `edits`, `buttons`, `files`, `topics`, `typing`,
  `markdown`, `max_text`, `location`, `rename`, `tool_calls` (wants each tool
  call in full), `progress_under_reply` (continues the progress card beneath
  the last interim reply), `events` (wants the turn event stream) and
  `acknowledge_steer` (a steered message gets a "folding this in" reply;
  without it the surface shows `input.steered` on the message instead).

## The interface (lib/herald/surfaces/base.py)

```python
class Surface:
    name: str
    capabilities: Capabilities
    def start(self, ingest, core) -> None        # run the inbound loop; ingest(Inbound) -> bool
    def stop(self) -> None
    def ready(self) -> str | None                # why it cannot run here, or None
    def send(self, address, out) -> list[MessageRef]          # raises SurfaceError
    def edit(self, ref, out) -> bool
    def clear_buttons(self, ref) -> bool
    def delete(self, ref) -> bool
    def send_file(self, address, path, *, caption, kind, out=None, blob=None) -> list[MessageRef]
    def typing(self, address) -> None
    def answer(self, callback, text=None, alert=False) -> None
    def progress(self, address, turn, state, ref=None) -> MessageRef | None
    def agent(self, address, turn, card, ref=None, under=None) -> MessageRef | None
    def turn_done(self, address, turn, state) -> None         # ok | cancelled | failed
    def event(self, address, event: TurnEvent) -> None       # when capabilities.events
    def tool_detail(self, address, turn, detail) -> None      # when capabilities.tool_calls
    def rename(self, address, name) -> bool
    def set_commands(self, commands) -> None
    def unprompted_address(self, purpose="updates") -> Address | None
    def address_for(self, key) -> Address | None
    def owns(self, key) -> bool
    def scope(self, address)                     # namespace message ids are unique in
    def fetch(self, attachment, folder) -> Path | None
    def deliver_queued(self, op, payload)        # one durable outbox job
```

`ingest` journals an event before the surface acknowledges it, so a crash
afterwards resumes the turn; it returns False when the event was already
handled. The daemon sets `surface.private` to the core's private-session test,
so a surface can keep a private conversation off disk.

A surface lacking a capability degrades in the adapter, never in the core. A
send that lands nowhere raises `SurfaceError`; `transient=True` asks the
outbox to retry later.

## The turn event stream

A surface with `capabilities.events` receives each turn as data through
`Surface.event`, so it can render a turn as one timeline (docs in the app
project: `UX.md`). Telegram does not take the stream; it keeps its progress
card, narration messages and steering acknowledgement. The list is
`surfaces.model.EVENTS`, documented beside it:

| Event | Data |
|---|---|
| `turn.started` | by (message ids), engine, model, effort, account |
| `text` | segment, markdown, interim (False: the answer), agent |
| `tool.started` / `tool.finished` | id, agent (= parent), name, summary, input / state, ms, output |
| `thinking` | seconds, tokens, text |
| `agent.started` / `agent.finished` | id, description / state, report |
| `input.received` / `input.steered` | message ids, message_id, step / step, after |
| `request` / `request.resolved` | message, kind, prompt, options / message, data, answer |
| `notice` | kind (model, session, limit, account, provider, resume), text |
| `context` | tokens, window: the session's size after each model call of a running turn; not stored, and sent to app clients as the stream message `context` {thread, tokens, window} |
| `handoff` | reason, last {session, engine, model, turns, tokens, window, started, ended}, text: the turn runs in a new session, and this is why and what it was given |
| `turn.ended` | renews (the next message starts a new session), state, answer (message ids), segment, ms, usage, context {tokens, window}, model, silent (why an internal turn sent no reply; absent otherwise) |
| `files` | path, action (created, edited, sent), file_id |
| `todos` | items [{text, state}] |

Events with the same tool or agent id refine earlier ones (a summary first,
then the full input, then the output), so a surface merges by id; a text
segment is sent when it arrives and again, under the same number, when it
turns out to be the answer. Every event carries `private`; a private
conversation's events must stay in memory.

A surface can also change a conversation's session without chat messages:
`conversation/control.py` runs the typed commands' code (/models, /effort,
/account, /claude, /codex, /new, /resume) and records what they would have
said as `notice` events. The app's `POST /v1/session` uses it; Telegram's
typed commands are unchanged.
The core emits `request.resolved`; the surface that shows a request emits
`request`, because it knows the message id.

## Unprompted messages

`surfaces.deliver(out, purpose, address=None)` sends to `address`, or to the
primary surface's place for `purpose` (`updates`, `general`), then to each
fallback until one lands. notify.py's neutral API is `send`, `send_file`,
`ask_approval` and `send_buttons`; the older names (`telegram`, `push`,
`tell`, `ask`, `buttons`, `telegram_photo`, `telegram_document`) are
wrappers over it, kept because cycles and extensions call them. A message
raised from inside a turn goes to that turn's conversation, which the turn's
process knows from `HERALD_TOPIC` (`HERALD_TELEGRAM_TOPIC` is kept too).

Callback data strings are unchanged (`approve:`, `deny:`, `question:`,
`model:`, `effort:`, `limit:`, `study:`, extension taps), so a button sent
before the change still works after it.

## Durable delivery and the log

The outbox (`lib/herald/outbox.py`, table `outbox`) stores `(surface, op,
payload)`: `send` and `edit` carry an Address or MessageRef and a serialized
Outbound, `progress` a final progress state, and `bot` a raw Bot API call
migrated from `telegram_outbox` (migration 0015, which leaves the originals
marked `migrated`). The daemon retries jobs for the surfaces it runs. Private
conversations never enter it. The message log keeps its table name,
`telegram_log`, with a `surface` column; `herald telegram log --surface app`
filters it.

## Settings

```json
"surfaces": {
  "enabled": ["telegram"],
  "primary": null,
  "fallback": [],
  "telegram": {"lifeline": null},
  "app": {"host": null, "port": 8471, "devices": {}, "...": "see docs/app.md"}
}
```

Telegram's own settings stay under the top-level `telegram` key. `herald
check` fails when an enabled surface does not load, when the primary is not
enabled, or when the conversation core calls the Bot API itself.

`herald surfaces status` shows each surface, whether it can start here and
which is primary. `herald surfaces enable|disable|primary <name>` change
them in an order that keeps delivery working: a surface that cannot start is
not enabled (without `--force`), enabling never moves the primary, the
primary and the last surface cannot be disabled, and only an enabled surface
can become primary. Changes apply when the daemon restarts (`herald restart
herald-telegram.service`).

## Switching to the app

`herald app setup` sets the app surface up beside Telegram: Tailscale
address and certificate, `surfaces.app`, the app enabled with Telegram still
primary, the firewall step explained, and a pairing code. After a restart
and pairing, `herald surfaces primary app` moves digests, alerts, questions
and approvals there, and `herald surfaces disable telegram` is optional. The
app itself is obtained separately. Step by step: `app.md`, "Switching to the
app".

## Keeping Telegram

A Telegram-only install needs nothing: `surfaces.enabled` defaults to
`["telegram"]`, Telegram's keys and stored sessions are unchanged, and
replies an older version had queued are moved to the surface outbox
(migration 0015; `herald update` runs it and the daemon applies it on start)
and delivered. `lib/herald/tgoutbox.py` remains as a shim over the outbox for
code outside the program that imported it. Telegram and the app can run at
once; `app.md`, "Keeping Telegram", has the details and the way back.

## Adding a surface

1. Write the adapter: `lib/herald/surfaces/<name>.py` (add it to `BUILTIN`
   in `surfaces/__init__.py`), or in an extension as
   `extensions/<x>/surfaces/<name>.py` defining `SURFACE`. A built-in name
   wins, so an extension cannot replace Telegram or the app.
2. Put its settings under `surfaces.<name>` and its secrets under `<name>.*`.
3. Add it to `surfaces.enabled`, and make it primary if unprompted messages
   should go there. `herald check`, then restart `herald-telegram`.

A minimal adapter, for a line-based chat service with one conversation:

```python
from herald.surfaces import (Address, Capabilities, Inbound, MessageRef,
                             Surface, SurfaceError)

class EchoSurface(Surface):
    name = "echo"
    capabilities = Capabilities(edits=False, buttons=False, files=False, topics=False,
                                typing=False, max_text=2000, rename=False)

    def address_for(self, key):
        return Address("echo", "echo", None) if key == "echo:main" else None

    def unprompted_address(self, purpose="updates"):
        return Address("echo", "echo", None)

    def start(self, ingest, core):
        for n, line in enumerate(client.lines()):        # the platform's own loop
            address = Address("echo", "echo", None)
            ingest(Inbound(kind="message", address=address, owner=client.is_owner(line),
                           ref=MessageRef(address, n), text=line.text, uid=f"echo:{n}"))

    def send(self, address, out):
        if not client.post(out.markdown):
            raise SurfaceError("echo is down", transient=True)
        return [MessageRef(address, client.last_id())]

SURFACE = EchoSurface
```

Everything else (commands, private mode, limits, recovery) works through it.
The core always sends pickers, approvals and quiz answers as buttons, so an
adapter without buttons has to render them itself, for example as numbered
choices whose typed number it turns into an `Inbound` callback carrying that
button's data.

## Security

Owner authorization belongs to the adapter: Telegram compares the sender with
`telegram.user_id`; the app serves only devices whose token is paired, over
the tailnet (and only from listed addresses when `surfaces.app.devices` is
set). A surface's device pins and TLS key are secret paths (always, even when
an install's own `safety.secret_paths` replaces the shipped list), so a
session cannot read or forge them, and a tap
can arrive only through the surface's own inbound path. Root approvals keep
their own Telegram bot (`herald-rootd`): a surface run by the same user could
otherwise approve its own root commands. Private conversations are unrecorded
on every surface.

## What the build changed in the first design

The first version of this document predated the code. These parts turned out
differently:

- An address has a chat and a thread, not one opaque conversation string,
  because forum threads, approval waits and quiz rows are stored as
  (chat, thread) pairs and Telegram's keys had to stay byte-identical.
- `start` takes the core's `ingest` and a handle to shared state (Telegram
  persists its update offset with the core's checkpoint).
- Pre-rendered HTML is `Outbound.html`, and literal text is `Outbound.plain`;
  files are sent with `send_file`.
- The core marks a conversation private for surfaces through a callable the
  daemon sets, not a method each surface implements.
- Requests are announced by the surface that shows them, since only it knows
  the message id.
