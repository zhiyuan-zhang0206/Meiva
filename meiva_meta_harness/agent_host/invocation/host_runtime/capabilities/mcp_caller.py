# meiva:note
# MCP caller admission shared by the capability operation table: each row's caller rule must match
# its query model, and `mcp_tools` verifies any supplied or required caller through the bridge
# before dispatching the row.
# meiva:link meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from meiva_meta_harness.browser_http.external_mcp.protocol import McpToolContext

from .callers import ExternalCaller

type McpCallerRule = Literal["required", "optional", "none"]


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
            local_client_id=(
                context.local_principal.client_id if context.local_principal is not None else None
            ),
        )

    if rule == "none":
        return external(None)
    if rule == "optional" and "caller" not in query.model_fields_set:
        principal = context.local_principal or context.cloud_principal
        if principal is None or principal.agent_uuid is None:
            return external(None)
        return external(await context.require_caller(principal.agent_uuid))
    raw = getattr(query, "caller", None)
    if not isinstance(raw, str):
        raise TypeError(
            f"MCP query {type(query).__name__} does not carry a verified caller identity"
        )
    return external(await context.require_caller(raw))
