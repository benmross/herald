"""The interface every surface implements.

A surface owns its platform: authorising the person, receiving events,
rendering Markdown, buttons, progress and files, and degrading what its
platform cannot do. The conversation core calls only these methods.

Methods that send return `MessageRef`s and raise `SurfaceError` when nothing
landed; `transient=True` means a retry later may succeed (the durable outbox
uses that). Methods that only decorate (typing, rename, answer) never raise.
"""
from __future__ import annotations

import pathlib
from typing import Callable

from .model import (Address, AgentProgress, Callback, Capabilities, Inbound, MessageRef,
                    Outbound, Progress, SurfaceError, TurnEvent)


class Surface:
    name: str = ""
    capabilities: Capabilities = Capabilities()

    # -- lifecycle ---------------------------------------------------------
    def start(self, ingest: Callable[[Inbound], bool], core) -> None:
        """Run the inbound loop until stopped. `ingest(inbound)` hands each
        event to the core, which journals it and returns False only when it
        could not be saved (the surface should then not acknowledge it).
        `core` gives access to shared state for surfaces that persist a
        cursor with it (Telegram's update offset)."""
        raise NotImplementedError

    def stop(self) -> None:
        pass

    def ready(self) -> str | None:
        """None when this surface can run in this install, else why not."""
        return None

    # -- sending -----------------------------------------------------------
    def chunks(self, markdown: str) -> list[str]:
        """Split a long message into pieces this surface accepts."""
        from .. import tgtext
        return tgtext.chunks(markdown, self.capabilities.max_text)

    def render_progress(self, state: Progress) -> str:
        """A plain rendering, used to tell whether anything changed."""
        return "\n".join([state.anchor, state.header, *state.lines]).strip()

    def render_agent(self, card: AgentProgress) -> str:
        return "\n".join([card.description, card.status, *card.lines, card.report]).strip()

    def send(self, address: Address, out: Outbound) -> list[MessageRef]:
        raise NotImplementedError

    def edit(self, ref: MessageRef, out: Outbound) -> bool:
        """Replace a message's body and buttons (none unless `out.buttons` has some)."""
        raise SurfaceError("edits unsupported")

    def clear_buttons(self, ref: MessageRef) -> bool:
        """Take a message's buttons off, leaving its text."""
        return False

    def delete(self, ref: MessageRef) -> bool:
        return False

    def send_file(self, address: Address, path: pathlib.Path, *, caption: str = "",
                  kind: str = "document", out: Outbound | None = None,
                  blob: bytes | None = None) -> list[MessageRef]:
        """`kind` is document, photo or video; a surface may degrade it.
        `blob`, when given, is the content to send under `path`'s name."""
        raise SurfaceError("files unsupported")

    def typing(self, address: Address) -> None:
        pass

    def answer(self, callback: Callback, text: str | None = None, alert: bool = False) -> None:
        """Acknowledge a tap, optionally with a short toast."""

    def progress(self, address: Address, turn: str, state: Progress,
                 ref: MessageRef | None = None) -> MessageRef | None:
        """Show or update a turn's progress. Returns the message now showing
        it (send when `ref` is None, else edit `ref`); None if nothing landed.
        Raise SurfaceError(transient=True) when a final update should be queued."""
        return None

    def agent(self, address: Address, turn: str, card: AgentProgress,
              ref: MessageRef | None = None, under: MessageRef | None = None) -> MessageRef | None:
        """Show or update a subagent's card. `under` is the turn's progress message."""
        return None

    def turn_done(self, address: Address, turn: str, state: str) -> None:
        """The turn ended (ok, cancelled, failed, or silent: it went well and has
        nothing to tell), whether or not a separate reply carried its answer."""

    def event(self, address: Address, event: TurnEvent) -> None:
        """One event of the turn event stream (model.EVENTS), for a surface
        whose capabilities include `events`. Must not raise or block for long:
        it is called from the thread reading the engine's output."""

    def tool_detail(self, address: Address, turn: str, detail: str) -> None:
        """One structured tool call (JSON, redacted by think.py), for a surface
        whose capabilities include `tool_calls`."""

    # -- conversations -----------------------------------------------------
    def rename(self, address: Address, name: str) -> bool:
        return False

    def set_commands(self, commands: list[dict]) -> None:
        pass

    def unprompted_address(self, purpose: str = "updates") -> Address | None:
        """Where something nobody asked for goes (digests, alerts, questions)."""
        return None

    def address_for(self, key: str) -> Address | None:
        """The conversation a stored topic key belongs to on this surface."""
        return None

    def owns(self, key: str) -> bool:
        """True when this surface adopted `key` from another (the app adopting
        a Telegram topic's key). Adopted keys resolve here first."""
        return False

    def scope(self, address: Address):
        """The namespace message ids are unique in, for reply-to-resume."""
        return address.chat

    def fetch(self, attachment, folder: pathlib.Path) -> pathlib.Path | None:
        """Download an attachment into `folder` (named with today's date)."""
        return None

    def is_private(self, key: str) -> bool:
        """Set by the core: whether a conversation is private, for logging."""
        return False

    def deliver_queued(self, op: str, payload: dict) -> list[MessageRef] | bool:
        """Carry out one durable outbox job written by `queue_*` (see outbox.py)."""
        if op == "send":
            return self.send(Address.from_dict(payload["address"]), Outbound.from_dict(payload["out"]))
        if op == "edit":
            return self.edit(MessageRef.from_dict(payload["ref"]), Outbound.from_dict(payload["out"]))
        if op == "progress":
            ref = self.progress(Address.from_dict(payload["address"]), payload.get("turn") or "",
                                Progress(**payload["state"]), MessageRef.from_dict(payload.get("ref")))
            return [ref] if ref else []
        raise SurfaceError(f"unknown outbox op {op}")
