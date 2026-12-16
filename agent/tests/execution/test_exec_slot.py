from pathlib import Path
from typing import Annotated

import pytest
from pydantic import BaseModel, Field

import agent.execution.child as exec_child
from agent.state import (
    BaseAgentState,
    CompactState,
    PluginStateHandle,
    build_agent_state,
    compact_version,
)
from base.packages.plugins.extensions import ExtensionRegistry, PluginContributions
from meiva.sdk_surface import process_context


@pytest.fixture(autouse=True)
def _unbound():
    process_context.unbind_exec_turn()
    yield
    process_context.unbind_exec_turn()


def _set_union(current: set[str], new: set[str]) -> set[str]:
    return current | new


def test_in_exec_turn_follows_the_bound_slot():
    assert process_context.in_exec_turn() is False
    process_context.set_state(BaseAgentState())
    assert process_context.in_exec_turn() is True
    process_context.unbind_exec_turn()
    assert process_context.in_exec_turn() is False


def test_state_slots_do_not_exist_outside_an_exec_turn():
    sdk = exec_child.import_runtime(0.0).meiva
    for read in (lambda: sdk.state, lambda: sdk.state_update):
        with pytest.raises(
            process_context.PluginStateOutsideTurnError, match="only inside execute_code"
        ):
            read()
    assert isinstance(process_context.PluginStateOutsideTurnError("x"), AttributeError)
    assert not hasattr(sdk, "state")
    assert not hasattr(sdk, "state_update")


def test_state_slots_are_readable_once_bound_and_gone_after_unbind():
    process_context.set_state(BaseAgentState())
    process_context.set_state_update({})
    sdk = exec_child.import_runtime(0.0).meiva
    assert sdk.state_update == {}
    process_context.unbind_exec_turn()
    with pytest.raises(process_context.PluginStateOutsideTurnError):
        _ = sdk.state
    with pytest.raises(process_context.PluginStateOutsideTurnError):
        _ = sdk.state_update


def test_state_cannot_be_assigned_none():
    with pytest.raises(TypeError, match="unbind_exec_turn"):
        process_context.set_state(None)


def test_compact_version_reads_the_bound_snapshot_and_refuses_outside_a_turn():
    with pytest.raises(process_context.PluginStateOutsideTurnError):
        compact_version()
    process_context.set_state(BaseAgentState(compact=CompactState(version=3)))
    assert compact_version() == 3


class _SeenState(BaseModel):
    seen: Annotated[set[str], _set_union] = Field(default_factory=set)
    counter: int = 0


def test_handle_read_and_update_outside_a_turn_raise_the_slot_error():
    handle = PluginStateHandle(_SeenState, "demo")
    with pytest.raises(process_context.PluginStateOutsideTurnError):
        handle.read()
    with pytest.raises(process_context.PluginStateOutsideTurnError):
        handle.update({"counter": 1})


def test_handle_view_and_delta_are_pure_over_the_graph_state():
    state_cls = build_agent_state(
        ExtensionRegistry((("demo", PluginContributions(state=(_SeenState,))),))
    )
    fields: dict[str, object] = {"demo__counter": 5, "demo__seen": {"a"}}
    graph_state = state_cls.model_validate({"messages": [], "halted": False, **fields})
    handle = PluginStateHandle(_SeenState, "demo")

    assert not process_context.in_exec_turn()
    view = handle.view(graph_state)
    assert (view.counter, view.seen) == (5, {"a"})
    assert handle.delta({"counter": 6, "seen": {"b"}}) == {"demo__counter": 6, "demo__seen": {"b"}}
    with pytest.raises(ValueError, match="unknown field"):
        handle.delta({"typo": 1})


def test_child_clients_are_lazy_and_released_when_the_process_ends(tmp_path: Path) -> None:
    from agent.execution.protocol import read_result
    from agent.tests.execution.test_exec_child import spawn_real_child

    marker = tmp_path / "closed"
    code = f"""
import meiva
from base.agents.context.clients import ClientSet
from pathlib import Path

class Conn:
    def close(self):
        Path({str(marker)!r}).write_text("closed")

ClientSet._build_gateway = lambda self: Conn()
clients = meiva.context.clients
print("before:", clients._gateway is None)
clients.gateway
print("after:", clients._gateway.__class__.__name__)
print("marker before exit:", Path({str(marker)!r}).exists())
"""
    proc, _request, result = spawn_real_child(tmp_path, code)

    assert proc.returncode == 0, proc.stderr
    assert read_result(result).kind == "done"
    assert "before: True" in proc.stdout
    assert "after: Conn" in proc.stdout
    assert "marker before exit: False" in proc.stdout
    assert marker.read_text() == "closed"
