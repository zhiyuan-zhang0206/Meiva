"""The one entrance that registers a script as a schedule of this machine.

A script is arbitrary code, so only this machine's command line may leave one here. The route is
served by the Host's control listener alone: loopback, with the local token. It is no capability
operation and no schedule action, so the web, `/mcp` and other Hosts have no name for it.
"""

import asyncio
from typing import Final

from pydantic import ValidationError

from base.api_contracts.host.host_capability_wire import CreateSchedule
from base.daemon.http_transport import RouteHandler
from meiva_meta_harness.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    HostSchedulesService,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.contracts import (
    HOST_SCHEDULES_CREATE_PATH,
    HostSchedulePeerRequest,
    HostScheduleTarget,
    RouteAnswer,
    error_reply,
)

from .decisions import schedule_spec
from .schedule_rows import new_schedule

CREATE_SCRIPT_ROUTE: Final = ("POST", HOST_SCHEDULES_CREATE_PATH)
_CREATED_BY = "cli"


def _reasons(refused: ValidationError) -> str:
    """What is wrong, field by field, without the values: one of them is the script."""
    found = refused.errors(include_input=False, include_url=False, include_context=False)
    return "; ".join(": ".join((*map(str, error["loc"]), error["msg"])) for error in found)


def script_creator(
    engine: HostScheduleEngine,
    schedules: HostSchedulesService,
    default_timezone: str | None,
) -> RouteHandler:
    async def create(body: bytes) -> RouteAnswer:
        try:
            request = CreateSchedule.model_validate_json(body)
            if request.script is None:
                return error_reply(400, "a schedule of the machine needs a script")
            new = new_schedule(
                schedule_spec(request),
                target=None,
                created_by=_CREATED_BY,
                now=engine.now(),
                default_timezone=default_timezone,
            )
        except ValidationError as refused:
            return error_reply(400, _reasons(refused))
        except ValueError as refused:
            return error_reply(400, str(refused))
        row = await asyncio.to_thread(engine.create, None, new)
        target = HostScheduleTarget(host=schedules.node, scope="machine", id=row.id)
        return await schedules.execute_local(HostSchedulePeerRequest(action="get", target=target))

    return create
