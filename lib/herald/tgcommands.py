"""Deterministic, query-only slash commands supplied by enabled extensions.

Handlers are trusted installed code, not sandboxed plugins. The bridge checks
the sender before invoking one and provides a query-only database connection.
This registry has no access to Telegram approval callbacks.

Extensions may also handle taps on their own inline buttons
(`telegram_callbacks.py`, below). Those taps are namespaced under
`x:<extension>:` so they can never reach approve:, root or any other
built-in callback.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from dataclasses import dataclass
from typing import Callable

from . import extensions


@dataclass(frozen=True)
class Command:
    extension: str
    handler: Callable


_registry: dict[str, Command] | None = None


def word(text: str) -> str:
    first = text.strip().split(None, 1)[0].lower().split("@")[0] if text.strip() else ""
    return first if re.fullmatch(r"/[a-z][a-z0-9_]{0,31}", first) else ""


def commands(reserved=()) -> dict[str, Command]:
    """Load once per bridge process. Conflicting names are refused for everyone."""
    global _registry
    if _registry is None:
        found, conflicts = {}, set()
        for ext in extensions.enabled():
            path = ext.path / "telegram_commands.py"
            if not path.is_file():
                continue
            lib = str(ext.path / "lib")
            if lib not in sys.path:
                sys.path.insert(0, lib)
            try:
                spec = importlib.util.spec_from_file_location(
                    f"herald_ext_telegram_{ext.name}", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                declared = dict(getattr(module, "COMMANDS", {}))
            except Exception as exc:
                print(f"telegram: {ext.name} commands did not load ({type(exc).__name__})",
                      file=sys.stderr)
                continue
            for name, handler in declared.items():
                if not isinstance(name, str) or word(name) != name or not callable(handler):
                    print(f"telegram: invalid command in {ext.name}", file=sys.stderr)
                    continue
                if name in reserved or name in conflicts:
                    print(f"telegram: {ext.name} cannot register reserved command {name}",
                          file=sys.stderr)
                    continue
                if name in found:
                    found.pop(name)
                    conflicts.add(name)
                    print(f"telegram: duplicate command {name}; neither extension may use it",
                          file=sys.stderr)
                    continue
                found[name] = Command(ext.name, handler)
        _registry = found
    return {k: v for k, v in _registry.items() if k not in reserved}


# --------------------------------------------------------------------------
# Button taps
#
# Every built-in button is one-shot: an approval, an obligation, a quiz
# answer. A persistent control (a checklist ticked over a day, a toggle) needs
# a handler that runs on each tap and can redraw the message, and until
# 8 Dec 2026 an extension had no way to register one. An extension that ships
# `telegram_callbacks.py` with `on_tap(con, payload, message)` now owns every
# callback_data beginning `x:<its name>:`.
# --------------------------------------------------------------------------

CALLBACK_PREFIX = "x:"
_CALLBACK_DATA_MAX = 64   # Telegram's limit, in bytes


@dataclass(frozen=True)
class Tap:
    extension: str
    handler: Callable


_taps: dict[str, Tap] | None = None


def callback_data(extension: str, payload: str) -> str:
    """The callback_data for a button whose tap reaches `extension`'s on_tap."""
    data = f"{CALLBACK_PREFIX}{extension}:{payload}"
    if len(data.encode("utf-8")) > _CALLBACK_DATA_MAX:
        raise ValueError(f"callback data over Telegram's {_CALLBACK_DATA_MAX} bytes: {data!r}")
    return data


def tap_handlers() -> dict[str, Tap]:
    """Load once per bridge process, keyed by extension name."""
    global _taps
    if _taps is None:
        found = {}
        for ext in extensions.enabled():
            path = ext.path / "telegram_callbacks.py"
            if not path.is_file():
                continue
            lib = str(ext.path / "lib")
            if lib not in sys.path:
                sys.path.insert(0, lib)
            try:
                spec = importlib.util.spec_from_file_location(
                    f"herald_ext_telegram_taps_{ext.name}", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                handler = getattr(module, "on_tap")
            except Exception as exc:
                print(f"telegram: {ext.name} button handler did not load ({type(exc).__name__})",
                      file=sys.stderr)
                continue
            if not callable(handler):
                print(f"telegram: {ext.name} on_tap is not callable", file=sys.stderr)
                continue
            found[ext.name] = Tap(ext.name, handler)
        _taps = found
    return _taps


def parse_tap(data: str) -> tuple[str, str] | None:
    """(extension, payload) for an extension's callback_data, else None."""
    if not data.startswith(CALLBACK_PREFIX):
        return None
    extension, sep, payload = data[len(CALLBACK_PREFIX):].partition(":")
    return (extension, payload) if sep and extension else None


def tap_result(answer) -> dict:
    """Normalize what on_tap returned.

    None: nothing to show. A string: a toast. A dict may carry `toast`, `text`
    (the message's new text) and `buttons` (rows of (label, callback_data)
    pairs; an empty list removes them). Absent keys leave that part alone.
    """
    if answer is None:
        return {}
    if isinstance(answer, str):
        return {"toast": answer}
    if not isinstance(answer, dict):
        raise TypeError("on_tap must return None, text or a dict")
    out = {}
    if answer.get("toast") is not None:
        out["toast"] = str(answer["toast"])[:200]
    if answer.get("text") is not None:
        out["text"] = str(answer["text"])
    if answer.get("buttons") is not None:
        rows = []
        for row in answer["buttons"]:
            built = []
            for label, data in row:
                if len(str(data).encode("utf-8")) > _CALLBACK_DATA_MAX:
                    raise ValueError("callback data over Telegram's 64 bytes")
                built.append({"text": str(label), "callback_data": str(data)})
            rows.append(built)
        out["markup"] = {"inline_keyboard": rows}
    return out
