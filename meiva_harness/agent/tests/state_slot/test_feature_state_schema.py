"""`plugin_state_schema` / `build_agent_state(extensions)`: feature state is a declaration, validated
and turned into a class per registry — nothing process-global is mutated by a declaration.

The core-key rejection (every BaseAgentState field other than `messages`) is covered next to the
exec-node tests in `test_state_slot.py`.
"""

from collections.abc import Mapping
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, Field

from base.host.boundary.untyped import object_mapping, object_of
from meiva.support.context.extensions import ExtensionRegistry, FeatureContributions
from meiva_harness.agent.state import (
    build_agent_state,
    plugin_state_schema,
)


def _namespace_values(namespace: object) -> Mapping[str, object]:
    assert isinstance(namespace, SimpleNamespace)
    return object_mapping(vars(namespace))


def _registry(*plugins: tuple[str, type[BaseModel]]) -> ExtensionRegistry:
    return ExtensionRegistry(
        tuple((name, FeatureContributions(state=(cls,))) for name, cls in plugins)
    )


class _Private(BaseModel):
    counter: int = 0
    tags: set[str] = Field(default_factory=set)


def test_private_fields_get_the_plugin_prefix_and_the_namespace_view_works() -> None:
    state_cls = build_agent_state(_registry(("demo", _Private)))

    assert {"demo__counter", "demo__tags"} <= set(state_cls.model_fields)
    assert "counter" not in state_cls.model_fields
    state = state_cls(demo__counter=3, demo__tags={"a"})  # pyright: ignore[reportCallIssue]
    ns = _namespace_values(object_of(getattr, state, "demo"))
    assert (ns["counter"], ns["tags"]) == (3, {"a"})
    with pytest.raises(AttributeError, match="demo"):
        _namespace_values(object_of(getattr, state, "other"))


def test_a_mismatched_messages_annotation_raises() -> None:
    class _WrongMessages(BaseModel):
        messages: list[str] = Field(default_factory=list)

    with pytest.raises(ValueError, match="base field 'messages'"):
        plugin_state_schema(_registry(("demo", _WrongMessages)))
