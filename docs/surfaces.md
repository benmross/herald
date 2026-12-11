# Surfaces

A surface is somewhere the person talks to Herald: Telegram, the Herald app,
later Signal, Messages, Discord. Herald's conversation core does not know which
one it is talking through. Each surface is an adapter that turns its platform's
events into Herald's inbound events and renders Herald's outbound messages in
whatever its platform supports.

Status: design for the refactor begun 11 December 2026. Before it, the
conversation core lived inside `bin/herald-telegram` and spoke Telegram's Bot
API directly (HTML bodies, inline keyboards, `message_thread_id`, Update dicts).

## Goals

- Adding a surface means writing one adapter module and its settings. The
  conversation core, notify, questions, approvals, quizzes, private mode,
  limits, recovery and the outbox need no change.
- Several surfaces can run at once. Each conversation belongs to one surface.
  Unprompted messages (digests, alerts, approvals, questions, files from
  `herald notify`) go to the configured primary surface, with an optional
  fallback list.
- Telegram keeps working throughout and after; turning it off is a setting.
- Existing installs keep their topics, sessions and history (stable keys,
  migrations where shapes change).

## Layers

```
surfaces daemon (bin/herald-telegram for now; one process, one thread per surface)
  ├─ registry: enabled surfaces, primary, fallbacks        lib/herald/surfaces/__init__.py
  ├─ conversation core: topics, turns, commands, pickers,  lib/herald/conversation/*.py
  │    steering, limits, private, recovery, outbox
  └─ adapters                                              lib/herald/surfaces/<name>.py
       telegram  (Bot API long-poll; HTML; inline keyboards; forum topics)
       app       (HTTPS + SSE server for the iPhone and Mac app; native.db)

notify / questions / approvals / study / red / cycles  →  surfaces.deliver(...)
```

The systemd unit and process keep the name `herald-telegram` in this change so
restart, watchdog, worker-parent and activity logic keep working; renaming the
unit is a later migration.

## The model (lib/herald/surfaces/model.py)

- `Address(surface, conversation)`. `conversation` is opaque to the core.
  The core's topic key is `address.key`: for Telegram it stays exactly the
  existing `"{chat_id}:{thread_id or 'main'}"`-style key, so stored topic state,
  sessions, turns and journals keep working without migration. Other surfaces
  use `"{surface}:{conversation}"`.
- `MessageRef(address, id)`: a surface's handle to a message it sent or
  received (Telegram message id; app message id).
- `Inbound`: `kind` (`message`, `callback`, `location`, `topic`), `address`,
  `ref`, `owner` (bool: authorized as the person), `text`, `attachments`
  (`Attachment(name, mime, kind: photo|document|voice|audio|video, size,
  fetch() -> path)`), `reply_to` (ref + text), `quote`, `location`
  (lat, lon, accuracy, live), `callback` (`id`, `data`, `ref`), `topic_name`,
  `date`, `group` (media group id), and `raw` (the surface's own record, for
  journaling and recovery only; the core never reads into it).
- `Outbound`: `markdown` (the source, always present; surfaces render it),
  `kind` (`reply`, `interim`, `progress`, `request`, `notice`, `system`),
  `turn`, `buttons` (`[[Button(text, data=None, url=None)]]`), `files`,
  `reply_to`, `silent`, `verbatim_html` (only for the Telegram progress card
  and other pre-rendered HTML; other surfaces ignore it and use `markdown`).
- `Progress`: the structured state of a running turn (status line, elapsed,
  steps with state, subagent cards, thinking) that a surface renders. Telegram
  renders it as today's HTML card; the app renders native rows plus the full
  tool calls from `native_tools`.

## The adapter interface (lib/herald/surfaces/base.py)

```python
class Surface:
    name: str
    capabilities: Capabilities   # edits, buttons, files, topics, typing,
                                 # markdown, max_text, reactions, location
    def start(self, dispatch: Callable[[Inbound], None]) -> None  # run inbound loop
    def stop(self) -> None
    def send(self, address, out: Outbound) -> list[MessageRef]
    def edit(self, ref, out: Outbound) -> bool
    def delete(self, ref) -> bool
    def typing(self, address, action="typing") -> None
    def answer(self, callback, text=None, alert=False) -> None
    def progress(self, address, turn, state: Progress, ref=None) -> MessageRef | None
    def turn_done(self, address, turn, state) -> None
    def rename(self, address, name) -> None
    def set_commands(self, commands) -> None
    def unprompted_address(self, purpose="updates") -> Address | None
    def private_marker(...)  # whether this conversation is private, for logging
```

A surface lacking a capability degrades in the adapter, never in the core:
no edits means progress is sent once at the end; no buttons means numbered
choices that the adapter maps a reply back to a callback.

Durable delivery: the outbox stores `(surface, op, payload)` where payload is
the serialized `Outbound` plus target; `tgoutbox` becomes the generic outbox
with a migration for queued rows. The message log (`telegram_log`) becomes a
surface log with a `surface` column (migration: existing rows are telegram).

## Notifications

Every outbound carries `kind`. A surface decides how each kind notifies its
person; the app exposes per-kind and per-conversation settings (default:
reply, request and notice notify; interim, progress and system do not). The
core signals `turn_done` so a turn whose answer went out as narration still
counts as ended.

## Settings

```json
"surfaces": {
  "enabled": ["telegram"],
  "primary": "telegram",
  "fallback": [],
  "telegram": {...existing telegram.* keys stay where they are...},
  "app": {"port": 8471, "allowed_ips": [], "tls": "tailscale"}
}
```

## Adding a surface

1. `lib/herald/surfaces/<name>.py` implementing `Surface`, or an extension
   providing one (`extensions/<x>/surfaces/<name>.py`, discovered the same way).
2. Its settings under `surfaces.<name>` and secrets under `<name>.*`.
3. Add it to `surfaces.enabled`. Make it primary if unprompted messages should
   go there.

## Security

Owner authorization belongs to the adapter (Telegram: `telegram.user_id`;
app: paired device tokens, Tailscale allowlist). A surface's message store
holding approval taps is protected like a secret (`safety.secret_paths`), so a
session cannot forge a tap. Root approvals keep their own Telegram bot
(`herald-rootd`): a surface run by the same user could otherwise approve its
own root commands. Private conversations are unrecorded on every surface.
