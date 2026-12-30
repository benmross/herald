# Running Herald

## Day to day

```bash
herald status          # engines, spend by label, collector health, ledger
herald doctor          # the things that break silently, and how to fix each
herald health          # quick pass/fail, what Docker's healthcheck runs
herald brain status    # optional Claude Remote Control
herald attach          # terminal conversation on your chosen provider
herald db --schema     # what is in the ledger and how to query it
herald fact <id> ...   # facts whole, every column, in one call
herald session         # a conversation's context size and where its time went
herald debug           # read-only session dashboard; see docs/debug.md
```

## Services

| Unit | What it does |
|---|---|
| `herald-brain.service` | Optional `claude remote-control` in tmux, enabled only when selected in setup, with sessions on demand from the Claude app and claude.ai/code. |
| `herald-watchdog.timer` | every 5 min; probes fd pressure and heartbeats as well as liveness |
| `herald-telegram.service` | the conversation core and every enabled surface (Telegram, the app), one session per topic |
| `herald-collect.timer` | every 30 min; each collector runs on its own cadence |
| `herald-cycle-dawn.timer` | 06:30, the morning briefing |
| `herald-cycle-scout.timer` | 08:15 and 16:45, opportunities |
| `herald-sweep.timer` | about 10:45 AM daily; cleans up what finished work left running |
| `herald-sweep-workers.timer` | hourly; stops Remote Control workers idle past `sweep.idle_worker_hours` |
| `herald-gpu-wedge.timer` | every 2 min; finds processes stuck in a GPU driver and tells the owning session |

Extensions install their own alongside these. On Linux they are systemd *user*
units; on macOS, launchd agents with the same names under `com.herald.*`.

```bash
herald services install     # render the templates and load them
herald services enable      # start the ones this install wants
herald services status
```

`sudo loginctl enable-linger $USER` keeps the Linux units running when nobody is
logged in. Setup says so rather than asking for a password.

```bash
systemctl --user list-timers 'herald*'
journalctl --user -u herald-telegram -f
journalctl --user -u 'herald-cycle@dawn' -n 100
journalctl --user -u herald-watchdog -n 50        # what the probes saw
```

`herald-watchdog` asks whether each daemon is still doing its job, not whether
its process exists. That distinction cost two hours of silence on 8 Sep 2026.
It logs every pass to `logs/watchdog.log`, restarts on a failed probe, and stops
restarting after three failures in an hour rather than flapping.

## Cost

A cycle's engine has no fallback. When `claude` or `codex` hits a usage limit
or hangs, the run fails with that error and the user is told; the other engine
does not take over. Before a Telegram turn, Auto can move an unpinned topic
whose provider is already at quota. A limit during a turn pauses for a choice.
See "Two engines, chosen, never
fallen back to" in `docs/architecture.md` for what that traded away. A
Telegram topic can be moved by hand with `/codex` or `/claude`, and `herald
status` shows which engines are installed.

Regression tests are offline and do not send messages or invoke a model:

```bash
venv/bin/python -m unittest discover -s tests -v
```

Set `telegram.engine_topic_dots=true` to append 🟠 for Claude, 🔵 for Codex,
or 🟣 for Kiro to forum topic names. The bot needs Manage Topics permission.
Engine commands, model selections, automatic routing and resumed conversations
update the suffix. Private sessions leave the ordinary topic's name alone.
General is excluded. The option defaults to off.

Telegram cannot list existing topic names through the Bot API. Herald learns
names from creation and rename events, and from topic roots included in normal
messages. Existing topics acquire dots as their names become known; renaming
an older topic once also makes its current name available. Unknown names are
left alone. Optional name metadata is added to existing topic records without
changing their session pointers. Failed edits retry in the background.

```bash
herald db "select label, count(*) runs, round(sum(cost_usd),2) usd from runs
           where ts >= datetime('now','-7 days') group by label order by usd desc"
```

Figures are Claude Code's client-side estimate, not the bill; Codex reports
tokens but no dollar figure, so its runs count as $0 here. Steady state is
roughly: dawn ~$0.35, two scout passes ~$0.15 each when quiet, plus Telegram
turns, which comes to under a dollar a day.

If it climbs, the cause is almost always something being re-derived rather than
remembered. Check whether its snapshot is carrying standing state instead of diffs.

Both model CLIs load project instructions, skills and hooks before the prompt.
Batch related work into one session to avoid repeating that context.

With `telegram.narration=messages`, each mid-turn reply is sent once. Following
tool and reasoning updates are appended beneath its prose by editing that same
message, avoiding a separate progress notification. The next mid-turn reply
starts another message; the final answer is delivered separately. Long replies
can span multiple messages, with progress attached to the last chunk. Progress
is trimmed to fit Telegram's limit while preserving the reply above it.

## When something breaks

**Collector failing.** The user is told after two consecutive failures and again
when it recovers. `herald collect <name>` runs one regardless of cadence and
prints the traceback. A collector reported as *off* is not failing: it needs a
capability nobody connected, and `herald status` says which.

**Telegram silent.** `systemctl --user status herald-telegram`. There are two
common local causes, and the unit reads `active (running)` for both, so trust the log over the status.

