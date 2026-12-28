"""The Host an Agent moves from: stop it, send it, then let it go.

The move is committed by the `moving` field of the Agent's registry row. Before that, any
failure leaves the Agent here as it was. After it the Agent takes no writes here, and the same
request run again finishes the move.
"""

import asyncio
import logging
import shutil
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.external.harness_process import HarnessProcessRecord
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig, Move
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
    ShellStoreUnavailableError,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.birth_workers import BirthWorkers
from meiva_meta_harness.agent_host.transfer.manifest import Root
from meiva_meta_harness.agent_host.transfer.pack import (
    PackItem,
    Size,
    SourceChangedError,
    measure,
    pack,
)
from meiva_meta_harness.agent_host.transfer.staging import outgoing_path
from meiva_meta_harness.agent_host.transfer.tree import Tree, walk

from .contracts import (
    AbandonRequest,
    ActivateRequest,
    Activation,
    CheckRequest,
    Target,
)
from .decide import moved_notice, source_refusal
from .host_task import run_to_end
from .records import Roots, archive, originals, pack_items, transfers_dir, used_sessions

_log = logging.getLogger(__name__)
_PROGRESS_STEP = 64 << 20


class MoveRefusedError(ValueError):
    """The Agent stays on this Host, unchanged."""


class MoveUnfinishedError(RuntimeError):
    """The move to `target` is committed; it has to be run again."""

    def __init__(self, message: str, target: str) -> None:
        super().__init__(message)
        self.target = target


def _unfinished(move: Move, why: str) -> MoveUnfinishedError:
    return MoveUnfinishedError(f"The move is committed but not finished ({why}).", move.target)


def _require_closed(*, closed: bool) -> None:
    if not closed:
        raise MoveRefusedError("the CLI of its session could not be closed")


async def _deliver(target: Target, transfer_id: str, bundle: Iterator[bytes]) -> None:
    """Send the bundle; a file that could not be read here is named, however the target saw it."""
    failed: list[Exception] = []

    def noting() -> Iterator[bytes]:
        try:
            yield from bundle
        except (OSError, SourceChangedError) as error:
            failed.append(error)
            raise

    try:
        await target.receive(transfer_id, noting())
    except Exception as error:
        if failed:
            raise MoveRefusedError(f"a file changed while it was sent: {failed[0]}") from error
        raise


def _megabytes(size: int) -> str:
    return f"{size / (1 << 20):.1f} MB"


def _counted(chunks: Iterator[bytes], total: int, report: Callable[[str], None]) -> Iterator[bytes]:
    sent = 0
    for chunk in chunks:
        yield chunk
        before, sent = sent, sent + len(chunk)
        if before // _PROGRESS_STEP != sent // _PROGRESS_STEP:
            report(f"sent {_megabytes(sent)} of about {_megabytes(total)}")


