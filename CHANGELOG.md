# Changelog

What each release changed, from the commit messages. `herald update` shows the entry for whatever it is about to install.

## Unreleased

### Upgrading

- A Telegram-only install needs no action. Telegram stays the enabled and primary surface, topics keep their keys and sessions, and replies v0.6.0 had queued are moved to the new outbox and delivered (migration 0015; the surfaces daemon also applies it on start). `lib/herald/tgoutbox.py` remains as a shim for code that imported it.
- To try the Herald app beside Telegram: `herald app setup`, restart, pair. See "Switching to the app" in docs/app.md. The iPhone and Mac app is not in this repository and has no public download yet.
- Any number of topics can run at once. `telegram.max_parallel_turns` is no longer read.
- A worker started without flags now has the main session's tools, shell and web included, and no directory to edit. `--read-only` restricts one. Set `engines.delegation.allow_writes` to false to keep every worker read-only.
- The systemd unit changed its memory limits: run `herald services install` once if `herald check` says the installed copy differs.

### Features

- Talk to Herald through surfaces: Telegram and the Herald app share one conversation core, and an extension can add another
- Serve the Herald app from the surfaces daemon over HTTPS on the tailnet, with history imported from Telegram
- Give the turn event stream everything the timeline client renders from
- Serve the timeline client's pairing, context, controls, inbox and queue
- Add a guided switch to the app that leaves Telegram running (`herald app setup`, `herald surfaces`)
- Split work between managed workers that run at the same time, follow them as conversations, and queue heavy jobs on your other machines (docs/delegation.md)
- Wait for a job, a process or a log line without a model watching it (`herald wait`)
- Send app alerts through a relay that cannot read them (relay/), for apps signed by someone else
- Pair app devices with a one-time code (`herald app pair`), so no install needs an address list

### Bug fixes

- Keep a v0.6.0 Telegram install working through the update, with no action
- Keep the app's device pins and TLS key secret when an install replaces the shipped secret paths

## v0.6.0: 8 December 2026

### Features

- Approved calendar deletes, extension buttons, idle rotation and collector cadence
- Trim Telegram turns too, and let /app move a topic into the Claude app
- Document the Herald session profile and the brain's starting permission mode
- Give the Claude sessions Herald starts Herald's own prompt, tools and skills
- Restart a stopped Herald-started Claude session by name from Telegram
- Stop idle Remote Control workers hourly instead of asking which to kill
- Let gwrite's Drive and Docs writes reach a second Google account, logged
- Quote the replied-to message in a Telegram turn's prompt
- Tell the owning session and the user when a GPU driver wedges
- Let test builds post their logs to Herald instead of the user pasting them
- Check public-facing text against its real reader before publishing
- Sweep daily for what finished work left running
- Let sessions claim a project's release so two cannot publish at once
- Tell a session when its context is nearly full, and give it a way to hand off
- Give session-made browser workspaces a way to close
- Install test builds on the user's Mac in one step, queueing while it sleeps
- Show sessions every machine's state, let them claim one, and check previews before sending
- Deliver files where the user reads, not as a path on the server
- Record what is sent to and received from Telegram, and stop two tests depending on where they run
- Draw WebGL on the GPU in the clean browser when the machine has one
- Rebuild herald browse around one daemon, owned tabs and a janitor
- Let long agent work run as sessions the user can watch and steer
- Send new Claude conversations to the account with the most absolute room
- Let a tapped approval cover a repeated action until a stated time
- Align individual Claude accounts with a chosen quota anchor schedule
- Confirm Claude account moves and budget cold resumes before continuing
- Write for the artifact's reader, and catch the commonest slip in herald prose
- Show /new and /clear as separate scenes in the Telegram tour
- Let /new keep the last few turns; /clear and /reset still forget
- Add a setup preview that walks every page and changes nothing
- End setup with an animated tour of Telegram topics and commands
- Teach the Telegram commands once, in a pinned guide and /help
- Show real numbers in /context and the value behind a default level
- Say what a topic runs on and what each settings change keeps

### Bug fixes

