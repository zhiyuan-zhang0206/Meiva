"""Wire what the live Agent list is built from, and what tells it that it changed."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable, Sequence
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

_log = logging.getLogger(__name__)

# The first read of a database waits for the disk, not for the interpreter: over a thousand
# databases, eight at a time took a quarter of the time of one at a time, and four a third.
_READ_AT_ONCE = 8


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


async def _read_ahead(local_api: HostLocalAPI, agents: Sequence[UUID]) -> None:
    """Read once what the Agent list keeps of every database.

    Before the Host is ready: the first list opens them all, and next to the lanes, which open them
    too when they start, it can miss its deadline again and again."""
    try:
        _ = await asyncio.gather(
            *(local_api.records(agents[first::_READ_AT_ONCE]) for first in range(_READ_AT_ONCE))
        )
    except Exception:
        # The list reads again whatever is missing, and says what is wrong with it.
        _log.exception("Cannot read this Host's Agent list ahead")


async def compose_roster_streams(
    listeners: AsyncExitStack,
    agents: Sequence[UUID],
    local_api: HostLocalAPI,
    relay: UserRelay | None,
    on_peer_connected: Callable[[], None],
    process: HostProcess,
    balances: Callable[[], Iterable[object]],
) -> RosterStreams:
    """Also hears this Host's database commits, until `listeners` closes: only then is anything
    kept that the list reads of a database."""
    writes = local_api.writes
    _ = listeners.enter_context(writes.changes.hear_commits(writes.node.host_db.parent))
    await _read_ahead(local_api, agents)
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