@dataclass(frozen=True, slots=True)
class SourceHost:
    workers: BirthWorkers
    registry: HostRegistry
    shells: HostShells
    roots: Roots
    commit: str | None
    new_transfer_id: Callable[[], UUID]
    aliases: FleetAliasStore
    tree: Tree = walk
    _busy: set[UUID] = field(default_factory=set[UUID])

    @property
    def _node(self) -> str:
        return self.workers.writes.node.local_node

    def hold_committed(self) -> None:
        """Before any Agent starts: one that is committed to move takes no writes, no turns."""
        for entry in self.registry.entries():
            if entry.moving is not None:
                self.workers.writes.pause(entry.agent)
                self.workers.active.discard(entry.agent)
                _log.warning(
                    "Agent %s: %s", entry.agent, _unfinished(entry.moving, "found at Host start")
                )

    async def move(
        self,
        agent: UUID,
        target_node: str,
        message: str,
        target: Target,
        report: Callable[[str], None],
    ) -> None:
        if not message.strip():
            raise MoveRefusedError("a move needs a message that says why")
        if agent in self._busy:
            raise MoveRefusedError("this Agent is already being moved")
        self._busy.add(agent)
        work = self._move(agent, target_node, message, target, report)
        await run_to_end(self.workers.tasks, self.workers.stop, work)

    async def _move(
        self,
        agent: UUID,
        target_node: str,
        message: str,
        target: Target,
        report: Callable[[str], None],
    ) -> None:
        try:
            entry = await asyncio.to_thread(self.registry.entry, agent)
            if entry is None:
                reply = await target.check(CheckRequest(agent=agent, source=self._node))
                if not reply.present:
                    raise MoveRefusedError(f"agent {agent} is not on this host")
                report(f"the Agent is already on {target_node}")
                return
            move = entry.moving
            why = self.workers.writes.unstarted.get(agent)
            if why is not None and not why.readable:
                if move is None:
                    raise MoveRefusedError(f"its database did not open: {why.reason}")
                raise _unfinished(move, f"the Agent's database did not open: {why.reason}")
            if move is None:
                move = await self._send(entry, target_node, message, target, report)
            elif (move.target, move.message) != (target_node, message):
                raise _unfinished(move, "it was committed with another target or message")
            await self._finish(entry, move, target, report)
        finally:
            self._busy.discard(agent)

    async def cancel(self, agent: UUID, target: Target, report: Callable[[str], None]) -> None:
        """Keep an Agent whose committed move cannot be finished: only once the target says it
        did not accept the move, and by saying so never will."""
        if agent in self._busy:
            raise MoveRefusedError("this Agent is already being moved")
        self._busy.add(agent)
        work = self._cancel(agent, target, report)
        await run_to_end(self.workers.tasks, self.workers.stop, work)

    async def _cancel(self, agent: UUID, target: Target, report: Callable[[str], None]) -> None:
        try:
            entry = await asyncio.to_thread(self.registry.entry, agent)
            if entry is None or (move := entry.moving) is None:
                raise MoveRefusedError("this Agent has no unfinished move on this host")
            try:
                reply = await target.abandon(
                    AbandonRequest(agent=agent, transfer_id=move.transfer_id)
                )
            except Exception as error:
                raise MoveRefusedError(
                    f"{move.target} could not be asked, so nothing is changed: {error}"
                ) from error
            if reply.accepted:
                raise MoveRefusedError(
                    f"the Agent has already moved to {move.target}: run the move again to finish it"
                )
            if reply.left:
                report(f"left on {move.target}, changed since: {', '.join(reply.left)}")
            await asyncio.to_thread(self.registry.set_moving, agent, None)
            await self._keep(agent, run=entry.activate)
            report("the move is cancelled: the Agent stays on this host")
        finally:
            self._busy.discard(agent)

    async def _send(
        self,
        entry: AgentConfig,
        target_node: str,
        message: str,
        target: Target,
        report: Callable[[str], None],
    ) -> Move:
        agent = entry.agent
        workers, writes = self.workers, self.workers.writes
        sessions = await asyncio.to_thread(
            used_sessions, self.roots, agent, timeout_s=writes.node.timeout_s
        )
        refusal = await asyncio.to_thread(self._refusal, entry, target_node, sessions)
        if refusal is not None:
            raise MoveRefusedError(refusal)
        self._require_settled(agent)
        # Before anything of the Agent is stopped: the move ends its shells and says which ran.
        try:
            self.shells.require_open()
        except ShellStoreUnavailableError as error:
            raise MoveRefusedError(str(error)) from error
        size = await asyncio.to_thread(self._size, entry, sessions)
        effective = workers.harness.store.effective(agent, workers.harness.store.pin(agent))
        reply = await target.check(
            CheckRequest(
                agent=agent,
                source=self._node,
                commit=self.commit,
                harness=effective.harness,
                model=effective.model,
                reasoning_effort=effective.reasoning_effort,
                size_bytes=size.bytes,
            )
        )
        if reply.refusal is not None:
            raise MoveRefusedError(reply.refusal)
        theirs = {root: Path(path) for root, path in reply.roots.items()}
        workspace = theirs[Root.MEIVA_HOME] / entry.workspace.relative_to(
            self.roots[Root.MEIVA_HOME]
        )
        move = Move(
            transfer_id=self.new_transfer_id().hex,
            target=target_node,
            workspace=workspace,
            message=message,
        )
        report(f"moving {size.files} files, {_megabytes(size.bytes)}, to {target_node}")
        staging = outgoing_path(transfers_dir(self.roots), move.transfer_id)
        ran = agent in workers.active
        closed, sent = True, False
        try:
            closed = await workers.release(agent)
            _require_closed(closed=closed)
            self._require_settled(agent)
            stopped = await asyncio.to_thread(self.shells.stop_all, agent)
            await asyncio.to_thread(writes.pause, agent)
            # From here on none can be saved any more; one saved until now was not packed.
            self._require_settled(agent)
            notice = moved_notice(
                source=self._node,
                target=target_node,
                old_workspace=entry.workspace,
                new_workspace=workspace,
                stopped=stopped,
                message=message,
            )
            items = await asyncio.to_thread(
                self._items, entry, sessions, theirs, move, staging, notice
            )
            chunks = _counted(pack(move.transfer_id, items), size.bytes, report)
            sent = True
            await _deliver(target, move.transfer_id, chunks)
            await asyncio.to_thread(self.registry.set_moving, agent, move)
        # Not on a cancel: only the Host stopping cancels, a thread may still be writing the
        # registry row, and the next start reads it.
        except Exception:
            await self._keep(agent, run=ran, closed=closed)
            if sent:
                await self._take_back(agent, move, target)
            raise
        finally:
            await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)
        return move

    async def _take_back(self, agent: UUID, move: Move, target: Target) -> None:
        """Have the target remove what it received of a move that did not happen: it may have all
        of it, when only its reply was lost."""
        try:
            _ = await target.abandon(AbandonRequest(agent=agent, transfer_id=move.transfer_id))
        except Exception as error:
            _log.warning(
                "Files of transfer %s may be left on %s: %s", move.transfer_id, move.target, error
            )

    async def _keep(self, agent: UUID, *, run: bool, closed: bool = True) -> None:
        """Run the Agent here again after a move that did not happen."""
        self.workers.writes.paused.discard(agent)
        if not closed:
            # As after a killed Host: the old CLI ends before its record is read or resumed.
            # If it survives, the Agent gets no lane, so no second CLI writes its session.
            await asyncio.to_thread(HarnessProcessRecord(self.workers.writes).reap, agent)
        if run and not self.workers.stop.is_set():
            await self.workers.resume(agent)

    def _require_settled(self, agent: UUID) -> None:
        store = self.workers.harness.store
        if (why := store.unreadable.get(agent)) is not None:
            raise MoveRefusedError(why)
        if store.open_change(agent) is not None:
            raise MoveRefusedError(
                "new settings are saved for it and apply when its turn ends; move it after that"
            )

    def _refusal(
        self, entry: AgentConfig, target: str, sessions: frozenset[tuple[str, str]]
    ) -> str | None:
        node = self.workers.writes.node
        return source_refusal(
            entry,
            target=target,
            here=node.local_node,
            known_hosts=node.known_hosts,
            meiva_home=self.roots[Root.MEIVA_HOME],
            workspaces={
                other.agent: other.workspace
                for other in self.registry.entries()
                if other.agent != entry.agent
            },
            harnesses={harness for harness, _ in sessions},
        )

    def _size(self, entry: AgentConfig, sessions: frozenset[tuple[str, str]]) -> Size:
        paths = [path for _, path in originals(self.roots, entry.agent, entry.workspace, sessions)]
        for path in paths:
            if path.is_symlink():
                raise MoveRefusedError(f"{path} is a symlink, and what it leads to would not move")
        return measure(paths, tree=self.tree)

    def _items(
        self,
        entry: AgentConfig,
        sessions: frozenset[tuple[str, str]],
        theirs: Roots,
        move: Move,
        staging: Path,
        notice: str,
    ) -> list[PackItem]:
        node = self.workers.writes.node
        return pack_items(
            self.roots,
            entry.agent,
            entry.workspace,
            sessions,
            target_roots=theirs,
            target_workspace=move.workspace,
            staging=staging,
            transfer_id=move.transfer_id,
            notice=notice,
            darwin=node.darwin,
            timeout_s=node.timeout_s,
        )

    async def _finish(
        self, entry: AgentConfig, move: Move, target: Target, report: Callable[[str], None]
    ) -> None:
        agent = entry.agent
        # Read again: the user may have nested it after the move read it and before the pause
        # that has refused every write since.
        latest = await asyncio.to_thread(self.registry.entry, agent)
        if latest is None:
            raise _unfinished(move, "the Agent's registry row is gone")
        try:
            data = latest.model_dump(exclude_unset=True, exclude={"moving"})
            data["workspace"] = move.workspace
            reply = await target.activate(
                ActivateRequest(
                    transfer_id=move.transfer_id,
                    entry=AgentConfig.model_validate(data),
                    runtime=await asyncio.to_thread(self.workers.harness.store.row, agent),
                    next_shell=await asyncio.to_thread(self.shells.next_session_index, agent),
                    alias=self.aliases.alias(agent),
                )
            )
            if reply.outcome is Activation.ACTIVATED:
                await asyncio.to_thread(self._archive, entry, move)
        except Exception as error:
            raise _unfinished(move, str(error)) from error
        if reply.outcome is Activation.UNKNOWN:
            raise _unfinished(move, f"{move.target} has neither the Agent nor the transfer")
        if reply.outcome is Activation.REFUSED:
            await asyncio.to_thread(self.registry.set_moving, agent, None)
            await self._keep(agent, run=entry.activate)
            raise MoveRefusedError(f"{move.target} refused: {reply.reason}")
        # Nothing is left here to hold back, and the Agent may come back.
        self.workers.writes.paused.discard(agent)
        self.workers.forget(agent)
        report(f"the Agent now lives on {move.target}")

    def _archive(self, entry: AgentConfig, move: Move) -> None:
        agent = entry.agent
        home = self.roots[Root.HOST_HOME]
        database = home / "state" / "agents" / str(agent) / "agent.db"
        # The database is archived last, so without it everything else already was.
        if database.exists():
            sessions = used_sessions(
                self.roots, agent, timeout_s=self.workers.writes.node.timeout_s
            )
            archive(
                self.roots,
                agent,
                entry.workspace,
                sessions,
                home / "state" / "moved" / move.transfer_id,
            )
        self.shells.forget(agent)
        self.workers.harness.store.forget(agent)
        # Drop cached cold-roster flags via their single owner before removing the registry row.
        self.workers.writes.clear_roster_flags(agent)
        # The row last: until it is gone this Host still says it has the Agent.
        self.registry.remove(agent)
