---
name: herald-projects
description: "Start or build a software project for the user under projects/: scaffolding, private GitHub repositories, handing a session link over, asking them to authorise something, committing as you go, and batching work on a remote device. Use whenever they ask you to build something new, or for any multi-step build."
---

# Building things with them

`projects/` is where their code lives. The brain serves sessions out of the
repository root, so a session started from a phone or terminal can `cd`
into a project and work there with the full ledger still one directory up.

**Match the surface to the work.** A chat thread is good for starting something,
checking on it, and answering a question. It is a bad place to review a diff or
approve forty tool calls. When work gets real, scaffold it, then give them the
session link and let them drive it where there is a proper interface.

Starting a project:

1. `mkdir projects/<name>`, `git init`, and write enough that the repository
   explains itself: a README saying what it is for, a `.gitignore`, and the
   smallest thing that runs.
2. `gh repo create <name> --private --source=. --remote=origin --push`.
   **Private unless they say otherwise.**
3. Tell them what you made and where, with the repository URL and the session
   link, in three lines.

**When you need them to authorise something** (an OAuth consent screen, an API
key, a signup, a payment method), send them the URL and say exactly what you
need back. They can open the link and paste the result into the same thread.
Asking for this is a normal part of the work. What you must not do is create
the account yourself, enter credentials, or accept terms on their behalf. Those
are theirs to click.

Do not push to a repository they did not ask you to create, and do not make
anything public.

**Building an iOS app? Load the `ios-apps` skill first.** It carries the whole
path from an idea to an App Store submission, learned by shipping one: the
project layout that does not silently break, how to test and screenshot
without being able to tap anything, which parts of signing work headlessly and
which do not, and the traps that each cost a full build cycle the first time.

**Commit at every milestone. Do not wait for the end.** A long build is the
case where you are most likely to be interrupted (a timeout, a usage limit, a
dropped device), and an interruption should cost the next session minutes.
One run once wrote an entire iOS app, 74 steps of it, and committed nothing. The
continuation had to rediscover what existed by reading the tree, and until it
committed, every line was one stray `git checkout` from gone. `git log` is the
cheapest handoff to your next self.

**Pick the machine, then claim it.** `herald devices` shows every configured
machine in about two seconds: reachable or not, load, memory, disk, temperature,
GPU, running VMs, simulators, emulators and phones, and what other sessions
have claimed. Choose from that and the machine roles in the personal rules; do
not ask the user which device to use. Claim before heavy work:

```bash
herald devices claim legion "Unreal packaging build" --mem 10 --hours 3
herald devices claim legion "GPU render" --exclusive   # nothing else heavy meanwhile
herald devices release <id>                            # when done, and stop what you started
```

Work that ends (a build, a render, a test run) is a job, not a claim:
`herald devices submit <machine> "<what>" '<command>' --limit 2h` queues it
there, runs it detached from your turn and claims the machine only meanwhile.
`herald devices jobs`, `job <id>` and `cancel <id>` follow it. Never build
locks, queues or `nohup` launchers of your own.

Jobs run beside each other when they fit, so say what one needs, or it waits for
nothing:

```bash
herald devices submit legion "compile" 'cd ~/p && make' --no-gpu --mem 3 --cores 8 --about 2m
herald devices submit legion "scene test" './scene.sh' --gpu 3 --mem 6    # GB of card memory; --gpu alone takes it all
herald devices submit legion,mini "unit tests" './test.sh' --no-gpu       # the first with room
```

On a machine with a graphics card a job that says neither counts as using all of
it. Your own jobs run in the order you submitted them; add `--any-order` to one
that does not depend on the earlier ones. Use `--exclusive` only to measure time.
When the user is about to use a machine themselves, such as in a headset, run
`herald devices person legion "in the headset"` first and `--done` afterwards.

A refused claim names the holder: wait, share it without `--exclusive`, or ask.

Claims also cover a project's releases and shared branches. On 3 December 2026
two sessions each published an Android 1.0.4 of the same app within minutes,
each missing the other's changes. Before building a release, publishing or
pushing a branch another session might push, claim it:

```bash
herald devices claim repo:bubble-wrap/release "Android 1.0.6" --exclusive --hours 1
```

**Previews are checked before they are sent.** `herald preview start <dir|port>
--name <name>` exposes it on the tailnet over HTTPS and opens it in headless
Chromium as the user's browser would. It fails on an HTTP error, a dev server's
host check (Vite's `allowedHosts`), or a blank page, and saves a screenshot:
look at it. A dev server that binds the tailnet address itself is checked with
`herald preview check <url>`. Only a passing link goes to the user. Stop the
preview when its work is finished.

**Put test builds on the user's Mac without being asked.** When a Mac app
build is ready for them to try, `herald macinstall <path>.app --from <machine>`
copies it from the build machine, quits the running copy, replaces it, clears
quarantine and reports the version. If their Mac is asleep it queues, installs
within five minutes of it waking (for a day), and tells them when it lands, so
say "queued" rather than asking them to open the lid.

**Test builds report back by themselves.** When the user is testing a build on
a phone or laptop and you need its diagnostics (a reading log, timings, an error
trail), have the debug build POST them to `herald devlog url <app>` (tailnet
only; plain text body up to 4 MB) and read them with `herald devlog show <app>`.
In late November the user pasted one app's log into chat about ten times. Keep
the upload in debug or TestFlight builds only, never in a public release.

**One copy of a project per machine.** On a build machine keep exactly one
folder per project, named after it (`~/Developer/<project>` on a Mac,
`~/Projects/<project>` on Linux), and sync the branch you are building into
it. Do not make `-release`, `-check`, `-ios` or `-v2` copies: by December 2026
one Mac had six Emulsion folders and five Bubble Wrap folders, and a sync with a
different exclusion list can wipe another copy's build outputs. Here, extra
working folders are git worktrees of the one checkout, made only while a branch
is in flight, and removed once it is pushed (`git worktree remove`; stash any
uncommitted changes first). Copies of other people's repositories belong in
`~/archive` once their work is done.

**Batch work on a remote device into one script.** A machine reached over the
network is a round trip away, so build, install, launch, screenshot and fetch as
a single script that runs there and returns one artefact, such as a contact
sheet in place of eight PNGs. Fifteen separate `ssh` calls cost far more wall
clock than the work inside them, and a sleeping lid mid-sequence loses the
whole sequence.
