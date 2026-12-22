"""The one System Note of a host stop, staged from an inbox fact."""

from __future__ import annotations

from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.conversation.inbox_kind import InboxKind
from base.lm.system_note import wrap_system_note
from meiva_meta_harness.domain.inbox import sqlite_store
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    Insert,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.host_write import decide_inbound as _decide_inbound
from meiva_meta_harness.domain.inbox.sqlite_store import HostInboundFact

RESTART_NOTE_PRINCIPAL = OriginPrincipal("system")
_RESTART_NOTE_KEY = "host-restart-interrupted:"
# meiva:note
# A note turn a later restart interrupts gets a note of its own (the agent was resuming work and
# would otherwise sit idle with it unfinished), up to this many notes in a row for one interrupted
# input. Each note needs another restart to interrupt it, so the bound only stops a host that
# restarts on every turn from feeding the agent notes forever.
MAX_RESTART_NOTES_IN_A_ROW = 3


def stop_note_text(*, interrupted: int | None, resuming: bool, lost: tuple[str, ...]) -> str:
    """The one System Note of a host stop: what it interrupted and which background work it ended."""
    parts = [
        "The host stopped your work (a deploy, a planned restart, or the host closing your CLI)."
    ]
    if interrupted is not None:
        parts.append(
            f"You were working on inbox #{interrupted}. That turn was interrupted and its input "
            "will not be replayed."
        )
        if resuming:
            parts.append(
                "That input was itself the note of an earlier restart, so the work it resumed is "
                "not finished."
            )
    if lost:
        listed = "\n".join(f"- {item}" for item in lost)
        parts.append(
            "Background work that was still running stopped, and nothing will report back from "
            f"it:\n\n{listed}\n"
        )
    else:
        parts.append("Running tools and shell sessions may not have survived.")
    parts.append(
        "Check the state of what you were doing, tell the user if it matters, and decide how to "
        "continue."
    )
    return wrap_system_note(" ".join(parts))


# meiva:note
# The one notice mechanism of a host stop (decision 2026-12-18, rule 5): a stop that interrupted a
# turn, ended background work, or both, queues one System Note. A note about an interrupted input
# is keyed by that input's chain, so the note turn a later stop interrupts gets the next note, up
# to `MAX_RESTART_NOTES_IN_A_ROW`. A stop that interrupted no turn is keyed by `key` (the caller's
# identity for that stop), so a repeated close of the same work queues it once.
def stage_stop_note(
    conn: Connection,
    agent: UUID,
    *,
    interrupted: HostInboundFact | None,
    lost: tuple[str, ...],
    key: str | None = None,
) -> None:
    """Queue the one System Note that tells the Agent what a host stop ended."""
    notes, operation = 0, key
    if interrupted is not None:
        receipt = interrupted.receipt
        notes, root = _note_chain(receipt.operation_key.value, receipt.principal.value)
        if notes >= MAX_RESTART_NOTES_IN_A_ROW:
            return
        operation = _RESTART_NOTE_KEY * (notes + 1) + root
    if operation is None or (interrupted is None and not lost):
        return
    request = InboundRequest(
        agent=agent,
        principal=RESTART_NOTE_PRINCIPAL,
        operation_key=OperationKey(operation),
        kind=InboxKind.SYSTEM_NOTICE,
        content=stop_note_text(
            interrupted=None if interrupted is None else interrupted.receipt.inbox_id,
            resuming=notes > 0,
            lost=lost,
        ),
    )
    receipt = sqlite_store.read_receipt(conn, agent, request.principal, request.operation_key)
    decision = _decide_inbound(receipt, request)
    if isinstance(decision, Insert):
        _ = sqlite_store.insert_inbound(conn, request, digest=decision.digest)


def _note_chain(operation_key: str, principal: str) -> tuple[int, str]:
    """How many restart notes in a row end with the interrupted input, and the input they began from.

    A note's key is one prefix per note in the chain before the operation id of the input the first
    note was about, so any other input is a chain of none that begins from itself.
    """
    if principal != RESTART_NOTE_PRINCIPAL.value or not operation_key.startswith(_RESTART_NOTE_KEY):
        return 0, operation_key
    count = 0
    while operation_key.startswith(_RESTART_NOTE_KEY):
        operation_key, count = operation_key.removeprefix(_RESTART_NOTE_KEY), count + 1
    return count, operation_key
