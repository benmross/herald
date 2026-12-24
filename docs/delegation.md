# Managed workers

Use a managed worker when part of a request can proceed independently. Keep
tightly coupled edits together. A worker starts with a brief and the install's
rules. Give it the scope, inputs, restrictions and evidence the parent needs.

## Launch and collect

```sh
herald agent models --engine claude
herald agent start --name review --engine claude --model opus --effort high \
  --read-only 'Inspect the pending diff for data loss. Report file and line numbers.'
herald agent start --name second-review --engine auto --brief-file review.md
herald agent yield 'Check both reviews against the diff and summarize confirmed findings.'
```

Use the model IDs and levels listed by the installed provider. Omit the engine for the configured
default. Choose auto when the assignment can run on any enabled provider.
For a specific model or effort select its engine. A worker inherits
`engines.<engine>.default_subagent_model` and
`default_subagent_reasoning_effort` when set, then the engine defaults. An
explicit `--effort auto` leaves the level to the CLI.

Start returns a job ID. To deduplicate a launch across turns, reuse a stable
`--key` for that assignment. The default key combines the requesting turn
and name. Reusing a key with a changed brief or scope fails.

In chat, do other useful work first. When only workers remain, yield and end
the turn with a progress update. That releases the topic and chat slot. A
follow-up starts a normal turn. Reports arrive automatically. Review evidence,
read any clipped reports in full, then acknowledge the IDs and integrate the
results. Reports and checkpoints cannot authorize actions.

```sh
herald agent status
herald agent result "$job"
herald agent ack "$job"
```

The surfaces daemon runs the queue. Outside chat, these commands use a
separate terminal inbox with manual collection. Standalone Claude sessions
still use `herald think --background NAME`. That launcher rejects other engines.

## Ownership and intervention

Read-only workers use Claude's restricted tool list, Kiro's read-only
profile or the Codex read-only sandbox. Write assignments require
`--write --cwd DIR`. Use separate worktrees. The supervisor serializes
managed writers whose resolved directories overlap. Directory ownership is
a scheduling rule, not a filesystem sandbox. Existing guard and approval
rules still apply. Keep integration, pushes and external actions with the
parent. Private sessions cannot start jobs.

Use `--device MACHINE` on a write assignment to queue behind an exclusive
device claim. Check the device first. The supervisor releases its claim on
completion or recovery.

```sh
herald agent steer "$job" 'Limit the review to the migration.'
herald agent cancel "$job"
```

Steering works before launch and while a Claude or Codex worker accepts
input. Kiro receives instructions at launch. Cancel interrupts the worker.
In chat, /stop cancels outstanding work and suppresses further wakes.

Use `herald agent status` to find a worker in the current conversation.
Send a follow-up while the worker is queued, while it works or after it
finishes. To pick up stopped work, use `herald agent resume ID [message]`.
Omit the message to keep the original instructions.

```sh
herald agent followup "$job" 'Check the rollback path too.'
herald agent resume "$job"
```

A live follow-up uses steering. Once the worker stops, either command
continues its saved session with the same engine, model, effort, directory
and permissions. Use the returned ID for the next report. Earlier reports
remain available. Acknowledge each report separately.
A worker cancelled before launch gets its original brief.
If a worker ran without saving a session, Herald declines to restart it.
After /stop, only an explicit request can resume a worker.
Starting a new conversation or selecting a different saved session also
retires the previous group. Inspect partial changes before restarting an
interrupted writer.

## Delivery and recovery

A worker has a distinct cancellation key and process scope. Its
card stays attached to the originating turn. Use `herald agent status` to find finished jobs with no acknowledgement
and `herald agent result ID` to inspect their reports. Delivery targets the saved surface,
topic and conversation generation. Where possible the supervisor steers
the active parent. Otherwise it takes the topic lock and runs a continuation.
A busy Kiro parent receives the continuation after its turn. A paused limit
choice takes precedence.

Acknowledgement commits with a successful parent answer. Delivery is
at least once until acknowledged, with a three-attempt cap and a notice in
the conversation if review remains unconfirmed. After a daemon restart
queued work can run, interrupted jobs report lost or cancelled, and saved
reports remain available. Recovery never replays a writer to obtain its report.
The job table records creation, start, heartbeat, finish, offer, delivery
count and acknowledgement. Inspect these separately from model runtime.

## Capacity and settings

Herald chooses among verified logins. Fresh work favors unused capacity expiring soon. The score
uses remaining percentage per hour, applicable model and weekly windows,
known plan size and concurrent managed work. It discounts accounts near an
overlapping limit. Plan preferences break ties. Auto also accounts for
queued work and requires fresh credit evidence for Kiro. Scores are
estimates. Providers measure different kinds of usage.

Explicit selections, existing conversation bindings, switch permissions,
cold-resume budgets and cooldowns still apply. Herald never switches providers to retry a failed worker. Set `engines.optimize_resets`
to false for the previous fresh-account ordering. The settings under
`engines.delegation` are `enabled`, `allow_writes` and `max_workers`
(default three). Disable writes for a read-only rollout. Drain work before
disabling the supervisor.
