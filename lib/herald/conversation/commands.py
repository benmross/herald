"""The commands the conversation core answers itself, and the menu surfaces offer.

Surface-neutral: a command is the first word of a message, `/word` or
`/word@botname`. Telegram autocompletes them from `set_commands`; the app shows
the same list.
"""
from __future__ import annotations

import re

from .. import config, tgcommands, think


def interactive_tools(engine):
    """Choose the tool policy the selected adapter can enforce.

    Kiro loads skills through its guarded profile and uses Herald's shell
    commands for browsing. Its adapter deliberately rejects Claude-only tool
    names and command-pattern restrictions rather than granting extra tools.
    """
    tools = ["Read", "Write", "Edit", "Glob", "Grep", "Bash"]
    if engine != "kiro":
        tools += ["Skill", "WebSearch", "WebFetch"]
    return tools


# Topic choices override the same provider/model settings used by cycles.
# Provider-specific model shortcuts are explicit choices, never defaults.
# Every other command still works when typed. Topics and these three are all
# most people should need, so they are all the default menu offers;
# telegram.command_menu "full" adds the rest for someone who uses them.
MENU = (("new", "Fresh conversation that sees the last few messages"), ("stop", "Stop what I'm doing"),
        ("private", "Private conversation, nothing saved"),
        ("help", "How to use these commands"))
FULL_MENU = (*MENU,
             ("topic", "Inspect, message or control another topic"),
             ("files", "Notes every new session of this topic starts with"),
             ("resume", "Restart a Claude session by name, or continue a saved one"),
             ("app", "Continue this conversation in the Claude app"),
             ("update", "Update Herald to the latest release"),
             ("obligations", "What you owe and this week's deadlines"),
             ("usage", "Subscription usage and reset times"),
             ("account", "Show or switch this conversation's account"),
             ("accounts", "Same as /account"),
             ("models", "Choose model and thinking level"),
             ("effort", "Thinking level"),
             ("low", "Thinking: low"), ("medium", "Thinking: medium"), ("high", "Thinking: high"),
             ("xhigh", "Thinking: extra high"), ("max", "Thinking: max"), ("ultra", "Thinking: ultra"),
             ("claude", "Switch to Claude (new conversation, keeps a summary)"),
             ("codex", "Switch to Codex (new conversation, keeps a summary)"),
             ("kiro", "Switch to Kiro (new conversation, keeps a summary)"),
             ("fable", "Claude Fable, same conversation if on Claude"),
             ("opus", "Claude Opus, same conversation if on Claude"),
             ("sonnet", "Claude Sonnet, same conversation if on Claude"),
             ("compact", "Shrink this conversation, keep going"),
             ("context", "What this topic is using and remembering"),
             ("debug", "Technical report: tokens, timing, session id"),
             ("session", "Same as /debug"),
             ("clear", "Forget this conversation, keep settings"),
             ("reset", "Same as /clear"))
