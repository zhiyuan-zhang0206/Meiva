from pathlib import Path
from typing import Annotated

import pytest
from pydantic import BaseModel, Field

import meiva_harness.agent.execution.child as exec_child
from meiva.sdk_surface.context.process import process_context
from meiva.tests.fixtures.exec_slot import unbind_exec_turn
from meiva_harness.agent.state import (
    PluginStateHandle,
    build_agent_state,
)
from meiva_harness.context.extensions import ExtensionRegistry, FeatureContributions


@pytest.fixture(autouse=True)
def _unbound():
    unbind_exec_turn()
    yield
    unbind_exec_turn()


def _set_union(current: set[str], new: set[str]) -> set[str]:
    return current | new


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


class _SeenState(BaseModel):
    seen: Annotated[set[str], _set_union] = Field(default_factory=set)
    counter: int = 0


def test_handle_view_and_delta_are_pure_over_the_graph_state():
    state_cls = build_agent_state(
        ExtensionRegistry((("demo", FeatureContributions(state=(_SeenState,))),))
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
    from meiva_harness.agent.execution.protocol import read_result
    from meiva_harness.agent.tests.execution.test_exec_child import spawn_real_child

    marker = tmp_path / "closed"
    code = f"""
import meiva
from pathlib import Path

class Conn:
    def close(self):
        Path({str(marker)!r}).write_text("closed")

clients = meiva.context.clients
print("before:", Conn not in clients._made)
clients.get(Conn)
print("after:", clients._made[Conn].__class__.__name__)
print("marker before exit:", Path({str(marker)!r}).exists())
"""
    proc, _request, result = spawn_real_child(tmp_path, code)

    assert proc.returncode == 0, proc.stderr
    assert read_result(result).kind == "done"
    assert "before: True" in proc.stdout
    assert "after: Conn" in proc.stdout
    assert "marker before exit: False" in proc.stdout
    assert marker.read_text() == "closed"
