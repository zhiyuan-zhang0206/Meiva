from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import UUID7

from meiva_meta_harness.browser_http.contracts.routes import (
    SCHEDULES,
    SCHEDULES_DELETE,
    SCHEDULES_ITEM,
    SCHEDULES_LOGS,
    SCHEDULES_RUN_NOW,
    SCHEDULES_RUNS,
    SCHEDULES_START,
    SCHEDULES_STOP,
)
from meiva_meta_harness.browser_http.contracts.schedules import (
    HostScheduleScope as NodeScheduleScope,
)
from meiva_meta_harness.browser_http.contracts.schedules import (
    HostScheduleTarget as NodeScheduleTarget,
)
from meiva_meta_harness.browser_http.contracts.user_capability import HostLocalAction

# The gateway edge for host schedules: it keeps the HTTP paths and status translation while the
# host capability table owns the user bindings and their strict contracts.
type _CallHost = Callable[[HostLocalAction, dict[str, object]], Awaitable[Response]]

_NO_CACHE = {"Cache-Control": "no-store"}


def _target_payload(
    host: str,
    scope: NodeScheduleScope,
    schedule_id: int,
    scope_agent: UUID7 | None,
) -> dict[str, object]:
    if not host or host.strip() != host or len(host) > 128:
        raise HTTPException(400, "Invalid schedule host", headers=_NO_CACHE)
    if scope == "local_agent" and scope_agent is None:
        raise HTTPException(400, "local_agent schedules require scope_agent", headers=_NO_CACHE)
    if scope != "local_agent" and scope_agent is not None:
        raise HTTPException(400, "only local_agent schedules accept scope_agent", headers=_NO_CACHE)
    return {
        "host": host,
        "scope": scope,
        "id": schedule_id,
        "scope_agent": None if scope_agent is None else str(scope_agent),
    }


def _forward_reply(reply: Response) -> Response:
    if reply.status_code == 200:
        return Response(bytes(reply.body), media_type="application/json", headers=_NO_CACHE)
    if reply.status_code in {400, 403, 404, 409, 422}:
        return Response(
            bytes(reply.body),
            status_code=reply.status_code,
            media_type="application/json",
            headers=_NO_CACHE,
        )
    raise HTTPException(503, "Node schedules are unavailable", headers=_NO_CACHE)


def node_schedules_router(
    authenticate: Callable[..., Awaitable[None] | None],
    call_host: _CallHost,
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(authenticate)])

    @router.get(SCHEDULES)
    async def list_schedules(request: Request) -> Response:
        if request.query_params:
            raise HTTPException(400, "Node schedules list takes no parameters", headers=_NO_CACHE)
        return _forward_reply(await call_host("host-schedules", {}))

    @router.get(SCHEDULES_ITEM)
    async def get_schedule(
        host: Annotated[str, Query(min_length=1, max_length=128)],
        scope: NodeScheduleScope,
        id: Annotated[int, Query(gt=0, le=2**63 - 1)],
        scope_agent: UUID7 | None = None,
    ) -> Response:
        payload = _target_payload(host, scope, id, scope_agent)
        return _forward_reply(await call_host("host-schedules/item", payload))

    @router.post(SCHEDULES_START)
    async def start_schedule(target: NodeScheduleTarget) -> Response:
        return _forward_reply(
            await call_host("host-schedules/start", target.model_dump(mode="json"))
        )

    @router.post(SCHEDULES_STOP)
    async def stop_schedule(target: NodeScheduleTarget) -> Response:
        return _forward_reply(
            await call_host("host-schedules/stop", target.model_dump(mode="json"))
        )

    @router.post(SCHEDULES_RUN_NOW)
    async def run_schedule_now(target: NodeScheduleTarget) -> Response:
        return _forward_reply(
            await call_host("host-schedules/run-now", target.model_dump(mode="json"))
        )

    @router.post(SCHEDULES_DELETE)
    async def delete_schedule(target: NodeScheduleTarget) -> Response:
        return _forward_reply(
            await call_host("host-schedules/delete", target.model_dump(mode="json"))
        )

    @router.get(SCHEDULES_RUNS)
    async def schedule_runs(
        host: Annotated[str, Query(min_length=1, max_length=128)],
        scope: NodeScheduleScope,
        id: Annotated[int, Query(gt=0, le=2**63 - 1)],
        scope_agent: UUID7 | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> Response:
        payload = {**_target_payload(host, scope, id, scope_agent), "limit": limit}
        return _forward_reply(await call_host("host-schedules/runs", payload))

    @router.get(SCHEDULES_LOGS)
    async def schedule_logs(
        host: Annotated[str, Query(min_length=1, max_length=128)],
        scope: NodeScheduleScope,
        id: Annotated[int, Query(gt=0, le=2**63 - 1)],
        scope_agent: UUID7 | None = None,
        lines: Annotated[int, Query(ge=1, le=2000)] = 200,
    ) -> Response:
        payload = {**_target_payload(host, scope, id, scope_agent), "lines": lines}
        return _forward_reply(await call_host("host-schedules/logs", payload))

    return router
