# meiva:note
# The operation-table record types and row builders shared by the capability bindings: each row's
# key, description, strict contract and typed SDK/MCP dispatch. `bindings.py` owns the rows and
# the mounted tables; `sdk_routes.py` and `mcp_tools` consume them.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from base.agents.incarnation.host_sdk import (
    CompleteBackgroundShell,
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
)
from base.api_contracts.web.operator_capability import OperatorAction

from ...peer.operator_wire import MAX_OPERATOR_REQUEST
from ..callers import (
    AgentCaller,
    ExternalCaller,
    OperatorAuthorize,
    OperatorCaller,
    ScheduleProcessCaller,
)
from ..mcp_caller import McpCallerRule, validate_mcp_caller_query

type _SdkOutcome = HostSDKResult | HostSDKRefusal
type _Grant = str | tuple[str, ...]
type JSONAnswer = tuple[int, bytes, str]
type OperatorPlacement = Literal["local", "current", "routed", "scoped"]
type OperatorRequirement = Literal["relay", "delivery"]
type OperatorCall = Callable[..., Awaitable[JSONAnswer]]

# The one route that serves the operator rows without a host-local path.
OPERATOR_SCOPED_PATH = "/host-local/operator-scoped"


@dataclass(frozen=True, slots=True)
class AgentSdkBinding:
    request: type[BaseModel]
    grant: Callable[[HostSDKRequest], _Grant | None]
    call: Callable[..., Awaitable[_SdkOutcome]]
    result: type[BaseModel] | None = None
    grant_label: str = ""
    recheck_active: bool = False
    grant_before_service: bool = False
    service_required: bool = True
    unavailable: Literal["unavailable", "cluster_unavailable"] = "unavailable"
    principal: Literal["agent"] = "agent"


@dataclass(frozen=True, slots=True)
class ShellCompletionSdkBinding:
    request: type[CompleteBackgroundShell]
    call: Callable[..., Awaitable[_SdkOutcome]]
    result: type[BaseModel] | None = None
    principal: Literal["agent_or_detached_shell"] = "agent_or_detached_shell"

    def grant(self, request: HostSDKRequest) -> None:
        if not isinstance(request, self.request):
            raise TypeError(f"SDK request {type(request).__name__} is not {self.request.__name__}")


@dataclass(frozen=True, slots=True)
class ScheduleSdkBinding:
    request: type[BaseModel]
    grant: Callable[[HostSDKRequest], None]
    call: Callable[..., Awaitable[_SdkOutcome]]
    result: type[BaseModel] | None = None
    recheck_active: bool = False
    unavailable: Literal["unavailable", "cluster_unavailable"] = "unavailable"
    principal: Literal["schedule_process"] = "schedule_process"


type SdkBinding = AgentSdkBinding | ScheduleSdkBinding | ShellCompletionSdkBinding


@dataclass(frozen=True, slots=True)
class McpBinding:
    query: type[BaseModel]
    result: type[BaseModel]
    call: Callable[..., Awaitable[BaseModel]]
    caller: McpCallerRule = "none"


@dataclass(frozen=True, slots=True)
class OperatorBinding:
    request: type[BaseModel]
    call: OperatorCall
    placement: OperatorPlacement
    action: OperatorAction | None = None
    local_path: str | None = None
    agent_addressed: bool = False
    requires: OperatorRequirement | None = None
    request_limit: int = MAX_OPERATOR_REQUEST
    principal: Literal["operator"] = "operator"


@dataclass(frozen=True, slots=True)
class OperationBinding:
    key: str
    description: str
    sdk: SdkBinding | None = None
    mcp: McpBinding | None = None
    operator: OperatorBinding | None = None
    family: str = ""


@dataclass(frozen=True, slots=True)
class OperationTable:
    rows: tuple[OperationBinding, ...]

    def __post_init__(self) -> None:
        keys: set[str] = set()
        requests: set[type[BaseModel]] = set()
        operator_actions: set[str] = set()
        operator_paths: set[str] = set()
        for operation in self.rows:
            _validate_row(operation, keys, requests)
            if operation.operator is not None:
                _validate_operator(operation, operator_actions, operator_paths)

    def __iter__(self) -> Iterator[OperationBinding]:
        return iter(self.rows)

    def mcp_bindings(self) -> dict[str, tuple[OperationBinding, McpBinding]]:
        bindings: dict[str, tuple[OperationBinding, McpBinding]] = {}
        for operation in self.rows:
            if operation.mcp is not None:
                bindings[operation.key] = (operation, operation.mcp)
        return bindings

    def operator_bindings(self) -> dict[str, tuple[OperationBinding, OperatorBinding]]:
        bindings: dict[str, tuple[OperationBinding, OperatorBinding]] = {}
        for operation in self.rows:
            binding = operation.operator
            if binding is not None and binding.action is not None:
                bindings[binding.action] = (operation, binding)
        return bindings


def _validate_row(
    operation: OperationBinding,
    keys: set[str],
    requests: set[type[BaseModel]],
) -> None:
    if operation.key in keys:
        raise ValueError(f"Duplicate capability operation: {operation.key}")
    keys.add(operation.key)
    if operation.sdk is None and operation.mcp is None and operation.operator is None:
        raise ValueError(f"Capability operation {operation.key} has no binding")
    if operation.sdk is not None:
        if operation.sdk.request in requests:
            raise ValueError(f"Duplicate SDK request binding: {operation.sdk.request.__name__}")
        requests.add(operation.sdk.request)
    if operation.mcp is not None:
        validate_mcp_caller_query(operation.key, operation.mcp.query, operation.mcp.caller)


