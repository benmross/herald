"""`herald surfaces`: which surfaces run, and where unprompted messages go.

Every change is checked before it is written, so the daemon is never told to
run without a surface or to deliver digests somewhere that is switched off:

- `enable` refuses a surface that cannot start here (its `ready()` reason),
  and never changes the primary.
- `disable` refuses the last enabled surface and the primary; choose another
  primary first.
- `primary` refuses a surface that is not enabled; enable it first.

The settings take effect when the surfaces daemon (herald-telegram.service)
restarts; nothing here restarts it.
"""
from __future__ import annotations

import subprocess

from .. import config


def _settings() -> tuple[list[str], str | None, list[str]]:
    config.reload()
    from . import enabled, fallback
    return enabled(), config.get("surfaces.primary"), fallback()


def _ready(name: str) -> str | None:
    from . import get, resolves
    problem = resolves(name)
    if problem:
        return problem
    try:
        return get(name).ready()
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"


def daemon_state() -> str:
    """systemd's word for the surfaces daemon, or 'unknown'."""
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", "herald-telegram.service"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def status() -> dict:
    from . import available, primary
    from .lifeline import wanted
    on, _, fallbacks = _settings()
    rows = []
    for name in dict.fromkeys([*on, *available()]):
        rows.append({"name": name, "enabled": name in on, "primary": name == primary() and name in on,
                     "fallback": name in fallbacks, "problem": _ready(name) if name in on else None})
    return {"surfaces": rows, "primary": primary(), "fallback": fallbacks,
            "lifeline": wanted(on), "daemon": daemon_state()}


class Refused(ValueError):
    pass


def enable(name: str, *, force: bool = False) -> list[str]:
    from . import available, primary
    on, chosen, _ = _settings()
    if name not in available():
        raise Refused(f"there is no surface named {name} (available: {', '.join(available())})")
    if name in on:
        return [f"{name} is already enabled"]
    problem = _ready(name)
    if problem and not force:
        raise Refused(f"{name} cannot start here yet: {problem}")
    changes = {"surfaces.enabled": [*on, name]}
    if not chosen:
        # Unset means "the first enabled one"; keep it where it is.
        changes["surfaces.primary"] = primary()
    config.set_users(changes)
    return [f"enabled {name}" + (f" (it will not start until: {problem})" if problem else ""),
            f"unprompted messages still go to {changes.get('surfaces.primary') or chosen or primary()}"]


def disable(name: str) -> list[str]:
    from . import primary
    on, _, fallbacks = _settings()
    if name not in on:
        return [f"{name} is not enabled"]
    if on == [name]:
        raise Refused(f"{name} is the only enabled surface; enable another first")
    if primary() == name:
        others = [n for n in on if n != name]
        raise Refused(f"{name} is the primary surface; first run `herald surfaces primary {others[0]}`")
    changes = {"surfaces.enabled": [n for n in on if n != name]}
    if name in fallbacks:
        changes["surfaces.fallback"] = [n for n in fallbacks if n != name]
    config.set_users(changes)
    out = [f"disabled {name}"]
    if name in fallbacks:
        out.append(f"removed {name} from the fallbacks")
    if name == "telegram":
        out.append("Telegram's bot stays set up: while it is off, it answers with where Herald is, "
                   "and /telegram there switches back (surfaces.telegram.lifeline)")
    return out


def primary(name: str) -> list[str]:
    from . import primary as current
    on, _, _ = _settings()
    if name not in on:
        raise Refused(f"{name} is not enabled; run `herald surfaces enable {name}` first")
    before = current()
    config.set_users({"surfaces.primary": name})
    return [f"unprompted messages (digests, alerts, questions, approvals) now go to {name}"
            + (f", not {before}" if before != name else "")]


NEXT = ("Takes effect when the surfaces daemon restarts: `herald restart herald-telegram.service` "
        "(it runs `herald check` first). From inside a conversation turn, add --defer.")