- Restart through the supervisor when it runs without the container flag
- Keep file sends in the right chat, and honor a reminder at an event's start
- Stop the thinking-header tests failing on fresh CI runners
- Start claude.ai sessions in Herald's permission mode, not Manual
- Label the hourly worker check as itself in the journal, not as the daily sweep
- Hold a Claude turn's result until the model has read every steer
- Keep one copy of each project per machine, after finding six Emulsion and five Bubble Wrap folders on one Mac
- Let the copy guard recognise the user's own tailnet machines by short name
- Keep a tmux pane alive when the kernel kills one process in it for memory
- Say a turn is thinking when it is, instead of "nothing new"
- Give a question's answer only to the session that asked it
- Restart the Remote Control host when Claude Code updates under it
- Send a Claude thinking block that carries words, instead of dropping it
- Background sessions: put the variadic --add-dir before single-valued options
- Preserve cached Claude conversations when account moves are disabled
- Keep attachment content visible when Telegram omits Markdown blocks
- Keep Claude quota usable without repeatedly rebuilding conversation caches
- Recover interrupted Telegram work without losing native sessions or repeating completed answers

## v0.5.1: 16 November 2026

- Do not greet a nameless user as "the user" on setup's last page
- List the published iOS extension in the catalog and README

## v0.5.0: 16 November 2026

- Name the Compose project, and fix two things a container test found
- Remove ntfy: Telegram is the only notification channel
- Treat Telegram as the main surface, and route every notice through it
- Draw the line between core and extensions, and offer extensions in setup
- Add a social preview image and tighten the installer's PATH warning
- Make the Docker healthcheck notice what actually breaks
- Restyle setup and the installer to match the brand
- Give Herald a brand and a README a newcomer can scan
- Give Telegram update requests the explicit release workflow instead of rejecting the command

## v0.4.8: 16 November 2026

- Help tracking installs report upstream problems instead of leaving them to ask elsewhere
- Allow draft revisions through the logged Google write path without creating duplicates
- Let paused tasks wait for a cheaper model on the same provider
- Close every page after a model choice so unused pickers cannot switch the topic
- Type pattern answers as words and pick the right dropdown's options
- Show each topic's engine without relying on restricted Telegram icons
- Upload the resume chosen for each application, not always the main one
- Fill applications in a background Chrome on the user's laptop
- Keep Kiro Telegram turns from failing on Claude tool names
- Join Kiro observatory captures to sessions and keep tests out of live traces
- Make Kiro skill guard tests independent of installed setup
- Keep Kiro effort selection and interrupted credit accounting accurate
- Add native Kiro capacity without weakening model choice or tool guards
- Fix the Telegram bridge crashing on every start since the outbox change
- Preserve completed Telegram replies through outages instead of dropping them
- Show stalled Telegram turns as stalled, and stop repeat notifications
- Add `herald cf`: Cloudflare's cf CLI with the stored API token
- Allow catch-all mail to reach an existing local mailbox after approval
- Make browse snapshots shorter, start the server reliably, wait out collectors
- Give herald browse element refs and batched steps over a held connection
- Continue the same session when a limit card goes unanswered
- Drop a reply the prose hook sends back instead of delivering it too

## v0.4.7: 11 November 2026

- Give both engines free public-web retrieval for opportunity discovery
- Let interrupted Telegram tasks wait for a quota recovery choice
- Let Scout read private opportunity leads outside the inbox
- Honor Telegram-addressed stop commands without invoking a model
- Keep Scout from crashing after useful work or on malformed input
- Keep malformed source links from aborting calendar syncs
- Queue sessions stopped before automatic continuation was loaded
- Continue a Telegram turn after the usage limit that stopped it resets
- Accept model weekly quotas when Claude omits the only suffix
- Stop repeated usage failure alerts when Claude loses its subscription login
- Stop a leftover Monitor from holding an answered turn open
- Let an extension take over reading event mail from scout
- Append tool progress to mid-turn replies to avoid duplicate notifications
- Prevent process polling from matching its own waiting shell
- Let screenshots and file albums update the turn already doing the work
- Keep Claude tool results and steering inside the response they belong to
- Explain session activity without treating bookkeeping as work
- Make session behavior inspectable without stripping tool evidence
- Let an install offer every Telegram command in autocomplete
- Keep the bridge tests from following the machine's Auto setting
- Store calendar times in the user's timezone so feed events read correctly
- Make topics the conversation and keep subscription windows useful
- Preserve reader corrections and bind cached interpretations to their sources
- Show the typing indicator in a Telegram forum's General topic
- Keep current conclusions ahead of archived work in context retrieval
- Keep fresh session facts after the reusable instruction prefix
- Keep startup instructions compact enough to reach both engines in full
- Stop redacting place names and domains from the search index
- Fit the session handoff to how sessions are actually resumed
- Keep background task notices out of session handoffs and search
- Give a new session the handoff when it is started on purpose