def _validate_operator(
    operation: OperationBinding,
    actions: set[str],
    paths: set[str],
) -> None:
    binding = operation.operator
    if binding is None:
        return
    if binding.action is not None:
        if binding.action in actions:
            raise ValueError(f"Duplicate operator action binding: {binding.action}")
        actions.add(binding.action)
    if binding.local_path is not None:
        if binding.local_path in paths:
            raise ValueError(f"Duplicate operator route binding: {binding.local_path}")
        paths.add(binding.local_path)
    if binding.placement != "scoped" and binding.local_path is None:
        raise ValueError(f"Operator operation {operation.key} needs a host-local route path")


def _grant_label(grant: _Grant | Callable[..., _Grant | None] | None) -> str:
    if grant is None:
        return "none"
    if isinstance(grant, str):
        return grant
    return "request-dependent"


def sdk_binding[Request: BaseModel](
    request: type[Request],
    *,
    grant: _Grant | Callable[[Request], _Grant | None] | None,
    call: Callable[..., Awaitable[_SdkOutcome]] | None = None,
    local_call: Callable[[AgentCaller, Request], Awaitable[_SdkOutcome]] | None = None,
    result: type[BaseModel] | None = None,
    grant_label: str | None = None,
    recheck_active: bool = False,
    grant_before_service: bool = False,
    service_required: bool = True,
    unavailable: Literal["unavailable", "cluster_unavailable"] = "unavailable",
) -> AgentSdkBinding:
    if (call is None) == (local_call is None):
        raise TypeError("An SDK binding needs either a service call or a local call")

    def grant_for(raw: HostSDKRequest) -> _Grant | None:
        if not isinstance(raw, request):
            raise TypeError(f"SDK request {type(raw).__name__} is not {request.__name__}")
        return grant(raw) if callable(grant) else grant

    async def dispatch(service: object, caller: AgentCaller, raw: HostSDKRequest) -> _SdkOutcome:
        if not isinstance(raw, request):
            raise TypeError(f"SDK request {type(raw).__name__} is not {request.__name__}")
        if local_call is not None:
            return await local_call(caller, raw)
        if call is None or service is None:
            raise RuntimeError("Capability service is unavailable")
        return await call(service, caller, raw)

    return AgentSdkBinding(
        request=request,
        grant=grant_for,
        call=dispatch,
        result=result,
        grant_label=_grant_label(grant) if grant_label is None else grant_label,
        recheck_active=recheck_active,
        grant_before_service=grant_before_service,
        service_required=service_required,
        unavailable=unavailable,
    )


def schedule_sdk_binding[Request: BaseModel](
    request: type[Request],
    *,
    call: Callable[..., Awaitable[_SdkOutcome]],
    result: type[BaseModel] | None = None,
    recheck_active: bool = False,
) -> ScheduleSdkBinding:
    def grant_for(raw: HostSDKRequest) -> None:
        if not isinstance(raw, request):
            raise TypeError(f"SDK request {type(raw).__name__} is not {request.__name__}")

    async def dispatch(
        service: object, caller: ScheduleProcessCaller, raw: HostSDKRequest
    ) -> _SdkOutcome:
        if not isinstance(raw, request):
            raise TypeError(f"SDK request {type(raw).__name__} is not {request.__name__}")
        return await call(service, caller, raw)

    return ScheduleSdkBinding(
        request=request,
        grant=grant_for,
        call=dispatch,
        result=result,
        recheck_active=recheck_active,
    )


def mcp_binding[Query: BaseModel, Result: BaseModel](
    query: type[Query],
    result: type[Result],
    call: Callable[..., Awaitable[Result]],
    *,
    caller: McpCallerRule = "none",
) -> McpBinding:
    async def dispatch(service: object, raw: BaseModel, external: ExternalCaller) -> BaseModel:
        if not isinstance(raw, query):
            raise TypeError(f"MCP query {type(raw).__name__} is not {query.__name__}")
        return await call(service, raw, external)

    return McpBinding(
        query=query,
        result=result,
        call=dispatch,
        caller=caller,
    )


def operator_binding[Request: BaseModel](
    request: type[Request],
    *,
    call: Callable[..., Awaitable[JSONAnswer]],
    placement: OperatorPlacement,
    action: OperatorAction | None = None,
    local_path: str | None = None,
    agent_addressed: bool = False,
    requires: OperatorRequirement | None = None,
    request_limit: int = MAX_OPERATOR_REQUEST,
) -> OperatorBinding:
    async def dispatch(
        service: object,
        caller: OperatorCaller,
        raw: BaseModel,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        if not isinstance(raw, request):
            raise TypeError(f"Operator request {type(raw).__name__} is not {request.__name__}")
        return await call(service, caller, raw, authorize)

    return OperatorBinding(
        request=request,
        call=dispatch,
        placement=placement,
        action=action,
        local_path=local_path,
        agent_addressed=agent_addressed,
        requires=requires,
        request_limit=request_limit,
    )
