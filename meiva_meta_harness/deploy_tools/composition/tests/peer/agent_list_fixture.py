"""The Agent list as a page shows it once every Host has said its part."""

import asyncio

from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import (
    HostLocalAPI,
    LocalRosterSnapshot,
    roster_focus,
    roster_rows,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.scope import JSONAnswer
from meiva_meta_harness.domain.peer_contract.trust import canonical_json
from meiva_meta_harness.fleet.ask import PULL_TIMEOUT_S
from meiva_meta_harness.fleet.user.user_relay import UserRelay


async def read_list(relay: UserRelay, *peers: HostLocalAPI, focus: str | None = None) -> JSONAnswer:
    """Each Host's own read, merged the way `RosterStreams` merges what the Hosts stream.
    `test_roster_stream` covers the streams themselves."""
    wanted = None if focus is None else roster_focus(canonical_json({"focus": focus}))
    focuses = () if wanted is None else (wanted,)
    snapshots = tuple(
        [
            LocalRosterSnapshot.model_validate_json((await api.read_roster(*focuses))[0].wire())
            for api in (relay.local, *peers)
        ]
    )
    deadline = asyncio.get_running_loop().time() + PULL_TIMEOUT_S
    _ = await relay.complete_births(snapshots, (), deadline)
    rows = roster_rows(wanted, snapshots, relay.births)
    return 200, canonical_json({"agents": rows, "unavailable_hosts": []}), "application/json"
