# meiva:link docs/history/2026-12-12/node-roster-projection.md

import asyncio
from collections.abc import Awaitable, Callable

from fastapi import HTTPException, Request

from base.agents.observation.node_roster import AuthorizedRosterSnapshot, project_roster
from base.agents.observation.roster import AgentRoster, select_roster
from gateway.http.auth.request_principal import AuthPrincipal
from gateway.http.config import GatewayAppState, gateway_clock, gateway_state
from gateway.http.model_catalog import catalog_for_observation, request_catalog
from gateway.inspect.shell_activity import read_runtime_activity

type RosterReader = Callable[[Request], Awaitable[AgentRoster]]
type AuthorizedRosterReader = Callable[[AuthPrincipal], Awaitable[AuthorizedRosterSnapshot]]


class AgentRosterAppState(GatewayAppState):
    read_agent_roster: RosterReader


async def read_pg_roster(request: Request) -> AgentRoster:
    state = gateway_state(request)
    activity, _ = await read_runtime_activity(
        state.db, bus=state.bus, now=gateway_clock(request).now().timestamp()
    )

    def read() -> AgentRoster:
        with state.db_pool.connection() as conn:
            return select_roster(
                conn,
                catalog=catalog_for_observation(request_catalog(request)),
                activity=activity,
            )

    return await asyncio.to_thread(read)


def node_roster_reader(read_snapshot: AuthorizedRosterReader) -> RosterReader:
    async def read(request: Request) -> AgentRoster:
        principal = getattr(request.state, "auth_principal", None)
        if not isinstance(principal, AuthPrincipal):
            raise HTTPException(
                status_code=401, detail="roster requires an authenticated principal"
            )
        return project_roster(await read_snapshot(principal))

    return read
