---
name: herald-agents
description: Delegate independent work through Herald, choose model and effort, and recover worker reports.
---

Use only when the task and host allow delegation. Keep small or tightly
coupled changes local. Read the full help for each unfamiliar operation.
Use `herald agent models` for enabled choices. Choose an explicit engine,
model and effort for specialized tasks. Use `--engine auto` when any enabled
provider can do the assignment. Herald picks a login. Never change providers
to retry a failed worker without authorization.

Add `--long` for hours of work, or name a login with `--login`. A worker that
stopped at a limit names its next step: `herald agent move ID` goes on in a new
session on another login of the same provider.

Give each worker a unique name, scope, evidence to return and stopping point.
Use a stable --key across recovery. Prefer read-only. Give writers separate
working directories and respect device claims. Do not duplicate assignments
with native tools. Keep approval, integration, verification and delivery with
the parent.

In chat, work independently until blocked, then save the objective, outstanding
results and next steps with `herald agent yield 'checkpoint'`. End the turn
with a progress update. Follow-ups can resume you. Reports arrive automatically.
Read long reports with `herald agent result ID`. Check evidence and partial
writes, then run `herald agent ack ID [ID ...]`. Use status, steer and cancel
for intervention. A terminal has an inbox only and requires a running surfaces
daemon as described in `docs/delegation.md`.

For work of hours keep `herald run set` true (goal, end time, branches, next
steps, decisions for the user); a session that takes over reads it first, and
it replaces a handoff note. If the user wants the work to go on without them,
`herald run watch` wakes this topic whenever nothing is running, until the end
time.

Never poll, and never start a worker only to wait. For work that ends on a
machine use `herald devices submit ... --wake 'next step'`; for a unit, a
process or a line in a file use `herald wait`. Then end the turn (a write
worker too). You are woken once with the outcome, exit code and log tail.
If a wake or a report leaves nothing the user needs to know, run `herald silent
'why'` and end the turn. Failures and questions are always sent.

Use `herald agent followup ID 'message'` to steer a queued or running worker
or continue its saved session after it finishes. Kiro takes follow-ups before
launch or after it stops. Use `herald agent resume ID [message]` to pick up
stopped work in the same conversation. Check partial changes first. Use the
returned ID for the next report and acknowledge each report separately.