## v0.4.6: 30 October 2026

- Cancel a calendar event that has empty fields
- Flag dates that recent mail may have changed
- Retire a dated item when its feed stops carrying it
- Make topic packets answer the question and shrink what every run loads
- Search what Herald has written and been told, and pass work between sessions
- Read each email once and let the calendar alone say what is scheduled
- Stop change history growing faster than the data it describes
- Keep compact context useful without repeated scans or clock-only updates
- Replace repeated context discovery with bounded topic and status retrieval
- Recover source gaps without blocking conversations or repeating quiet history
- Track substantive memory revisions so updates cannot disappear between turns

## v0.4.5: 29 October 2026

- Let sessions ask topic-bound questions without new action handlers
- Preserve Google sync positions after incomplete reads
- Keep mailbox access and drafts independent of Gmail forwarding
- Scan untracked files for personal data, not only tracked ones
- Push the ledger from the dawn cycle itself, and keep it out of the digest
- Delete stale per-application identity answers instead of hiding them
- Get Workday drafts back after a session expires
- Fill complete packets straight away, and fix the Ashby gaps that blocked them
- Keep a personal name out of packet comments
- Review applications as packets on a desk instead of as live tabs
- Clean up skipped browser fixtures and run Chromium recovery tests in CI
- Preserve default browser support where managed worker services are unavailable
- Remove stale application readiness when a browser generation changes
- Share the review runtime across browsers and reject unverified attachment versions
- Keep password manager errors separate from browser ownership failures
- Revoke old screen sessions before returning browser control to automation
- Keep browser fixtures isolated and prove account leases recover from process loss
- Checkpoint application edits and hand verified groups to an independent review browser
- Protect browser workspaces with durable review ownership and process leases
- Preserve one education entry across Workday tenant variants
- Handle lazy application choices and date segments accurately
- Make application readiness depend on a completed form
- Keep a reason for every Scout posting decision

## v0.4.4: 26 October 2026

- Separate conversation answers from permission to perform an action
- Approve the complete literal text before opening a GitHub issue
- Let enabled extensions answer Telegram queries without a model turn
- Refuse invalid task write tiers before touching Google
- Require explicit user requests for task completion and new lists
- Resolve the "primary" calendar alias before checking its role
- Keep row ids out of what the user reads
- Keep events off calendars when the user already displays them elsewhere
- Keep Google Tasks facts consistent with deletions and successful writes
- Finish updates with imports from the release now on disk
- Do not end a resumed turn on a notification left by the last one
- Never attach the resume twice
- Give a profile link only to fields that ask for one
- Sign back into Workday through its login page, and find its start chooser anywhere
- Stop reading application confirmations as rejections
- Filter OSM tags in C++ before Python sees them, and resolve names to the closest match
- Add herald places: a local OpenStreetMap index for "what is near, and open"
- Size the live view to the viewer's window, and snapshot forms before a restart
- Add the herald-apply skill, and let browse fields see shadow DOM
- Mark applications submitted or rejected from their mail
- Add herald apply: fill job applications from an answer bank, never submit
- Let an apply button that opens a form through the submit guard
- Re-tag form fields when a page re-renders and drops their handles
- Open sign-in links on a live remote screen when noVNC is installed
- Keep the browser view alive when a frame fails
- Watch pages until an opportunity opens, and push the moment one does
- Add herald browse: one real browser on the server, a skill for it, and a phone view for sign-ins
- Refuse mistyped Telegram commands; accept an idle Claude session window

## v0.4.3: 21 October 2026

- Commit before writing through a second connection

## v0.4.2: 20 October 2026

- List the published extensions in the README
- Keep generated release headings consistent with the writing rules

## v0.4.1: 20 October 2026

- Warn before subscription limits leave upcoming work without capacity
- Route files and approvals into the General topic instead of Updates
- Pull requests go through a tap, and every tap lands in the topic that asked
- Add a Slack collector that reads the user's own workspaces with a user token
- Extensions say what setup needs, and the publish check insists on it
- Take the user's location from Telegram, and age fixes from their timestamp
- Give every enabled extension command a launcher in ~/.local/bin
- Ask the mode at commit time, and never tag a release whose commit failed

## v0.4.0: 18 October 2026

