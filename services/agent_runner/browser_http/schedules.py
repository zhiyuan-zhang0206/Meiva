from collections.abc import Awaitable, Callable
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import UUID7, BaseModel, ConfigDict, Field, model_validator

type NodeScheduleScope = Literal["machine", "local_agent", "external"]
type _CallHost = Callable[[str, dict[str, object]], Awaitable[Response]]

_NO_CACHE = {"Cache-Control": "no-store"}


class NodeScheduleTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    host: Annotated[str, Field(min_length=1, max_length=128)]
    scope: NodeScheduleScope
    id: Annotated[int, Field(gt=0, le=2**63 - 1)]
    scope_agent: UUID7 | None = None

    @model_validator(mode="after")
    def _validate_scope(self) -> "NodeScheduleTarget":
        if self.host.strip() != self.host:
            raise ValueError("host must not contain outer whitespace")
        if self.scope == "local_agent" and self.scope_agent is None:
            raise ValueError("local_agent schedules require scope_agent")
        if self.scope != "local_agent" and self.scope_agent is not None:
            raise ValueError("only local_agent schedules accept scope_agent")
        return self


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
    if reply.status_code in {400, 404, 409, 422}:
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
    router = APIRouter(prefix="/api/node/schedules", dependencies=[Depends(authenticate)])

    @router.get("")
    async def list_schedules(request: Request) -> Response:
        if request.query_params:
            raise HTTPException(400, "Node schedules list takes no parameters", headers=_NO_CACHE)
        return _forward_reply(await call_host("host-schedules", {}))

    @router.get("/item")
    async def get_schedule(
        host: Annotated[str, Query(min_length=1, max_length=128)],
        scope: NodeScheduleScope,
        id: Annotated[int, Query(gt=0, le=2**63 - 1)],
        scope_agent: UUID7 | None = None,
    ) -> Response:
        payload = _target_payload(host, scope, id, scope_agent)
        return _forward_reply(await call_host("host-schedules/item", payload))

    @router.post("/start")
    async def start_schedule(target: NodeScheduleTarget) -> Response:
        return _forward_reply(
            await call_host("host-schedules/start", target.model_dump(mode="json"))
        )

    @router.post("/stop")
    async def stop_schedule(target: NodeScheduleTarget) -> Response:
        return _forward_reply(
            await call_host("host-schedules/stop", target.model_dump(mode="json"))
        )

    @router.post("/run-now")
    async def run_schedule_now(target: NodeScheduleTarget) -> Response:
        return _forward_reply(
            await call_host("host-schedules/run-now", target.model_dump(mode="json"))
        )

    @router.post("/delete")
    async def delete_schedule(target: NodeScheduleTarget) -> Response:
        if target.scope != "external":
            raise HTTPException(409, "Only external schedules can be deleted", headers=_NO_CACHE)
        return _forward_reply(
            await call_host("host-schedules/delete", target.model_dump(mode="json"))
        )

    @router.get("/runs")
    async def schedule_runs(
        host: Annotated[str, Query(min_length=1, max_length=128)],
        scope: NodeScheduleScope,
        id: Annotated[int, Query(gt=0, le=2**63 - 1)],
        scope_agent: UUID7 | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> Response:
        payload = {**_target_payload(host, scope, id, scope_agent), "limit": limit}
        return _forward_reply(await call_host("host-schedules/runs", payload))

    @router.get("/logs")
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
