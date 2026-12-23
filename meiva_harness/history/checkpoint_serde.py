"""Static checkpoint msgpack allowlist — the framework types that cross the
LangGraph checkpoint serde as pydantic-v2 ext objects.

LangGraph's `JsonPlusSerializer` deserializes a type only when it is named in
`allowed_msgpack_modules` (or in its built-in safe set). Without an explicit
allowlist the serializer runs permissive and warns on every checkpoint load —
"Deserializing unregistered type meiva_harness.agent.state.* ... This will be blocked in a
future version" — once per type per process start; a future langgraph blocks
unregistered types outright.
"""

from __future__ import annotations

# (module, name) pairs. The nested sub-states of `meiva_harness.agent.state_channels` are the
# only framework channel values serialized as pydantic-v2 ext objects today.
STATIC_CHECKPOINT_MSGPACK_TYPES: frozenset[tuple[str, str]] = frozenset(
    {
        ("meiva_harness.agent.state_channels", "AttachState"),
        ("meiva_harness.agent.state_channels", "AttachEntry"),
        ("meiva_harness.agent.state_channels", "CompactState"),
        ("meiva_harness.agent.state_channels", "ContextReset"),
        ("meiva_harness.agent.state_channels", "CapabilitiesState"),
    }
)
