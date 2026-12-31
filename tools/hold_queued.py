#!/usr/bin/env python3
"""PreToolUse hook for chat sessions: hold a call that was queued behind a
command which has just been moved to the background.

Claude Code runs the calls of one message in order. Moving the first to the
background lets the next run at once, on a file or a build that does not exist
yet. `think._ClaudeCommands` writes the ids of the calls still queued to
HERALD_HOLD_FILE before it asks for the move, and this refuses exactly those.
"""
import json
import os
import sys
import time

REASON = ("Held, not run and not failed: {name} was queued behind a command that has been moved to the background, because the "
          "user wrote or asked for it. That command is still running and its result comes to you by itself. Deal with the "
          "user's message first, if there is one. Then, if this call needs what the command makes, make it again once the command has "
          "finished, unless the user's message changes what is wanted. If it needs nothing from it, make it again now.")


def held(path: str) -> list:
    with open(path) as f:
        return json.load(f)


def main() -> int:
    try:
        call = json.load(sys.stdin)
        path = os.environ["HERALD_HOLD_FILE"]
        if call.get("tool_use_id") not in held(path):
            # A call the model was still writing when the command moved reaches
            # this hook at the moment Herald first hears of it.
            if time.time() - os.path.getmtime(path) > 60:
                return 0
            time.sleep(0.25)
            if call.get("tool_use_id") not in held(path):
                return 0
    except (OSError, KeyError, ValueError):
        return 0  # Never stand in the way of a call it knows nothing about.
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": REASON.format(name=call.get("tool_name") or "this call")}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
