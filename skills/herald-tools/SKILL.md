---
name: herald-tools
description: Learn the current contract of an unfamiliar Herald command before using it, choosing flags, or interpreting its result. Use when command behavior is uncertain or a task needs a Herald capability the session has not used. Domain skills still provide their own workflows.
---

# Learning Herald commands

Start with the relevant domain skill when one exists. For an unfamiliar CLI
operation, read its complete current help: `herald <command> <subcommand> --help`.
Top-level help finds commands; it does not explain their flags. Do not truncate
the operation's help or infer a flag's meaning from another command.

Before a write or a long-running command, establish what changes immediately,
what the command waits for, whether leaving it running is necessary, what
survives its process or the turn ending, and how to resume or verify the outcome.
Use the command's documented status/result/resume operation. A pending request
is not a completed action. If help leaves a consequential behavior ambiguous,
read the linked runbook or implementation before acting.

## Questions and approvals

`herald ask` and `herald act` use `--timeout` for the request's lifetime.
It expires the buttons themselves. It is not a limit on how long the shell
waits. `herald act` also accepts the clearer alias `--expires-in`.

In Telegram, use `herald act <kind> ... --no-wait` for an approval you will act
on after the turn ends. It returns the approval id and resume command immediately;
the tap is delivered to the original conversation if it is still selected.
Do not background a blocking approval command to imitate this. Every process
started by a Telegram turn ends with that turn. Keep an appropriate approval
lifetime, normally the default or longer when the user needs time to review.

`herald act resume <id>` performs only the exact approved action, once. Inspect
the result and action log before claiming success. A tap alone does not mean
the action ran. A declined or expired request does not grant permission.
Terminal, scheduled and cross-topic requests do not wake unrelated conversations.

`herald ask` defaults to returning immediately. `--wait` blocks, and
`herald ask --result <id>` reads the answer. Generic consent is a receipt for
the described action, not execution or a substitute for a dedicated handler.
See `docs/questions.md` for question/consent routing, and `docs/operations.md`
for dedicated red-action lifetimes and continuation.
