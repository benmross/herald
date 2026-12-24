#!/usr/bin/env python3
"""The one command tool of a read-only Claude worker: an MCP server on stdio
around lib/herald/look.py. think.py names it in --mcp-config for such a worker
and nobody else."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
from herald import look  # noqa: E402

TOOL = {"name": look.TOOL, "description": look.DESCRIPTION,
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "inputSchema": {"type": "object", "required": ["command"], "additionalProperties": False, "properties": {
            "command": {"type": "string", "description": "e.g. tail -n 50 ~/build/log | grep -i error"},
            "machine": {"type": "string", "description": "a name from devices.machines; default is this machine"}}}}


def answer(method: str, params: dict) -> dict | None:
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                "serverInfo": {"name": "herald", "version": "1"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call" and params.get("name") == look.TOOL:
        given = params.get("arguments") or {}
        try:
            ran, text = look.look(str(given.get("command") or ""), given.get("machine"))
        except Exception as exc:  # noqa: BLE001 -- the worker is told; the server stays up
            ran, text = False, f"{type(exc).__name__}: {exc}"
        return {"content": [{"type": "text", "text": text}], "isError": not ran}
    return None


def main() -> None:
    for line in sys.stdin:
        try:
            ask = json.loads(line)
        except ValueError:
            continue
        if "id" not in ask:
            continue  # a notification
        result = answer(ask.get("method") or "", ask.get("params") or {})
        reply = {"result": result} if result is not None else {"error": {"code": -32601, "message": "not available"}}
        print(json.dumps({"jsonrpc": "2.0", "id": ask["id"], **reply}), flush=True)


if __name__ == "__main__":
    main()
