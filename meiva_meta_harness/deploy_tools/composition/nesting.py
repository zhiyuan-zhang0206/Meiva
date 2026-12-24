# meiva:note
# The user's write of where one of this Host's Agents is nested. The inherited memory the nesting
# puts in force is read before the write, and the system notice that names the parent and carries
# that memory follows the write at once; a nesting whose notice could not be stored is taken back.
# The write and its notice reach their end together even when the caller goes away, and the notice
# is quiet, so it opens no turn. A change of parent or an unnesting drops the previous parent's
# missing-memory record, so its memory is never delivered later under the new parent.
# meiva:link meiva_builtins/features/memory/docs/memory-inheritance.md
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.completion import to_its_end
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.inherited_memory import (
    InheritedMemory,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    WorkerIdentity,
    worker_identity,
)


def agent_nester(
    registry: HostRegistry, writes: HostLocalWrites, workers: dict[UUID, WorkerIdentity]
) -> Callable[[UUID, UUID | None], None]:
    """The user's write of where one of this Host's Agents is nested."""

    def nest(agent: UUID, nested_under: UUID | None) -> None:
        # Under the commit gate, so a move that pauses the Agent sees the write or refuses it.
        with writes.node.commit_gate:
            writes.require_not_moving(agent)
            entry = registry.set_nested_under(agent, nested_under)
            identity = worker_identity(entry)
            if identity is None:
                _ = workers.pop(agent, None)
            elif (current := workers.get(agent)) is None:
                workers[agent] = identity
            else:  # the running model may differ from the recorded one
                workers[agent] = replace(current, nested_under=nested_under)

    return nest


def nested_agent_writer(
    registry: HostRegistry,
    writes: HostLocalWrites,
    workers: dict[UUID, WorkerIdentity],
    inherited: InheritedMemory,
    timeline_changed: Callable[[UUID], None],
) -> Callable[[UUID, UUID | None], Awaitable[None]]:
    """The user's write of where one of this Host's Agents is nested, and the notice it owes."""
    write = agent_nester(registry, writes, workers)

    async def nest(agent: UUID, nested_under: UUID | None) -> None:
        before = await asyncio.to_thread(registry.entry, agent)
        if before is None:
            await asyncio.to_thread(write, agent, nested_under)
            return
        parent = before.parent if nested_under is None else nested_under
        preview = await inherited.nest_preview(agent, parent)

        async def commit() -> None:
            await asyncio.to_thread(write, agent, nested_under)
            try:
                _ = await asyncio.to_thread(
                    inherited.record_nest,
                    agent,
                    nested_under=nested_under,
                    parent=parent,
                    preview=preview,
                )
            except BaseException:
                await asyncio.to_thread(write, agent, before.nested_under)
                raise

        # The write and its notice are not cut in two by a caller that goes away.
        await to_its_end(commit())
        timeline_changed(agent)

    return nest
