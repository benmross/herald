"""Keep an interactive Claude parent available for messages during delegation."""
import json
import sys


def background(event):
    args = event.get("tool_input")
    if (event.get("tool_name") not in ("Agent", "Task") or event.get("agent_id")
            or not isinstance(args, dict) or args.get("run_in_background") is True):
        return None
    # Change scheduling only. Leave the permission decision to the normal hooks.
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "updatedInput": {**args, "run_in_background": True}}}


if __name__ == "__main__":
    change = background(json.load(sys.stdin))
    if change:
        print(json.dumps(change))
