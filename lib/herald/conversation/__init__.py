"""Herald's conversation core, independent of any one surface.

    core.py      topics, turns, commands, approvals, steering, recovery, dispatch
    working.py   a running turn's progress, rendered by its surface
    pickers.py   model, thinking-level, account and session pickers
    limits.py    usage-limit cards and scheduled continuations
    commands.py  the commands the core answers and the menu surfaces show
    prompts.py   what a turn is told
    daemon.py    the process that runs every enabled surface (bin/herald-telegram)

See docs/surfaces.md.
"""