- Ask an extension's settings at install, and say how from Telegram
- Report a ledger backup that has stopped reaching its remote
- Install, update and vet extensions published as their own repos
- Drop fuzzy title matching; a model now owns near-duplicate decisions
- Match event titles by shared words, so near-identical names stop duplicating
- Print clock times in the user's format, set by time_format
- Take secrets from the phone through a one-time page, never through a model
- Route Telegram file sends to the topic that asked, and say that files can be sent
- Scout reads every message whole, with its pictures
- Add private sessions that can read everything and save or change nothing
- Give Sheets writes a logged door in gwrite
- Send what Claude says between tool calls as separate Telegram messages
- Show the terminal resume command in /debug and herald session
- Let each install choose its providers without a Claude dependency
- Close steering immediately when a user stops an active turn
- Let Telegram steer active Codex turns through the first-party app server
- Keep model and thinking selections in their original Telegram picker
- Offer model-specific thinking levels after Telegram model selection
- Expose both CLI model catalogs and per-topic selection in Telegram
- Keep Codex context when resuming with extra workspaces
- An extension can add a red action, behind the same tap

## v0.3.2: 7 October 2026

- The README leads with a quick start and says each thing once
- Herald runs in a Docker container, with a supervisor in place of systemd
- A fresh install ends on commands that work, and says so when nothing can be scheduled

## v0.3.1: 7 October 2026

- A reply to a message from an earlier conversation resumes that conversation
- The watchdog no longer reports a rule the user lifted as a broken guard
- Skills, cycle prompts and docs are rewritten without the patterns the prose check looks for
- The constitution is rewritten in the style it asks sessions to write in
- A reply is linted for machine-prose patterns as the turn ends, and rewritten once if it has them
- A reply given before background work lands is delivered, not left in the progress block
- herald find: locate, minus what has gone since the nightly index

## v0.3.0: 4 October 2026

- Safety is Herald's, not the engine's; root goes through a tap on a bot no session can reach
- Use a placeholder fact id in amber's refusal example
- An ignored calendar is ignored everywhere, not in one snapshot section
- Dates go on the calendar; the obligation list holds only open loops, and nothing enters it silently
- The progress block no longer repeats the reply underneath it
- Mail Herald writes carries an HTML part, so Gmail does not hard-wrap it
- Gmail drafts can carry attachments
- Sessions can write the ledger again
- A turn waits for its background tasks before it answers
- Cycles act on what they read, through a narrow amber door
- herald notify --file: a document arrives on the phone, not on the server

## v0.2.0: 22 September 2026

- Setup, doctor and the install docs know about the second engine
- The guard now reads a -c script that contains a semicolon
- Codex is a second engine, chosen per run, never a fallback
- Video goes as video, so it plays where it lands
- An image answers the topic that asked for it
- Herald can send images to the user, not just words
- Drive uploads can convert to a native Google file
- A message Telegram cut in half is one turn again
- A think ceiling of 0 means no absolute ceiling

## v0.1.9: 14 September 2026

- A quiz no longer eats the message that was not an answer
- Quizzes that answer without a model, and one turn per multi-file message
- Sessions answered from shortened copies, and paid for it in round trips
- The autonomy tiers were three colours over prose; make them structure
- A conversation could not see the world move underneath it
- Latency was never measured, so it was optimised by guesswork

## v0.1.8: 10 September 2026

- Setup reads like it was written for the person doing it, and does not lag
- The tracking hook decides at commit time, not at install time

## v0.1.7: 10 September 2026

- Three things the first outside install tripped on

## v0.1.6: 10 September 2026

- The installer checked venv support on the wrong interpreter

## v0.1.5: 10 September 2026

- Preflight tells WSL2 the truth about systemd
- The tracking guard no longer depends on one wizard screen having been seen
- A fresh install starts at a release, and the timezone guess actually runs
- The terminal wizard could not be left mid-step
- What a full rehearsal of a fresh install found

## v0.1.4: 10 September 2026

- Where to run it, and the login constraint that decides the answer

## v0.1.3: 10 September 2026

- A checkout is not an install, and now a test knows the difference

## v0.1.2: 10 September 2026

- Two bugs in the update path, both found by rehearsing one

## v0.1.1: 10 September 2026

- Nothing ever created the ledger symlink

## v0.1.0: 10 September 2026

- Two docstrings named the maintainer
- Three modes: follow upstream, own the program, or be upstream
- Progress: stop dropping text, and stop asking for more of it
- status: tell a retired collector apart from a broken one
- Telegram: a live transcript instead of status pings, and Markdown that renders
- Remove the authenticated Canvas reader
- Anchor the login needle on home directories, not on any slash
- Fix the check that failed the public repo's first CI run
- The last things that only made sense in one place
- Herald
