# meiva:note
# The caller principals and MCP caller admission of the capability operation table: the SDK agent
# process, the SDK schedule process, the detached background-shell completion, the verified
# external MCP caller context and the user principal. Kept apart from the service so the table,
# routes and self-operation helpers can share them without a module cycle.
# meiva:link meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from meiva_meta_harness.browser_http.external_mcp.protocol import McpToolContext

type McpCallerRule = Literal["required", "optional", "none"]


@dataclass(frozen=True, slots=True)
class CapabilityRouting:
    resolve_target: Callable[[int | str], UUID | None]
    alias_for: Callable[[UUID], int | None]


@dataclass(frozen=True, slots=True)
class AgentCaller:
    agent: UUID
    workspace: Path | None = None
    alias_for: Callable[[UUID], int | None] | None = None


@dataclass(frozen=True, slots=True)
class ExternalCaller:
    caller: str | None
    cloud_client_id: str | None = None
    local: bool = False


@dataclass(frozen=True, slots=True)
class ScheduleProcessCaller:
    """A schedule script run the engine still lists as running: the Agent that owns the schedule,
    or None for the machine's, and the operation key of the run."""

    owner: UUID | None = None
    run_key: str = ""


@dataclass(frozen=True, slots=True)
class DetachedShellCaller:
    agent: UUID | None
    completion_token: str | None


# meiva:note
# The user principal: an authenticated user call (Browser HTTP session or gateway
# bearer, or a cluster peer relaying one). It is explicit at the service so an agent or external
# MCP caller can never reach a user binding.
@dataclass(frozen=True, slots=True)
class UserCaller:
    node: str


def validate_mcp_caller_query(key: str, query: type[BaseModel], caller: McpCallerRule) -> None:
    field = query.model_fields.get("caller")
    rule = str(caller)
    match rule:
        case "none":
            if field is not None:
                raise ValueError(f"MCP binding {key} takes no caller field")
        case "required":
            if field is None or not field.is_required():
                raise ValueError(f"MCP binding {key} requires a caller field")
        case "optional":
            if field is None or field.is_required():
                raise ValueError(f"MCP binding {key} has a non-required caller field")
        case _:
            raise ValueError(f"MCP binding {key} has unknown caller rule {caller!r}")


async def admit_mcp_caller(
    rule: McpCallerRule, query: BaseModel, context: McpToolContext
) -> ExternalCaller:
    def external(caller: str | None) -> ExternalCaller:
        return ExternalCaller(
            caller,
            cloud_client_id=(
                context.cloud_principal.client_id if context.cloud_principal is not None else None
            ),
            local=context.local,
        )

    if rule == "none":
        return external(None)
    if rule == "optional" and "caller" not in query.model_fields_set:
        principal = context.cloud_principal
        if principal is None or principal.agent_uuid is None:
            return external(None)
        return external(await context.require_caller(principal.agent_uuid))
    raw = getattr(query, "caller", None)
    if not isinstance(raw, str):
        raise TypeError(
            f"MCP query {type(query).__name__} does not carry a verified caller identity"
        )
    return external(await context.require_caller(raw))