HTTP 429 means flood control; Herald honors Telegram's `retry_after` cooldown
across the bridge's threads and skips typing during that wait. HTTP 5xx and
network failures use bounded backoff. These failures do not trigger the
plain-text formatting fallback. See Telegram's
[response parameters](https://core.telegram.org/bots/api#responseparameters).

Completed replies are saved in the surface outbox (`outbox`) before delivery.
A worker retries pending replies and failed terminal progress edits after
recovery, including across restarts, without rerunning the model or its
tools, for every surface the daemon runs. Chunks stay in order within a
topic, and delivered message IDs retain their original session for
reply-to-message continuation. Private conversations are never queued.
Permanent rejections remain marked `failed` for inspection. Rows queued in
`telegram_outbox` before surfaces were moved here as `bot` jobs (migration
0015):

```bash
herald db "select id, created_at, surface, op, attempts, state, last_error from outbox order by id"
```

**The app silent.** The app is a surface of the same daemon, so start with
`journalctl --user -u herald-telegram` and look for `app: serving on` or
`app: not started (...)`, which names the missing setting. See
`docs/app.md` for TLS, pairing and alerts.

### What was actually sent

The outbox forgets a message once it is delivered. `telegram_log` does not:
every message, edit, file and button answer Herald sends is recorded with
Telegram's reply (the message id, or the error), and so is every update
received. Use it to answer "did that reach me, and what did it say".

```bash
herald telegram log --since 2h                      # everything, oldest first
herald telegram log --topic -100123:1006 --since 1d # one topic
herald telegram log --message 11931 --full          # one message: its send and each edit
herald telegram log --direction received --grep "why do you"
```

Rows are kept for `telegram.log_days` (30; 0 keeps them forever). A private
topic's rows have the time, ids and outcome but no text. The root helper's
own approval prompts (`herald-rootd`) are sent by a separate process and are
not in this log.


Successful rows are removed. A crashed delivery is retried once its five-minute
lease expires. Telegram has no idempotency key for sending a message, so a
connection timeout after acceptance can still produce a duplicate on retry.

**Interrupted turns.** Ordinary incoming requests are committed to
`telegram_turns` before polling acknowledges them. Native session IDs and
message associations are saved at initialization, before tools run. On startup,
interrupted turns continue with their provider, model, effort and transcript.
Albums, split pastes and accepted steering messages stay with the request.
Completed answers are queued and requests consumed in one transaction, so
delivery recovery does not rerun the model. Recovery asks the model to inspect
prior effects; it does not replay tool calls or reuse old approvals. External
side effects cannot be made exactly-once by this journal.

After three interrupted attempts, recovery pauses with a notice. The next user
message continues the saved session, bypassing automatic context renewal once.
`/stop`, `/new`, `/clear` and `/reset` cancel queued recovery. `/resume SESSION_ID`
selects a recorded session from that topic without starting a model turn.
Anything else after `/resume` is part of the name of a Claude session Herald
started (`claude --bg`, from a handoff or a worker launch), which Claude's daemon
stops after hours idle and claude.ai cannot restart. The bridge restarts the
one the name fits with `claude respawn`, on the same claude.ai conversation,
and replies with its link; a name that fits several, or none at all, gets a
picker. `herald resume <name>` does the same from a shell. Sessions started on
claude.ai need neither: the Remote Control server restarts them when opened.
`/app [name]` moves a topic's Claude conversation to the Claude app: a
Telegram turn is a `claude -p` process that Remote Control cannot attach to,
so the topic lets go of the session (as `/new` does, with a summary for its
next conversation) and `rcresume.move_to_app` continues the same session id
as a named `claude --bg --remote-control` session, then replies with its
claude.ai link. It refuses mid-turn, in private mode and on other engines,
and a reply to one of the moved conversation's messages no longer resumes it
in Telegram.
Private sessions are never journaled or recovered. An entering `/private`
fences later messages in the same poll before dispatch.

Use `herald restart herald-telegram.service --defer` from a live turn.
It waits until nothing runs and leaves running chats and workers alone. New
work goes on meanwhile. With `--soon` the bridge asks workers to pause.
Repeating that keeps the original five-minute deadline. At that deadline the bridge can interrupt workers and chats with
saved sessions. Startup uses the turn journal to resume unfinished chats
and the outbox to deliver completed answers. Private turns, approval turns,
turns with active approval requests and turns without safe automatic
recovery finish first, even if this delays the reload. No approval is
reissued. Check the action log before following up on an interrupted action.

The systemd bridge has a five-minute main-loop watchdog, a five-second restart
delay, a singleton lock, and a bounded control cgroup. Model/tool workers use
separate transient scopes in `herald-work.slice`, with per-worker limits and
an aggregate budget. Scopes stop with the bridge and are cleaned after each
turn, including daemonized children. Any number of topics can have a turn
running; what bounds them is the memory budget of `herald-work.slice`. The bridge
itself has no soft limit, only a 3 GB ceiling: a leak there restarts the
bridge instead of taking the machine, and remote access with it.
`engines.worker_memory_high` and `worker_memory_max` default to 2G and
3G. These scope changes require installed systemd units; macOS and containers
retain their process launching and use the same recovery journal.

For Linux hosts that must preserve remote access, review
`python3 tools/protect-remote-access.py --uid UID`. Its `--apply` operation
requires the separate root approval door. It reserves memory and excludes SSH
and Tailscale from oomd selection, with kernel OOM scores of -1000 and -900.
The user manager is protected at -500. Existing drop-ins are backed up under
`/var/lib/herald-resilience/backups`. It applies resource settings and updates
live daemon scores without restarting either remote-access service. The
bridge remains bounded; model work remains eligible for OOM termination.

A 409 means something else is polling the same bot: Telegram allows exactly one
`getUpdates` consumer. The Claude Code telegram plugin is one candidate: it
polls whatever bot it is configured with and starts with every Claude Code
session (`claude plugin list` to check). If Herald goes quiet the moment you open
a session, that is why.

`Errno 24 Too many open files` means an fd leak. The cause on 8 Sep was
`with db.connect()`, which commits but never closes; see the comment on
`db.session()`. Check with `ls /proc/$(systemctl --user show -p MainPID --value
herald-telegram)/fd | wc -l` and look at what dominates the table: the leaked
handle names the bug. `herald-watchdog` now restarts on this at 85% of the
limit, so it should never again get far enough to go deaf.

**Brain unreachable from the phone.** `herald brain status`. `herald-watchdog`
restarts it within 5 minutes, including when Claude Code has updated itself
under the running host (its binary deleted), which otherwise fails every new
session with `ENOENT ... posix_spawn .../versions/<old>`. Remote Control needs
a claude.ai login, no `ANTHROPIC_BASE_URL`, and telemetry not disabled.

**A source says it is stale.** Any collector may write a `health` fact with
`stale` set; the cycle brief then suppresses that source's awaiting-reply list
rather than showing it wrong, because "nobody is waiting" from a sync that
stopped two days ago is worse than saying nothing.

**A session keeps getting blocked.** `ledger/raw/guard.log` has every block and
warning with the session id. `herald safety test <command>` shows which rule a
command trips. A false positive is a bug: fix the rule in `lib/herald/safety.py`
and add the command to the must-allow list in `tests/test_safety.py`. Changing
those files is itself `self_protect`, so the session doing it needs your tap
(`herald safety allow self_protect`).

**"Herald's guard is not working" alert.** `herald-watchdog` probes the guard
every five minutes. Run `herald check`; the usual fix is `herald ext sync`,
which rewrites `.claude/settings.json` and `.codex/hooks.json`. Then find out
what removed it.
A safety rule you lifted with a tap, or set to `warn` or `off`, is not
expected to block and does not raise this.

**Root requests not arriving.** `herald root status`, then `journalctl -u
herald-root -n 50` (system unit, not `--user`). After pulling an update that
touched `bin/herald-rootd`, run `herald root update`; the installed copy does
not change until you do.

**Login expired.** `herald doctor` checks only your enabled providers and gives
their sign-in commands: `claude auth login` or `codex login`. It asks the CLIs
for authentication status and never reads their credential files. A failure
affects that provider; it never switches to the other one.

## Red-action approval lifetimes

Use `herald act <kind> ... --no-wait` in Telegram to request approval and
return immediately. The result includes an approval id and
`herald act resume <id>`, which performs that exact approved action once.
The default blocking mode, `--wait`, waits for a tap and performs the action
in the waiting command.

`--timeout` (also `--expires-in`) sets when the approval buttons expire,
600 seconds by default. Do not background a blocking approval command
inside a Telegram turn; it ends when the turn ends.

An approval answer returns to the conversation that requested it if that
conversation is still selected, even if the waiting command has ended or
Herald has restarted. That conversation must carry out the approved action.
Terminal, scheduled, cross-topic and private-session requests never wake
another conversation.

Read the action result or audit log before reporting success. If the
destination, content or commit changes, request a new approval.

## Google Tasks changes

Interactive sessions can use `gwrite.task_complete` and `task_reopen` with
`list_name`, Google's `task_id`, and a `user_statement` quoting your explicit
instruction. `tasklist_create` takes `title` and `user_request` quoting your
request for a new list. All take the existing database connection and `actor`.
They record an action and immediately update task facts from Google's response.
Assigned tasks that may affect Docs or Chat collaborators are refused.

These functions refuse a background cycle identified by `HERALD_ACTOR`.
They are not exposed through `herald amber`. Cycles must never infer completion
from deadlines, silence or other activity, or create lists on their own. The
quoted statement is an audit requirement, not proof of identity: a session
must use the user's actual words. Private sessions refuse all three writes.

## Deleting calendar events

`gwrite` deletes only events Herald created or unmodified synced events. For
anything else the user names, request one tap for the batch:

```bash
herald act calendar-delete --calendar 'Personal' --event <id> --event <id> --show
```

Without `--show` it asks on the phone, listing every event's title and time read
live from Google (at most 50, and the list must fit one message). After the tap
it deletes those events with `sendUpdates="none"`, writes one `actions` row per
event tied to the approval, and skips any event edited since the request. Google
keeps deleted events in the calendar's trash for 30 days.

## GitHub issues

Prepare an issue in a file and preview it without posting:

```bash
herald act issue-open --repo owner/repo --title 'Describe the failure' \
  --body-file /path/to/issue.md --show
```

Run the same command without `--show` to request an approval tap. It displays
the repository, exact title and whole body as literal text, then posts the
stored payload through `red.py` only after approval. Changing the body file
after requesting approval does not change the stored request. A failure
consumes the approval rather than allowing a retry with an old tap.

The whole approval must fit one Telegram message. Longer issues are refused
before a request is sent; shorten the body rather than approving a truncated
preview. This command currently targets GitHub.com and uses your local `gh`
login. Adding the command does not publish anything by itself.

## Five-hour window scheduling

`lib/herald/anchors.py` is off on a new install. Turn it on with
`herald config set usage.anchors.enabled true`. Installs from before v0.7.1 had it on
and keep it. It reads `runs` for
when you usually start, plans when each provider's five-hour window should open,
and sends one word to a cheap model when a window is idle and one is due. The
result is that the windows covering your usual start are nearly empty, and two
providers reset about two and a half hours apart. Five windows would take 25
hours, so each provider runs four a day and has a four-hour gap, which the plan
places where history shows nothing runs. Anything that runs in the gap opens a
window off schedule; the schedule recovers the next day.

It waits for seven days of history and replans weekly. It stops after seven days
without use and at 90% of a weekly quota. `herald usage` prints the plan. Set the
same key to false to turn it off. It costs about four
calls a day per provider, recorded in `runs` as `usage:anchor`: about 2,100 tokens
on Claude and 14,000 mostly cached on Codex, measured 30 October 2026.

With Claude account routing enabled, `usage.anchors.claude_accounts` can map
exact cswap account emails to an existing provider's schedule. For example,
`{"first@example.com": "claude", "second@example.com": "codex"}` keeps the
first account on the Claude schedule and opens the second at Codex's target
times. A nonempty map replaces default-login Claude anchoring; include every
Claude account you want anchored. The default empty map preserves existing
single-account behavior. Account identities belong only in local settings.

Each account is checked independently using fresh cswap quota readings. Missing,
ambiguous, disabled, expired or stale accounts are skipped without falling back
to another login. Running windows and weekly quotas at 90% are left alone.
Account pings use a fresh lean Claude call through `cswap run`, without changing
the default login or saving conversation ownership. Separate
`anchor_account_state` facts preserve deduplication across collector restarts;
existing provider plan/state facts are retained unchanged. A shared schedule
means shared target times: an already running window cannot be moved, and
the collector can open an idle window up to an hour after the target.

## Subscription usage

### Multiple Codex subscriptions

Keep the existing CLI login and add a second subscription in its own directory:

```bash
herald codex-account add second
herald codex-account login second
herald usage codex --refresh
```

The login command displays OpenAI's device sign-in link and a one-time code.
In that ChatGPT account's Settings > Security, enable device-code sign-in
before continuing. Sign in with the other ChatGPT account. To send the code to the
current Telegram topic, use `herald codex-account login second --notify`.
The login process must remain running until sign-in finishes. On Linux, keep
it running beyond the turn with a user service:

```bash
systemd-run --user --collect --unit=herald-codex-login-second \
  --setenv=HERALD_TELEGRAM_TOPIC -- "$(command -v herald)" codex-account login second --notify
```

If the code expires, run login again. Signing into an account that is already
connected is rejected.

Adding the profile enables `engines.codex.accounts.enabled`. The original
login becomes `primary`.
The additional login lives under `$HERALD_HOME/codex-accounts/second`.
Both logins share Herald's configuration and conversation history, so either one
can resume a conversation.

In a Codex topic, `/account` lists account names and quotas. `/account second`
selects that login while keeping the model, thinking level and conversation.
New conversations choose an account with verified subscription capacity.
Follow-ups prefer the previous account. To allow a quota-exhausted conversation
to continue on another account at the next turn boundary, enable:

```bash
herald config set engines.codex.accounts.switching_enabled true
```

An active turn never switches accounts or providers. If an account runs out of
quota during a turn, Herald pauses and offers to continue. Private sessions use the
default login. `herald codex-account list --cached`
reads saved public account metadata without contacting OpenAI.

### Multiple Claude subscriptions

If you have added multiple subscription logins with
[claude-swap](https://github.com/realiti4/claude-swap), enable account selection:

```bash
herald config set engines.claude.accounts.enabled true
herald config set engines.claude.accounts.switch_threshold 90
herald config set engines.claude.accounts.switch_margin 20
herald config set engines.claude.accounts.cooldown_seconds 1800
herald usage claude
```

Herald uses `cswap list --json` for usage and `cswap run ACCOUNT
--share-history -- ...` to launch the first-party Claude CLI. It never switches
the machine's default login or runs cswap's global auto-switcher. Leave that
auto-switcher off if you want ongoing default-login sessions to keep their
account. Use the standard `claude` command on PATH with this feature.

A new conversation chooses the available subscription with the lowest
five-hour usage, then its maximum applicable quota usage. Every applicable
window must have capacity. If the model is unspecified, all reported
model-specific windows count. Disabled, expired, stale and unreadable accounts
are excluded. A missing reading never means zero usage. cswap manages its own
usage polling cache; Herald also rejects readings older than 15 minutes.

Once Claude reports a native session ID, Herald saves its account ownership
before checkpointing it. Replies and recovery retain that account. For an
existing conversation, the launcher never silently changes accounts.

To keep existing conversations on their account even at a hard quota limit:

```bash
herald config set engines.claude.accounts.switching_enabled false
```

Keep `accounts.enabled` true so saved bindings are honored. With switching
disabled, conversations wait for their own account's reset, account-move
suggestions stop, and previously offered moves cannot commit. New conversations
can still choose an account with capacity because they have no existing cache.
Set `switching_enabled` true to restore the account-move policy below.

To switch only when waiting would also lose the cache, enable both settings.

```bash
herald config set engines.claude.accounts.switch_after_cache_only true
herald config set engines.claude.accounts.switching_enabled true
```

This mode skips near-limit suggestions. A hard failure starts the one-minute
choice timer if a fresh reading shows an applicable window at 95% or more with
a reset at least one hour after the failure. The CLI failure confirms the limit
even when the latest reading predates it. A shorter or unverified wait keeps
the current account. Herald checks the continuation reserve set by
`engines.claude.accounts.resume_reserve_percent` (20 by default).
The target still needs fresh capacity, the configured margin, an eligible plan
and room for concurrent reservations. An explicit wait keeps the current login.

With the default `switch_after_cache_only=false`, the app and Telegram use
the quota-choice card in two situations.

- Near quota, a safe account change may be suggested before starting the next
  turn. The source must reach `switch_threshold`, the target must improve
  applicable usage by `switch_margin`, and the conversation's
  `cooldown_seconds` must have elapsed. The card offers switching accounts,
  continuing on the current account, waiting for that account's reset, the
  ordinary provider/model choices, and stopping. This warning requires a choice;
  it has no automatic account-switch timeout. The original request, including
  attachments and grouped messages, remains in the turn journal until continued.
- A confirmed hard Claude quota failure with multiple accounts arms a one-minute
  default after the card has been delivered. If unanswered, Herald rechecks the
  best account and queues a same-model, same-effort, same-native-session
  continuation only when its cold-resume budget fits. Capacity is checked again
  after acquiring a model slot, immediately before moving the binding. A hard
  failure can bypass the warning's cooldown. Overloads, authentication errors,
  unknown models and ordinary network failures do not arm this default.

If no account passes the resume check, the automatic path waits for the earliest
plausible reset that can restore enough capacity, considering all applicable
five-hour, weekly and model-specific windows. It checks again when that time
arrives, preferring the current account if recovered. A failed check defers work
without starting a model. The explicit wait button keeps the current account.
Resets include a 90-second grace period; an unknown reset uses a 15-minute retry.

The cold-resume check assumes the whole prefix must be written on the target.
It pads the latest observed prompt by 25% plus 32,768 tokens, includes an
8,192-token first-response allowance, and keeps
`engines.claude.accounts.resume_reserve_percent` (20 by default) as working room.
The estimate uses the upper 95th-percentile native-usage/work ratio from at least
five recent completed model-dominated windows, plus a twofold safety factor.
Partial, saturated and sparsely sampled windows are excluded. These weights are
an empirical estimate, not an advertised tokens-to-subscription-percent conversion.
Unknown context or insufficient history blocks the account option. The check
requires a target reading no older than five minutes, the same verified plan
tier, room in every applicable window, and allowance for reading age and other
in-flight reservations. It may decline a large context even on an empty account.

Labeled account samples and ownership-at-run-time keep the calibration from
mixing two accounts' work with one account's quota. Anonymous legacy samples
use only unbound legacy sessions. A short-lived reservation protects the cold
resume against other topics racing for the same capacity. The reservation is
released when the turn ends and expires after 15 minutes if the bridge stops.
The move itself is atomic; it retains the native transcript. A continuation
checks prior effects rather than replaying commands. Earlier red-action
approvals never carry over.

Bindings, move history, usage samples and reservations are additive tables in
`$HERALD_HOME/ledger/raw/claude-accounts.sqlite3`; existing rows are preserved.
Existing conversations without a binding adopt the default login before
considering a move. A missing bound account pauses the conversation.

`/usage` and `herald usage claude` show each account. `--cached` makes no cswap
call. Quota choices use the owning account, not the unrelated default login.

In a Claude Telegram topic, `/account` (also `/accounts`) lists saved accounts
with their cswap numbers, aliases, current usage and conversation ownership.
Use `/account 2`, `/account alias` or `/account email` to choose explicitly.
The switch applies from the next turn. It keeps the saved
conversation, model and thinking level; the next turn can incur a cold cache.
In a new topic it selects the account for the first conversation. Missing or ambiguous identities,
invalid or stale subscription readings and accounts without capacity are refused.
Private sessions require `/private off` first.

An explicit command works even with `switching_enabled` false. It bypasses the
automatic quota threshold and cooldown. It does not estimate the quota needed to replay
the conversation on the chosen account. It cancels a
pending quota continuation, but does not start work; send the next message to
continue. The machine's default login and other conversations stay as they are.
Provider switches remain explicit choices and start a new native session from
the saved work. A provider-default model option can also queue a fresh session
after reset. Account switches preserve the current model and native session.

A new owner message or `/stop` invalidates the previous card and its timeout,
including while a quota read is in flight. Duplicate, foreign and stale taps
cannot start work. Choices and queued continuations survive bridge restarts.
Old saved cards without the new optional fields retain their original
wait-until-reset default. Already queued continuations keep their meaning.
Only a successfully delivered new hard-limit card arms the one-minute default.

New Claude conversations and scheduled cycles still use available-account
selection. Resumed non-Telegram calls retain their bound account and do not
start a confirmation flow. Private sessions, untargeted lean quota-anchor probes, terminal
attach and Remote Control retain their existing default-login behavior.
Scheduled reminders still measure that default login. Anchor planning remains
provider-based; the optional account map above assigns Claude accounts to those
schedules using their own quota readings.
The feature remains off by default; single-account installs need no cswap.
Tokens remain with cswap and Claude Code; Herald does not read credentials or
call a model API.

For a session stopped before this setting was loaded, local maintenance code
can call `limitresume.request(topic, saved_topic_state, at)` to queue the same
continuation. It writes a one-shot request under `logs/limit-resume-requests/`;
the bridge imports it within a few seconds. A changed session, provider or last
turn makes it stale. Do not edit the saved bridge cursor to queue work: the
running bridge would overwrite that edit at its next checkpoint.

For a paused task that should resume on a different model of the same provider,
use `limitresume.request(topic, saved_topic_state, at, target={"model": "model-id",
"effort": "high", "fresh": True})`. These requests use the separate
`logs/limit-model-resume-requests/` inbox so an older bridge cannot silently
consume them while ignoring the model. Import checks the original session,
provider, last turn, model, effort and paused record. It can retarget an existing
queue without adding another attempt; a cancelled or changed task wins.
The optional target on a queued continuation is additive. Existing requests and
continuations need no conversion and retain their previous behavior.

`herald usage` and Telegram's `/usage` show subscription percentages and reset
times for your enabled providers, without a model turn. Add `claude` or `codex`
to select one provider. `herald usage --refresh` requests fresh readings;
`herald usage --cached` reads only the saved data. Ordinary requests reuse a
successful reading for five minutes. A private Telegram topic only reads the
cache.

Enable scheduled checks with `herald config set usage.enabled true`. The usage
collector uses the existing collector timer, normally every 30 minutes. No new
service is needed. Other installs keep this off until they enable it.

Claude requires `tmux` and an existing subscription login in the CLI. Each check
opens an isolated tmux server, waits for the normal input prompt, runs the
built-in `/usage` panel through its `/cost` alias, captures its screen, and
closes the server. The alias avoids skills overriding the `/usage` command;
model tools are disabled for this check. Startup trust and login dialogs are never
accepted automatically. Codex uses `account/rateLimits/read` through its
first-party app-server. Herald reads neither provider's credential files.

Reminders fire at 80% and 95% by default. Upcoming deadlines and dated open
obligations lower the threshold to 60% when their preparation time overlaps the
quota window. The defaults consider the next 24 hours and allow two hours of
preparation. Configure these with `usage.thresholds`, `usage.work_threshold`,
`usage.work_horizon_hours`, and `usage.work_lead_hours`. A calendar deadline is
described as a calendar date, since it does not prove an assignment is still
unfinished. Alerts are deduplicated per provider, quota window, reset and
threshold. A check cannot warn about a sudden increase between samples.

An unknown Claude screen or missing field is an error, never a zero-percent
reading. The first failure is reported immediately; the last successful reading
is retained and labelled stale alongside the error. Claude's own last-known
usage screen is also rejected. `herald usage` exits nonzero on an error, an
expired window or data older than `usage.max_age_minutes` (45 by default).
To investigate a changed screen, open the CLI yourself and run `/usage`, then
update `parse_claude` in `lib/herald/usage.py` and the captured-layout tests in
`tests/test_usage.py`. Do not replace an unreadable percentage with zero or
derive subscription percentages from token or dollar totals.

## Credentials

Never printed, quoted, committed or transmitted:

- the Google credentials directory (`google.credentials_dir`, by default
  `~/.config/google-agent`): the OAuth client and token, shared with the
  `google-workspace` skill
- `~/.claude/.credentials.json`: the Claude Code login
- `~/.codex/auth.json`: the Codex login
- `$HERALD_HOME/secrets.json`: every token and private feed URL. Mode 600,
  gitignored even inside the private ledger repo.

`ledger/identity/private/` *is* tracked in the ledger's own repository, which is
why `herald check` verifies that repository is private whenever it has a remote
at all.

### Taking a secret from the user's phone

`herald secret request <path> --why '...'` sends the user a one-time link. The
page behind it (`bin/herald-secrets`, unit `herald-secrets.service`) writes what
they paste into `secrets.json` at `<path>`, logs a green `secret.store` action,
and tells them on Telegram that the path is set. The value never reaches a
session: no route returns it and the spool under `$HERALD_HOME/run/secrets/`
holds only the path, the reason and a hash of the token. A link works once and
expires after 15 minutes (`--minutes`). `herald secret status` lists recent
requests. The conversation or worker that asked is woken when the value is stored
or the link has expired, with the path and never the value, and with its `--then`
note. A terminal has nobody to wake: `herald secret wait <id>` blocks there.

The server binds to `127.0.0.1:8792` (`surfaces.secret_intake.port`) and stays
off until `surfaces.secret_intake.url` says where the phone reaches it. On a
tailnet:

```bash
tailscale serve --bg --https=8448 http://127.0.0.1:8792
herald config set surfaces.secret_intake.url https://<machine>.<tailnet>.ts.net:8448
herald services enable
```

Do not use `tailscale funnel` or anything else that puts it on the public
internet. The token is long enough that guessing is not the risk; the risk is a
page that writes credentials being reachable by anyone who is sent the link.

## The browser

`herald browse` (skill `herald-browse`, module `lib/herald/browse.py`) needs
nothing set up: the first command starts a headless Chromium with a persistent
profile in `$HERALD_HOME/browser/profile`, DevTools on `127.0.0.1:9333`
(`browser.cdp_port`). The profile holds cookies, so it is gitignored in
`$HERALD_HOME` (migration 0004) and listed under `safety.secret_paths`.

Three processes are involved, each replaceable without the others:

| Process | Unit | What it owns |
|---|---|---|
| the profile browser's keeper, `bin/herald-browser` | `herald-browser.service` | Chromium with the profile, its Xvfb display, the live screen, the page a sign-in link opens |
| the browse daemon, `lib/herald/browse_daemon.py` | `herald-browse-daemon.service` | the one Playwright connection to each browser, the headless clean browser, tab ownership, the janitor |
| a command, `herald browse ...` | none | one request to the daemon over `$HERALD_HOME/run/browse.sock` |

Restarting the daemon does not close any tab of the profile browser, and each
tab keeps its owner; only clean (sign-in-free) tabs and element refs are lost.
Restarting the profile browser closes its tabs and keeps its sign-ins. Where
`herald-browser.service` is off (no view URL is set), the daemon starts a
headless profile browser itself, and under systemd that one stops with the
daemon. Without systemd the first command starts the daemon, and it exits
after half an hour idle.

Each agent's commands belong to a session, named after the Telegram topic or
engine conversation they run in (`--session` overrides it). A session lists and
names its own tabs, a lock is per tab, and several agents work in one browser
at once. A tab its session has not used for `browser.tab_idle_hours` (six) is
closed, and one nobody claimed after `browser.unowned_idle_hours` (two);
`herald browse keep <tab>` exempts one. Tabs bound to an unfinished
application, and a tab the person is driving, are never closed for age.

`herald browse status` reports whether each browser works, not whether it is
running: it connects, lists the tabs and has each evaluate an expression. Every
minute the daemon does the same and closes a tab that has stopped answering
twice in a row, or a popup that never loaded, because one such tab makes every
new Playwright connection to that browser hang (this stopped all browsing for
a day on 20 Nov 2026). What it closed, and why, is in
`$HERALD_HOME/browser/janitor.log`. If the browser itself stops answering for
three minutes and nothing unfinished lives in it, the daemon restarts it.
By hand:

```bash
herald browse status
herald browse heal                 # close silent and abandoned tabs now
herald browse heal --restart       # a fresh browser; refuses if drafts or a sign-in would be lost
journalctl --user -u herald-browse-daemon -n 50
```

Signing in to a site needs the user's hands, and that is what the service is
for. `bin/herald-browser` (unit `herald-browser.service`) keeps the profile
browser running headed inside Xvfb, which sign-in pages accept more readily,
and serves the page a `herald browse login` link opens: a live screen of the
browser with that tab in front, and a Done button. Nothing typed there is
logged or reaches a session. While the link is open that one tab is the
person's: agents are refused on it and keep working in every other tab, which
open behind it. The link expires (30 minutes by default) or when they tap
Done. It binds to `127.0.0.1:8793` (`surfaces.browser_view.port`) and stays
off until `surfaces.browser_view.url` is set:

```bash
sudo apt install xvfb        # optional; without it the browser runs headless
tailscale serve --bg --https=8449 http://127.0.0.1:8793
herald config set surfaces.browser_view.url https://<machine>.<tailnet>.ts.net:8449
herald services install && herald services enable
```

With `x11vnc` and `novnc` installed (`sudo apt install x11vnc novnc`), a
login link opens a live remote screen of the browser instead of the polled
screenshot page. The service runs x11vnc on the Xvfb display
(127.0.0.1:5993) and websockify (127.0.0.1:6093), which serves the noVNC page
and admits a connection only with a token `herald browse login` wrote. Mount it
under the same URL:

```bash
tailscale serve --bg --https=8449 --set-path /vnc http://127.0.0.1:6093
```

The display is portrait (`browser.screen`, 820x1180) because the person
signing in is usually on a phone.

As with the secret page, never put it behind `tailscale funnel`: whoever opens
a live link is driving a browser that may be signed in to the user's accounts.

Chromium's sandbox is off (`browser.sandbox: false`) because Ubuntu 23.10 and
later block the unprivileged user namespaces it needs unless an AppArmor
profile allows them. Installing such a profile for the Chromium binary and
setting `browser.sandbox` to true turns it back on.

## Filling on a laptop's browser

A remote workspace fills applications in a dedicated Chrome profile on
another machine, so the person reviews and submits in a native window instead
of the live screen. Configure it under `browser.remote`, keyed by workspace
name (`lib/herald/browser_remote.py` documents the fields):

```bash
herald config set browser.remote '{"macbook": {"ssh": "macbook", "remote_port": 9333, "local_port": 9390}}'
herald apply fill <url> --workspace macbook
```

The first use starts Chrome on that machine over SSH with `open -g` (macOS),
remote debugging bound to its loopback, and a separate profile under
`~/Library/Application Support/Herald Chrome`, then forwards the port with
`ssh -L` and minimizes the window. Tabs open in the background and are never
raised, so filling does not take focus. A remote workspace is never chosen
automatically, never counts toward `max_workspaces` and sends no review group:
the forms wait in that browser. Cookies stay on that machine. The machine must
be awake; an unreachable one fails the fill without changing anything.

## Application browser recovery

Managed workers and group review currently require Linux with systemd.
Other platforms retain the original default browser and checkpointed filling.

Application workers are separate `herald-browser-worker@<workspace>.service`
instances. Each owns its profile, display and Chromium process. The review
HTTP controller (`herald-browser-review.service`, localhost 8794 by default)
can restart without killing those browsers. Install and enable it alongside
the original browser service. On a Tailscale Serve installation, add:


```bash
tailscale serve --bg --https=8449 --set-path /groups http://127.0.0.1:8794
```

`herald browse workspaces` lists durable ownership. `herald apply fill` uses
at most `browser.max_workspaces` workers (default two), with at most
`browser.batch_size` applications each (default ten). A verified full group
is sent for review immediately; a shorter final group is handed over at the
end. The review link has an application selector. The person submits through
the employer page and records it with “I submitted this”; Herald never
submits. Finish and close group refuses to discard unsubmitted drafts.
Return for corrections explicitly releases ownership and requires reverification.
Link expiry and controller restarts never release a review reservation.

Checkpoints are append-only in `application_checkpoints` and atomically
written, with fsync, under `$HERALD_HOME/browser/checkpoints`. Attachment
copies are immutable and hash checked. Protected field values are excluded
before a page scan leaves the browser. Authentication remains in protected
profiles; it is not part of application recovery. Review changes are captured
on tab switches and every fifteen seconds while its page is connected.
An unsaved keystroke since the last capture and an expired login may require
the person's hands again. Website draft saving is separate from checkpointing.

Browser identity changes invalidate verified review groups. They require
returning for corrections, recovery and readback verification before a new
review group can be created. `herald apply snapshot` captures open drafts
without navigation. Use `herald apply refill <ids>` for recovery only when
application work is authorized. Identical failures stop after two attempts;
`--retry` is an explicit override after resolving the cause.

`browser.memory_max` configures the original service (default 6G), and
`browser.worker_memory_max` configures each worker (default 3G). Memory
admission checks both machine availability and the worker's own cgroup;
new work pauses at 85 percent of the worker limit. Checkpoint existing drafts
before changing units. `herald services install` reloads units without
restarting the original browser. Never restart it to deploy a review page or
a change to the browse daemon; restart `herald-browse-daemon.service` for the
latter.

## Backups

There are two repositories. The program pushes to the public `herald` repo; the person
(`~/.herald`: config, secrets, ledger, extensions) pushes to the private
`herald-ledger`. What is *not* in either, by design: `facts.db`,
`ledger/raw/`, `ledger/documents/`, `secrets.json`, `projects/*/`.
`ledger/identity/private/` *is* tracked, in the private repo only.

`facts.db` is fully rebuildable from its sources; the documents are not, and
rely on the box's own backups.

## Updating active Telegram work

Text, photos and documents sent in an active topic are steered into its current
run when the selected transport accepts live input. File captions stay with
their archived paths. Albums wait briefly for all parts, then enter together as
one update. Acknowledgement means the update was queued for the engine; it does
not claim that the model has already read the image or interrupted its current
tool call.

Downloads happen before steering. If the active run finishes during a download,
the file request takes the normal next-turn path without downloading again;
it cannot jump into a replacement run. Private attachments stay in the private
scratch directory. If that private session has ended, Herald asks for a resend
rather than archiving them into an ordinary conversation. Replies that target
another session retain their normal routing, and commands retain their normal
handling.

Voice and audio attachments wait for the next turn so Codex gpt-6.3-astra
can receive the original files as local audio. Videos travel as file paths.
Set `engines.delegation.astra_media` to true to authorize a topic without
native media support to use a read-only Astra worker for attachments.
Private conversations never delegate. Dictation stays on the device.

## Other topics

Use `/topic list` to see nonprivate topics in this chat and `/topic show 7`
to inspect one. A single-word name also works. `/topic note 7 message`
leaves a visible note. A turn that runs there reads it at once. Otherwise
the next turn begins with it, even after a restart. Notes have no authority
and cannot wake a conversation. Use `/topic run 7 request`
to start an idle conversation and receive its reply here. Only
`/topic steer 7 update` and `/topic stop 7` interrupt a running turn.
Other controls include `/topic new 7`, `/topic model 7 engine/model` and
`/topic effort 7 high`. A control proposed by a session needs a matching
owner tap within ten minutes. A restart expires those buttons.

## Machines and previews

`herald devices` probes every machine in `devices.machines` over SSH in
parallel (read-only commands, short timeouts) and shows load, memory, disk,
temperature, GPU, running VMs, simulators, emulators and attached phones, plus
claims. `herald devices claim <machine> "<what>" [--exclusive] [--mem GB]
[--hours N]` records an advisory claim in `$HERALD_HOME/run/device-leases.json`;
claims expire, so a dead session never holds a machine. `release <id|machine>`
drops them.

A claim is for continuous use. A task that ends is a job:

```sh
herald devices submit big-box "bake the light" 'cd ~/scene && ./bake.sh' --limit 3h
herald devices submit big-box "render" --file render.sh \
  --stop-when '~/bin/person-is-here' --again --free-for 5m --wake 'check the frames'
herald devices jobs            # waiting, running and the last few that ended
herald devices job <id>        # its end, exit code, duration and the end of its log
herald devices cancel <id>     # a waiting one, or a running one with all it started
```

Jobs run side by side as far as the machine has room (`lib/herald/jobqueue.py`),
so a job says what it needs:

| Option | Meaning | Not given |
|---|---|---|
| `--mem GB` | memory it takes at most | `devices.job_mem_gb` (2) |
| `--cores N` | cores it keeps busy | `devices.job_cores` (2) |
| `--gpu [GB]`, `--no-gpu` | card memory, or the whole card; or none | the whole card, on a machine with one |
| `--about TIME` | expected length | learnt from the last five of that name, else 10 minutes |
| `--exclusive` | runs alone, for measuring time | shared |
| `--priority high`, `low` | other work waits for it; or it can wait | normal |
| `--any-order` | independent of this session's earlier jobs | one session's jobs keep their order and do not overlap |

Memory that a running job asked for counts as taken from its start. Short jobs
go first. A job that has waited for its own length, and at least
`devices.job_patience_minutes`, comes before them, and nothing starts that would
make it wait longer. High priority
goes before all of that, together with what its session submitted before it, and
nothing starts that would delay it. Running jobs are not interrupted, so say
`--about` for a long one. Low priority goes last until it has waited an hour.
`submit legion,mini ...` takes the first machine with room, and `submit any --needs
xcode,gpu ...` the first of those that have it: `linux`, `macos`, `gpu`, or what a
machine lists under `has` in `devices.machines`. `any` leaves out this machine and
one with `jobs: false`. The command must work on each. `herald devices jobs` says why each job waits, for
about how long, and the time jobs waited and ran today (`--days 7` for more).

`herald devices person <machine> "in the headset"` clears a machine for someone
who is using it. Jobs that use the graphics card stop, because a paused process
keeps the card's memory, and run again from their start afterwards; a job that
must not be repeated is submitted with `--once` and ends as `stopped`. Other jobs
pause where they stand and their time limit with them. Nothing else starts. The
sessions concerned are told. What the person is using runs on if it was submitted
with `--with-person` or is named with `--keep <job>`. It ends with `--done`, or
after `--for` (3 hours unless given), and everything goes on by itself. Processes
that were not started as jobs are not touched.

A job holds a claim only while it runs: a shared one, or with `--exclusive` one
that also waits for shared claims. The surfaces daemon
starts and follows jobs, but a job depends on neither the daemon nor the
session that submitted it: it runs under its own small runner on its machine (a
`herald-job-<id>-<attempt>` user unit where systemd lingers, a session of its
own elsewhere). The runner enforces the time limit (`devices.job_limit_hours`
unless given) and the stop rule. The command and the check pass the same guard
as a session's own commands, when they are submitted.

`--stop-when` names a command on that machine that exits 0 while a person needs
it and 1 while they do not. The job then does not begin, or stops within a few
seconds. With `--again` it keeps its place and later runs again from its start,
so such a command must be safe to repeat. Any other exit is a broken check;
three in a row end the job as failed, with what the check said.

`--wake` continues the conversation that submitted it when it ends, as `herald
wait` does ([delegation.md](delegation.md#waiting-without-a-model)).

The states are `queued`, `starting`, `running`, `cancelling`, and the ends `done`
(exit 0), `failed`, `timeout`, `cancelled`, `stopped` (by the check) and `lost`: the
machine restarted or the runner was killed, so nobody knows. A machine that does
not answer changes no state; the job says since when and is looked at again. Its
directory on the machine, `~/.local/state/herald-jobs/<id>-<attempt>`, holds the
full log for 30 days. Cancel also finds what a job detached, by its unit or, where
there is none, by the `HERALD_JOB_RUN` it inherited. macOS hides that variable for
Apple's own binaries, so a detached one of those can survive.

`herald preview start <dir|port> --name <name>` serves a directory (a transient
`herald-preview-<name>` user unit) or exposes a local port with
`tailscale serve` on an HTTPS port from 8470, then loads it in headless Chromium
pinned to this machine's tailnet address. It fails on an HTTP error, a dev
server's host check, or a blank page, and saves a screenshot under
`$HERALD_HOME/run/previews/`. `herald preview list` shows every preview and
every other `tailscale serve` port, so stale ones are visible; `stop <name|port>`
takes one down.

`herald macinstall <path>.app --from <machine> [--to <machine>] [--open]` copies
a Mac app bundle from the machine that built it to the user's Mac
(`devices.test_mac` by default), quits the running copy, moves the old one to
the Trash, installs, clears quarantine and reports the version. An unreachable
target queues the install in `$HERALD_HOME/run/mac-installs.json`; the transient
`herald-macinstall-drain` timer retries every five minutes for 24 hours, sends
the user one message when it lands, and stops itself when the queue is empty.

## GPU wedges

A GPU driver that wedges leaves every process that opens the GPU stuck in
uninterruptible sleep, unkillable, until the machine is reset. On 3 December
2026 that lasted two hours on the Legion before any session noticed.
`herald-gpu-wedge.timer` runs `herald devices watch --notify` every two
minutes: one SSH per Linux machine in `devices.machines` (skip one with
`"gpu_watch": false`), listing processes in state `D` whose kernel wait channel
is `drm_*`, `nvidia*`, `nv_*`, `amdgpu*` or `i915*`. One older than
`devices.gpu_wedge_minutes` (default 5) makes a wedge. The process in
`drm_release`, or else the oldest, is named as the likely cause.

Each stuck process is matched to an owner: a live `herald devices claim` on
that machine whose window covers the process start (the claim's holder), else
the first `devices.unit_owners` rule whose pattern matches its systemd unit,
else unknown. Once per incident the user gets one message with the machine,
how long, the cause and victims with owners, and the machine's
`gpu_wedge_fix` command, and each owning session gets an alert in
`$HERALD_HOME/run/alerts/`. `tools/context_hook.py` adds that alert to the
session's context after its next tool call, once, on Claude and Codex. The
start and end of each incident are journalled; `run/gpu-wedges.json` holds the
open ones. Nothing is rebooted automatically. `herald devices` shows a wedge
in its output too.

A session is identified by `HERALD_SESSION_LABEL`, `HERALD_TOPIC`,
`HERALD_TELEGRAM_TOPIC`, `CLAUDE_SESSION_ID`, `CLAUDE_CODE_SESSION_ID`,
`CODEX_SESSION_ID` or `CODEX_THREAD_ID`, the first one set, which is also what
a claim records as its holder. A unit rule's `owner` is written in the same
form, such as `herald_session_label=<label>`, so the session it names must run
with that variable set.

## Context handoff

With automatic compaction off, a Claude session that fills its context stops
with "Prompt is too long". `tools/context_hook.py` (PostToolUse) reads the
newest usage figure from the transcript's tail and, once at `handoff.warn` and
once at `handoff.urgent` of `handoff.window_tokens`, tells the session to finish
its step and run `herald handoff --brief <file> --name <name>`. That keeps the
brief under `ledger/documents/handoffs/`, starts the successor as a Remote
Control background session told not to load the old transcript, and messages
the user. Telegram topics are told to suggest /new instead, which carries the
last turns over.

## The daily sweep

`herald sweep` (daily at about 10:45 AM through `herald-sweep.timer`, which runs
it with `--notify`) cleans up what is reversible and plainly finished: previews
older than `sweep.preview_days` unless started with `--keep`, `tailscale serve`
ports with nothing listening behind them, browser workers of closed workspaces,
and Docker build cache over `sweep.build_cache_gb` plus dangling images. It
reports, with the command to act, long-running `systemd-run` units on every
Linux machine, VMs, simulators and emulators running with no claim, browser
workspaces open past `sweep.workspace_hours`, Claude sessions idle past
`sweep.idle_session_hours`, and low disk or deep swap. It messages only when
there is something to decide, and journals what it did. `--dry-run` changes
nothing.

`herald-sweep-workers.timer` runs `herald sweep --workers` hourly. It stops
the worker process of any claude.ai session served by `claude remote-control`
that has been idle past `sweep.idle_worker_hours` (default 4) and has no child
process still running. The conversation is untouched: opening it, or sending
it a message, makes the server start a new worker that loads it, in a few
seconds. Those workers otherwise never exit, and each holds 150 to 270 MB and
one of the server's 32 slots. Sessions Herald starts itself (`claude --bg`, or
a terminal session in tmux) have no server to restart them, so the daily sweep
still reports them instead.

## Logs from test builds

`herald-devlog.service` listens on this machine's tailnet address
(`devlog.port`, default 8798). A debug build POSTs plain text to `/log/<app>`
(up to 4 MB) and it is saved under `$HERALD_HOME/run/devlogs/<app>/` with the
time and the sender's tailnet address. `herald devlog url <app>` prints the
address to build in; `herald devlog list` and `herald devlog show <app>
[--last N]` read them. Nothing posted is executed or parsed.
