"""The Host an Agent moves to: take its files, then run it."""

import asyncio
import io
import logging
import shutil
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self
from uuid import UUID

from base.paths import WORKSPACES_DIR_NAME, agent_workspace_path
from mmhr.agent_host.invocation.host_runtime.config import NodeConfig
from mmhr.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasStore,
)
from mmhr.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
    ShellStoreUnavailableError,
)
from mmhr.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from mmhr.agent_host.invocation.host_runtime.registry_store import TransferVerdict
from mmhr.agent_host.invocation.host_runtime.serve.birth_workers import BirthWorkers
from mmhr.agent_host.transfer.manifest import Manifest, Root
from mmhr.agent_host.transfer.place import (
    ForeignDestinationError,
    MissingItemError,
    place,
    withdraw,
)
from mmhr.agent_host.transfer.receive import receive
from mmhr.agent_host.transfer.staging import (
    MANIFEST_FILE,
    discard,
    discard_interrupted,
    read_manifest,
)

from .contracts import (
    AbandonReply,
    AbandonRequest,
    ActivateReply,
    ActivateRequest,
    Activation,
    CheckReply,
    CheckRequest,
)
from .decide import target_refusal
from .host_task import run_to_end
from .records import Roots, transfers_dir

_log = logging.getLogger(__name__)


class _Chunks(io.RawIOBase):
    """The bundle's pieces, read as a file."""

    def __init__(self, chunks: Iterator[bytes]) -> None:
        super().__init__()
        self._chunks = chunks
        self._left = memoryview(b"")

    def readable(self: Self) -> bool:
        return True

    def readinto(self, buffer: object) -> int:
        view = memoryview(buffer).cast("B")  # pyright: ignore[reportArgumentType]
        while not self._left:
            chunk = next(self._chunks, None)
            if chunk is None:
                return 0
            self._left = memoryview(chunk)
        size = min(len(view), len(self._left))
        view[:size] = self._left[:size]
        self._left = self._left[size:]
        return size


def _require_wanted(given_up: threading.Event) -> None:
    if given_up.is_set():
        raise ConnectionAbortedError("the transfer was given up")


def _until(given_up: threading.Event, chunks: Iterator[bytes]) -> Iterator[bytes]:
    for chunk in chunks:
        _require_wanted(given_up)
        yield chunk


def _has_agent_workspace(manifest: Manifest, agent: UUID, home: Path) -> bool:
    workspace = agent_workspace_path(home, agent).relative_to(home).as_posix()
    destinations = [
        (item.path, entries[0].kind if entries and entries[0].path == "" else None)
        for item, entries in zip(manifest.header.items, manifest.entries, strict=True)
        if item.root is Root.MEIVA_HOME and item.path.split("/", 1)[0] == WORKSPACES_DIR_NAME
    ]
    return destinations == [(workspace, "directory")]