MODEL_COMMANDS = {"/fable": "fable", "/opus": "opus", "/sonnet": "sonnet"}
ENGINE_COMMANDS = {"/claude": "claude", "/codex": "codex", "/kiro": "kiro"}
# Per-topic thinking level, for either engine: `/effort high`, or the level
# as its own command. None means the engine's configured default.
EFFORT_COMMANDS = {f"/{level}": level for level in think.EFFORTS}
EFFORT_COMMANDS["/effort"] = None
# Answered by this process from `runs`, never by a model: asking how big the
# context is should not itself grow the context, or wait behind the turn it is
# asking about. /context is the plain summary; /debug the technical report.
DEBUG_COMMANDS = ("/debug", "/session", "/context")
# The open obligations and this week's deadlines, read straight from the
# ledger. Asking what you owe should not cost a model turn.
OBLIGATION_COMMANDS = ("/obligations",)
# The command guide, also pinned when setup pairs the bot. Answered here.
HELP_COMMANDS = ("/help", "/start")
# Built-in commands the core answers itself. Extensions register query
# commands separately; unknown slash words are refused before reaching a model.
SESSION_COMMANDS = ("/new", "/clear", "/reset", "/stop", "/private", "/resume", "/app")
# These commands ask the selected engine to carry out a documented workflow.
# Keep the original message for history and add these instructions to its turn.
PROMPT_COMMANDS = {
    "/update": """The user requests updating this Herald install to the latest tagged release.
Load the herald-self skill, then run `herald mode` and `herald update --check`.
If this is a tracking install and a release is available, explain the target
version briefly and run `herald update` to install it. This command is the user's
request to update; use the standard updater rather than editing the checkout
or installing from main. It handles dependencies, migrations, regenerating
CLAUDE.md, syncing skills, checks and a deferred restart after active turns end.
`herald update` also fast-forwards every installed extension that is its own
repository, in every install mode; report which updated, which were current,
and any it left alone because they were edited here. If the program is already
current, say so and still run `herald update` for the extensions. Fork and
maintainer installs do not take program updates; report their mode and any
available release, without switching modes or cutting a release, and still run
`herald update` so the extensions update. If local changes, connectivity, permissions or checks block the
update, report the exact problem and preserve the checkout and personal data.
Never reset, discard edits, force a merge or bypass a failed check to update.
Verify the installed version after success, record the outcome in the ledger,
and tell the user whether the deferred restart is still pending.
""",
}
COMMANDS = ("/topic", "/files", *SESSION_COMMANDS, *MODEL_COMMANDS, *ENGINE_COMMANDS,
            *EFFORT_COMMANDS, *DEBUG_COMMANDS, *OBLIGATION_COMMANDS, *HELP_COMMANDS,
            *PROMPT_COMMANDS, "/models", "/usage", "/account", "/accounts")


def command_menu(setting: str, extension_commands) -> list[dict]:
    """What a surface offers as its command menu (Telegram autocompletes it).
    Extensions declare no descriptions, so an extension command is labelled
    with where it came from."""
    if setting != "full":
        return [{"command": c, "description": d} for c, d in MENU]
    return ([{"command": c, "description": d} for c, d in FULL_MENU]
            + [{"command": name.lstrip("/"), "description": f"From the {cmd.extension} extension"}
               for name, cmd in sorted(extension_commands.items())])[:100]


def command_word(text: str) -> str:
    """The command a message is, or "" if it is not one: the first word,
    lower-cased, without a `@botname` suffix, and only if the core knows
    it. `/effort high` and `/codex gpt-6-astra` carry an argument, which is
    why this looks at the first word rather than the whole text."""
    word = (text or "").strip().split(None, 1)[0].lower().split("@")[0] if (text or "").strip() else ""
    return word if word in COMMANDS else ""

# Commands the engine itself answers, which the core passes through.
# Anything else shaped like a command and unknown to both is refused here: a
# mistyped /new used to be sent into the topic's session, and answering it
# meant loading a context of several hundred thousand tokens for nothing.
ENGINE_COMMANDS_PASSED = ("/compact",)


def unknown_command(text: str) -> str:
    """The slash word a message starts with, if nothing would answer it.

    Only a bare word counts (`/nwe`, `/nwe@bot`), so a message that starts
    with a path such as `/home/x` is still ordinary text. Skill names stay
    valid, since a session can be pointed at a skill by its name."""
    first = (text or "").strip().split(None, 1)[0] if (text or "").strip() else ""
    word = first.lower().split("@")[0]
    if not re.fullmatch(r"/[a-z0-9_-]+", word) or word in COMMANDS or word in ENGINE_COMMANDS_PASSED:
        return ""
    if word in tgcommands.commands((*COMMANDS, *ENGINE_COMMANDS_PASSED)):
        return ""
    skills = {d.name.lower() for base in (config.ROOT / ".claude" / "skills", config.ROOT / ".agents" / "skills")
              if base.is_dir() for d in base.iterdir()}
    return "" if word[1:] in skills else word

