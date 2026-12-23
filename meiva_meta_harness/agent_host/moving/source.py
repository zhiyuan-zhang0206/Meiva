"""The Host an Agent moves from: stop it, send it, then let it go.

The move is committed by the `moving` field of the Agent's registry row. Before that, any
failure leaves the Agent here as it was. After it the Agent takes no writes here, and the same
request run again finishes the move.
"""

import asyncio
import logging
import shutil
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.external.harness_process import HarnessProcessRecord
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig, Move
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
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
from meiva_meta_harness.agent_host.transfer.tree import Tree, walk

from .contracts import (
    AbandonRequest,
    ActivateRequest,
    Activation,
    CheckRequest,
    Holders,
    Target,
)
from .decide import moved_notice, source_refusal
from .host_task import run_to_end
from .records import Roots, archive, originals, pack_items, used_sessions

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


def _require_nowhere(holders: Mapping[str, bool | None]) -> None:
    having = sorted(host for host, has in holders.items() if has)
    if having:
        raise MoveRefusedError(f"the Agent is on {', '.join(having)}: it cannot run here too")
    silent = sorted(host for host, has in holders.items() if has is None)
    if silent:
        raise MoveRefusedError(
            f"every Host must say it does not have the Agent; not answering: {', '.join(silent)}"
        )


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
            if move is None:
                move = await self._send(entry, target_node, message, target, report)
            elif (move.target, move.message) != (target_node, message):
                raise _unfinished(move, "it was committed with another target or message")
            await self._finish(entry, move, target, report)
        finally:
            self._busy.discard(agent)

    async def cancel(
        self, agent: UUID, target: Target, others: Holders, report: Callable[[str], None]
    ) -> None:
        """Keep an Agent whose committed move cannot be finished, once no Host has it: the
        target never will, and every one of `others`, the rest of the cluster, says so."""
        if agent in self._busy:
            raise MoveRefusedError("this Agent is already being moved")
        self._busy.add(agent)
        work = self._cancel(agent, target, others, report)
        await run_to_end(self.workers.tasks, self.workers.stop, work)

    async def _cancel(
        self, agent: UUID, target: Target, others: Holders, report: Callable[[str], None]
    ) -> None:
        try:
            entry = await asyncio.to_thread(self.registry.entry, agent)
            if entry is None or (move := entry.moving) is None:
                raise MoveRefusedError("this Agent has no unfinished move on this host")
            reply = await target.abandon(AbandonRequest(agent=agent, transfer_id=move.transfer_id))
            if reply.present:
                raise MoveRefusedError(
                    f"{move.target} has the Agent: run the move again to finish it"
                )
            if reply.left:
                report(f"left on {move.target}, changed since: {', '.join(reply.left)}")
            # Asked only now: a target that moved the Agent on removed its row after the next
            # Host had it, and it takes no more from this move, so no Host is missed.
            _require_nowhere(await others())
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
        staging = self.roots[Root.HOST_HOME] / "state" / "transfer" / f"out-{move.transfer_id}"
        ran = agent in workers.active
        closed = True
        try:
            closed = await workers.release(agent)
            _require_closed(closed=closed)
            stopped = await asyncio.to_thread(self.shells.stop_all, agent)
            await asyncio.to_thread(writes.pause, agent)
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
            await _deliver(target, move.transfer_id, chunks)
            await asyncio.to_thread(self.registry.set_moving, agent, move)
        # Not on a cancel: only the Host stopping cancels, a thread may still be writing the
        # registry row, and the next start reads it.
        except Exception:
            await self._keep(agent, run=ran, closed=closed)
            raise
        finally:
            await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)
        return move

    async def _keep(self, agent: UUID, *, run: bool, closed: bool = True) -> None:
        """Run the Agent here again after a move that did not happen."""
        self.workers.writes.paused.discard(agent)
        if not closed:
            # As after a killed Host: the old CLI ends before its record is read or resumed.
            # If it survives, the Agent gets no lane, so no second CLI writes its session.
            await asyncio.to_thread(HarnessProcessRecord(self.workers.writes).reap, agent)
        if run and not self.workers.stop.is_set():
            self.workers.resume(agent)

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
        found = originals(self.roots, entry.agent, entry.workspace, sessions)
        return measure((path for _, path in found), tree=self.tree)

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
        # The row last: until it is gone this Host still says it has the Agent.
        self.registry.remove(agent)