@dataclass(frozen=True, slots=True)
class TargetHost:
    workers: BirthWorkers
    registry: HostRegistry
    shells: HostShells
    roots: Roots
    commit: str | None
    config: NodeConfig
    aliases: FleetAliasStore
    _activating: dict[UUID, asyncio.Lock] = field(default_factory=dict[UUID, asyncio.Lock])
    # The transfers being received, each with what tells it to stop.
    _receiving: dict[str, threading.Event] = field(default_factory=dict[str, threading.Event])

    def _record(self, transfer_id: str) -> Path:
        return transfers_dir(self.roots) / transfer_id

    def clear_interrupted(self) -> None:
        """Before any move starts: remove what a killed Host left half sent or half received."""
        discard_interrupted(transfers_dir(self.roots), self.roots)

    async def check(self, request: CheckRequest) -> CheckReply:
        present = await asyncio.to_thread(self.registry.entry, request.agent) is not None
        roots = {root: str(path) for root, path in self.roots.items()}
        harness = request.harness
        if harness is None:
            return CheckReply(present=present, refusal=None, roots=roots)
        refusal = target_refusal(
            present=present,
            commit=self.commit,
            source_commit=request.commit,
            harness=harness,
            installed=self.config.executable_for(harness) is not None,
            free_bytes=shutil.disk_usage(self.roots[Root.MEIVA_HOME]).free,
            size_bytes=request.size_bytes,
        )
        if refusal is None:
            try:
                self.shells.require_open()
            except ShellStoreUnavailableError as error:
                refusal = f"the target cannot take over its shells: {error}"
        check_model = self.workers.harness.check_model
        if refusal is None and check_model is not None and request.model is not None:
            try:
                _ = await check_model(harness, request.model, request.reasoning_effort)
            except ValueError as error:
                refusal = f"the target cannot run its model: {error}"
        return CheckReply(present=present, refusal=refusal, roots=roots)

    async def receive(self, transfer_id: str, bundle: Iterator[bytes]) -> None:
        given_up = threading.Event()
        if self._receiving.setdefault(transfer_id, given_up) is not given_up:
            raise ValueError("this transfer is already being received")
        try:
            await self._receive(transfer_id, bundle, given_up)
        finally:
            del self._receiving[transfer_id]

    async def _receive(
        self, transfer_id: str, bundle: Iterator[bytes], given_up: threading.Event
    ) -> None:
        if await asyncio.to_thread(self.registry.transfer_verdict, transfer_id) is not None:
            raise ValueError("this transfer is already decided here")
        record = self._record(transfer_id)
        reading = asyncio.ensure_future(
            asyncio.to_thread(
                receive,
                io.BufferedReader(_Chunks(_until(given_up, bundle))),
                transfer_id=transfer_id,
                roots=self.roots,
                record=record,
            )
        )
        try:
            _ = await asyncio.shield(reading)
            _require_wanted(given_up)
        except BaseException:
            # The thread cannot be cancelled: it stops at its next chunk, and only then is
            # what it wrote removed.
            given_up.set()
            _ = await asyncio.wait((reading,))
            if not reading.cancelled():
                _ = reading.exception()
            await asyncio.to_thread(discard, record, self.roots)
            raise

    async def activate(self, request: ActivateRequest) -> ActivateReply:
        """Safe to ask again, also while an earlier ask still runs: one at a time for an Agent,
        to its end, and once the Agent is registered here no file is looked at."""
        return await run_to_end(self.workers.tasks, self.workers.stop, self._activate(request))

    async def _activate(self, request: ActivateRequest) -> ActivateReply:
        agent = request.entry.agent
        async with self._activating.setdefault(agent, asyncio.Lock()):
            refusal = await self._take(request)
            # The row decides: a Host that has it never answers that it does not.
            if refusal is not None and await asyncio.to_thread(self.registry.entry, agent) is None:
                return refusal
            await self._run(agent)
            await asyncio.to_thread(discard, self._record(request.transfer_id), self.roots)
            return ActivateReply(outcome=Activation.ACTIVATED)

    async def abandon(self, request: AbandonRequest) -> AbandonReply:
        return await run_to_end(self.workers.tasks, self.workers.stop, self._abandon(request))

    async def _abandon(self, request: AbandonRequest) -> AbandonReply:
        # Behind any activation that is running, and before any that has yet to arrive.
        async with self._activating.setdefault(request.agent, asyncio.Lock()):
            if not await asyncio.to_thread(
                self.registry.give_up_move, request.agent, request.transfer_id
            ):
                return AbandonReply(accepted=True)
            if (receiving := self._receiving.get(request.transfer_id)) is not None:
                # It removes what it wrote once it has stopped, and nothing is placed yet.
                receiving.set()
                return AbandonReply(accepted=False)
            left = await asyncio.to_thread(self._undo, request.agent, request.transfer_id)
            return AbandonReply(accepted=False, left=left)

    def _undo(self, agent: UUID, transfer_id: str) -> tuple[str, ...]:
        """Take back all a transfer left of an Agent this Host never registered: the files it
        placed or staged, and the state `_register` writes ahead of the row. Returns what
        stays because it was changed since."""
        record = self._record(transfer_id)
        manifest = read_manifest(record)
        left: tuple[str, ...] = ()
        if manifest is not None:
            left = tuple(map(str, withdraw(manifest, self.roots)))
            for path in left:
                _log.warning("Left in place, changed since a move put it there: %s", path)
            # Gone first, so that a run cut short from here on takes nothing back twice.
            (record / MANIFEST_FILE).unlink()
        self.workers.harness.store.forget(agent)
        self.shells.forget(agent)
        discard(record, self.roots)
        return left

    async def _take(self, request: ActivateRequest) -> ActivateReply | None:
        """Place the files and register the Agent; the reply when that cannot be done."""
        if await asyncio.to_thread(self.registry.entry, request.entry.agent) is not None:
            return None
        match await asyncio.to_thread(self.registry.transfer_verdict, request.transfer_id):
            case TransferVerdict.ACCEPTED:
                return None  # It was here and has moved on.
            case TransferVerdict.GIVEN_UP:
                return ActivateReply(outcome=Activation.REFUSED, reason="the move was cancelled")
            case None:
                pass
        record = self._record(request.transfer_id)
        manifest = await asyncio.to_thread(read_manifest, record)
        if manifest is None:
            if not record.exists():
                return ActivateReply(outcome=Activation.UNKNOWN)
            await asyncio.to_thread(discard, record, self.roots)
            return ActivateReply(
                outcome=Activation.REFUSED, reason="it was not completely received"
            )
        if not _has_agent_workspace(manifest, request.entry.agent, self.roots[Root.MEIVA_HOME]):
            await asyncio.to_thread(discard, record, self.roots)
            return ActivateReply(
                outcome=Activation.REFUSED, reason="Invalid Agent workspace destination"
            )
        try:
            await asyncio.to_thread(place, manifest, self.roots)
        except (ForeignDestinationError, MissingItemError) as error:
            left = await asyncio.to_thread(self._undo, request.entry.agent, request.transfer_id)
            stays = f"; left there, changed since: {', '.join(left)}" if left else ""
            return ActivateReply(outcome=Activation.REFUSED, reason=f"{error}{stays}")
        # It may have lived here before, and what was read then is of its old database.
        self.workers.writes.database_placed(request.entry.agent)
        # Until the row exists nothing opens the placed files: a retry must find them as sent.
        await asyncio.to_thread(self._register, request)
        return None

    def _register(self, request: ActivateRequest) -> None:
        # The registry row last: it is what says this Host has the Agent.
        agent = request.entry.agent
        self.workers.harness.store.adopt(agent, request.runtime)
        self.shells.adopt_session_index(agent, request.next_shell)
        self.registry.accept_move(request.entry, request.transfer_id, request.alias)
        self.aliases.reload()

    async def _run(self, agent: UUID) -> None:
        entry = await asyncio.to_thread(self.registry.entry, agent)
        if entry is None:
            return
        await asyncio.to_thread(self.workers.writes.sync_roster_flags, agent)
        # One that is already moving on from here runs no more.
        if entry.moving is None and entry.activate:
            await self.workers.register(entry)
