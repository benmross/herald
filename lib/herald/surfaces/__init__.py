"""The surfaces Herald talks through, and where unprompted messages go.

    surfaces.enabled    the conversation surfaces this install runs (default ["telegram"])
    surfaces.primary    where digests, alerts, questions and approvals go
    surfaces.fallback   tried in order when the primary cannot deliver

Built-in surfaces live beside this file. An enabled extension may provide one
as `surfaces/<name>.py` defining `SURFACE`, a `Surface` subclass; a built-in
of the same name wins, so an extension cannot replace Telegram or the app.

Every process that sends (the daemon, a cycle, `herald notify`) gets its own
instance from `get()`. A surface whose sends need its running daemon (the app)
forwards them there itself.
"""
from __future__ import annotations

import importlib
import importlib.util
import os
import sys
import threading

from .. import config
from .base import Surface
from .model import (Address, AgentProgress, Attachment, Button, Callback, Capabilities, Inbound,
                    EVENTS, KINDS, Location, MessageRef, Outbound, Progress, ReplyTo, Step, SurfaceError,
                    TurnEvent, split_key)

__all__ = ["Address", "AgentProgress", "Attachment", "Button", "Callback", "Capabilities", "Inbound",
           "EVENTS", "KINDS", "Location", "MessageRef", "Outbound", "Progress", "ReplyTo", "Step", "Surface",
           "SurfaceError", "TurnEvent", "deliver", "enabled", "for_key", "get", "primary", "register", "split_key"]

BUILTIN = {"telegram": "herald.surfaces.telegram:TelegramSurface",
           "app": "herald.surfaces.app:AppSurface"}

_lock = threading.RLock()
_instances: dict[str, Surface] = {}


def enabled() -> list[str]:
    value = config.get("surfaces.enabled", ["telegram"])
    if isinstance(value, str):
        value = [value]
    return [str(v) for v in (value or []) if v]


def primary() -> str:
    value = config.get("surfaces.primary")
    names = enabled()
    return str(value) if value else (names[0] if names else "telegram")


def fallback() -> list[str]:
    return [str(v) for v in (config.get("surfaces.fallback") or []) if v]


def _extension_classes() -> dict:
    found = {}
    try:
        from .. import extensions
        exts = extensions.enabled()
    except Exception:  # noqa: BLE001 -- a broken extension cannot take surfaces down
        return found
    for ext in exts:
        folder = ext.path / "surfaces"
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.py")):
            if path.stem.startswith("_") or path.stem in BUILTIN:
                continue
            found[path.stem] = (ext, path)
    return found


def available() -> list[str]:
    return sorted({*BUILTIN, *_extension_classes()})


def _load(name: str) -> Surface:
    if name in BUILTIN:
        module, _, cls = BUILTIN[name].partition(":")
        return getattr(importlib.import_module(module), cls)()
    ext = _extension_classes().get(name)
    if ext is None:
        raise KeyError(f"no surface named {name}")
    extension, path = ext
    lib = str(extension.path / "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    spec = importlib.util.spec_from_file_location(f"herald_ext_surface_{extension.name}_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    surface = getattr(module, "SURFACE")()
    if not isinstance(surface, Surface):
        raise TypeError(f"{path} SURFACE is not a Surface")
    surface.name = surface.name or name
    return surface


def get(name: str) -> Surface:
    """This process's instance of a surface, created on first use."""
    with _lock:
        if name not in _instances:
            _instances[name] = _load(name)
        return _instances[name]


def register(surface: Surface) -> Surface:
    """Install an instance (the daemon's running one, or a test's fake)."""
    with _lock:
        _instances[surface.name] = surface
    return surface


def reset() -> None:
    """Forget every instance (tests)."""
    with _lock:
        _instances.clear()


def resolves(name: str) -> str | None:
    """None when `name` names a loadable surface, else why not (herald check)."""
    try:
        if name not in available() and name not in _instances:
            return f"no surface named {name}"
        get(name)
    except Exception as exc:  # noqa: BLE001
        return f"{name} does not load ({type(exc).__name__}: {exc})"
    return None


def for_key(key: str) -> tuple[Surface, Address] | None:
    """The surface and conversation a stored topic key belongs to.

    A surface that adopted a key (the app continuing Telegram topics) wins,
    then the surface whose own keys look like this one. Only enabled surfaces
    are asked, primary first."""
    on = enabled()
    names = [n for n in dict.fromkeys([primary(), *on]) if n in on]
    candidates = []
    for name in names:
        try:
            candidates.append(get(name))
        except Exception:  # noqa: BLE001
            continue
    for surface in candidates:
        try:
            if surface.owns(key):
                address = surface.address_for(key)
                if address:
                    return surface, address
        except Exception:  # noqa: BLE001
            continue
    for surface in candidates:
        try:
            address = surface.address_for(key)
        except Exception:  # noqa: BLE001
            address = None
        if address:
            return surface, address
    return None


def address_for(key: str) -> Address | None:
    found = for_key(key)
    return found[1] if found else None


def send_to(key: str, out: Outbound) -> list[MessageRef]:
    """Send to the conversation a topic key names. Raises SurfaceError."""
    found = for_key(key)
    if not found:
        raise SurfaceError(f"no enabled surface has the conversation {key}")
    surface, address = found
    return surface.send(address, out)


def _order(first: str | None = None) -> list[str]:
    names = [first or primary(), *fallback()]
    return [n for n in dict.fromkeys(names) if n]


def deliver(out: Outbound, purpose: str = "updates", *, address: Address | None = None,
            file=None, caption: str = "", file_kind: str = "document") -> list[MessageRef]:
    """Send something nobody asked for: to `address` when given (a turn's own
    conversation), else to the primary surface's place for `purpose`, then
    each fallback in turn. Returns the refs of whichever landed, [] if none.
    Only a scheduled run's output (`herald cycle` sets HERALD_CYCLE for the
    run and everything it starts) that is not addressed to a conversation is
    marked for a surface's inbox (`out.extra["inbox"]`); the app files it
    there as well as in the Updates conversation. A conversation's own files,
    questions and approvals stay in that conversation: the inbox is for the
    final output of scheduled runs, such as scout and the digest."""
    cycle = os.environ.get("HERALD_CYCLE")
    if address is None and cycle:
        out.extra = {**(out.extra or {}), "inbox": cycle}
    order = _order(address.surface if address else None)
    for name in order:
        try:
            surface = get(name)
            target = address if address and address.surface == name else surface.unprompted_address(purpose)
            if target is None:
                continue
            if file is not None:
                refs = surface.send_file(target, file, caption=caption, kind=file_kind, out=out)
            else:
                refs = surface.send(target, out)
            if refs:
                return refs
        except SurfaceError as exc:
            print(f"surfaces: {name} could not deliver ({exc or type(exc).__name__})", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 -- the next surface may still work
            print(f"surfaces: {name} failed ({type(exc).__name__})", file=sys.stderr)
    return []
