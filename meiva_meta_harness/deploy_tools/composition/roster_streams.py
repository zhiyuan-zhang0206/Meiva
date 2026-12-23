"""Wire what the live Agent list is built from, and what tells it that it changed."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import UUID

from base.native_process.loaded_commit import release_id_of
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import HostLocalAPI
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import ProvisionedHost
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import HostProcess
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.live_chat import (
    ConversationStreams,
)
from meiva_meta_harness.agent_host.invocation.roster_changes import WatchedDict
from meiva_meta_harness.fleet.user.roster_feed import (
    RosterFeed,
)
from meiva_meta_harness.fleet.user.roster_stream import RosterStreams
from meiva_meta_harness.fleet.user.user_relay import UserRelay


def initial_workspaces(
    changed: Callable[[], None], agents: list[AgentConfig], provisioned: ProvisionedHost
) -> dict[UUID, Path]:
    return WatchedDict(
        changed,
        (
            (entry.agent, provisioned.workspaces.get(entry.agent, entry.workspace))
            for entry in agents
            if entry.agent not in provisioned.cloud_agents
        ),
    )


def changes_publisher(watch: ConversationStreams) -> Callable[[UUID], None]:
    loop = asyncio.get_running_loop()

    def publish(agent: UUID) -> None:
        _ = loop.call_soon_threadsafe(watch.changed, agent)

    return publish


def compose_roster_streams(
    listeners: AsyncExitStack,
    local_api: HostLocalAPI,
    relay: UserRelay | None,
    on_peer_connected: Callable[[], None],
    process: HostProcess,
    balances: Callable[[], Iterable[object]],
) -> RosterStreams:
    """Also starts counting this Host's database commits, until `listeners` closes."""
    writes = local_api.writes
    _ = listeners.enter_context(writes.changes.hear_commits(writes.node.host_db.parent))
    feed = RosterFeed(
        local_api,
        writes.changes,
        process.clock.now,
        None if process.image.sha is None else release_id_of(process.image.sha),
        balances=balances,
    )
    streams = RosterStreams(feed, relay, on_peer_connected)
    _ = listeners.callback(streams.close)
    return streams
