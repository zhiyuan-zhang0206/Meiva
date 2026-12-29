import hashlib
import importlib.util
import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, cast
from uuid import UUID

import pytest

from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import (
    SpawnAccepted,
    SpawnAgent,
)
from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
)
from base.daemon.host_sdk import HostSDKError
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.tests.configuration import setting_values as setting_values
from base.paths.tests.homes import unit_home as unit_home
from meiva.tests.fixtures.host_sdk import bound_host
from meiva.tests.fixtures.pin_agent import pin_agent
from meiva_harness.lm.tests.packages.model_catalog import model_catalog as model_catalog
from meiva_harness.lm.tests.packages.model_owner import model_installation as model_installation
from meiva_harness.lm.tests.packages.model_owner import sdk_model_owner as sdk_model_owner

REFERENCE = (
    Path(__file__).resolve().parents[3]
    / "meiva_builtins/skills/coordination/meiva-dynamic-workflow/references/minimal_dispatch.py"
)
TASKS = [{"id": "one", "prompt": "Analyze input one"}, {"id": "two", "prompt": "Analyze input two"}]

pytestmark = pytest.mark.usefixtures("sdk_model_owner")


class _Prepared(Protocol):
    task_id: str
    path: Path


class _Plan(Protocol):
    results: dict[str, dict[str, object]]
    pending: dict[str, object]
    prepared: list[_Prepared]


class _DispatchModule(Protocol):
    def fingerprint(self, prompt: str) -> str: ...
    def plan_dispatch(
        self,
        handoff: Path,
        tasks: list[dict[str, str]],
        state: Mapping[str, object],
        texts: dict[str, str | None],
    ) -> _Plan: ...
    def run(self, handoff: Path, tasks: list[dict[str, str]]) -> dict[str, object]: ...


def _load() -> _DispatchModule:
    spec = importlib.util.spec_from_file_location("minimal_dispatch_example", REFERENCE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast("_DispatchModule", module)


dispatch = _load()


def _as_dict(value: object) -> dict[str, object]:
    assert is_object_dict(value), f"expected JSON object, got {value!r}"
    return value


def _child(number: int) -> UUID:
    return UUID(f"0190a000-0000-7000-8000-{number:012d}")


# meiva:note
# The host as the dispatching agent 7 sees it: it gives the peers it accepts the aliases 101, 102, ...,
# refuses every spawn from `refuse_from` on, and runs `before_answer` before it answers.
@dataclass
class _Host:
    refuse_from: int | None = None
    before_answer: Callable[[], None] | None = None
    spawns: list[SpawnAgent] = field(default_factory=list[SpawnAgent])

    def answer(self, request: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
        assert isinstance(request, SpawnAgent)
        self.spawns.append(request)
        if self.before_answer is not None:
            self.before_answer()
        if self.refuse_from is not None and len(self.spawns) > self.refuse_from:
            return HostSDKRefusal(reason="unavailable")
        number = 100 + len(self.spawns)
        return SpawnAccepted(agent=_child(number), alias=number)


@pytest.fixture
def host(sdk_environment: object) -> Iterator[_Host]:
    pin_agent(7)
    scripted = _Host()
    with bound_host(scripted.answer):
        yield scripted


def _spawned(host: _Host) -> list[str]:
    return [spawn.prompt or "" for spawn in host.spawns]


def write_result(root: Path, task: dict[str, str], **overrides: object) -> None:
    value: dict[str, object] = {
        "task_id": task["id"],
        "input_hash": hashlib.sha256(task["prompt"].encode()).hexdigest(),
        "result": {"evidence": "verified"},
    }
    value.update(overrides)
    (root / f"{task['id']}.json").write_text(json.dumps(value))


def test_reentry_preserves_known_peers_and_completed_results(host: _Host, tmp_path: Path) -> None:
    first = dispatch.run(tmp_path, TASKS)
    assert first["pending"] == {"one": str(_child(101)), "two": str(_child(102))}
    assert dispatch.run(tmp_path, TASKS) == first
    assert len(_spawned(host)) == 2
    for task in TASKS:
        write_result(tmp_path, task)
    before = (tmp_path / "one.json").read_bytes()
    done = dispatch.run(tmp_path, TASKS)
    assert is_object_dict(done["results"])
    assert set(done["results"]) == {"one", "two"}
    assert done["pending"] == {}
    assert len(_spawned(host)) == 2
    assert (tmp_path / "one.json").read_bytes() == before


def test_each_peer_is_told_where_and_how_to_deliver(host: _Host, tmp_path: Path) -> None:
    _ = dispatch.run(tmp_path, TASKS)

    prompts = _spawned(host)
    assert [prompt.split("\n")[0] for prompt in prompts] == [t["prompt"] for t in TASKS]
    assert f"Write your result atomically to {tmp_path / 'one.json'}" in prompts[0]
    state = _as_dict(object_of(json.loads, (tmp_path / "dispatch.json").read_text()))
    assert [_as_dict(state[t["id"]])["phase"] for t in TASKS] == ["assigned", "assigned"]


def test_spawn_failure_persists_ambiguity_and_stops_batch(host: _Host, tmp_path: Path) -> None:
    host.refuse_from = 1

    with pytest.raises(HostSDKError):
        _ = dispatch.run(tmp_path, TASKS)
    state = _as_dict(object_of(json.loads, (tmp_path / "dispatch.json").read_text()))
    assert _as_dict(state["one"])["agent_id"] == str(_child(101))
    assert _as_dict(state["two"])["phase"] == "dispatching"
    reached = len(host.spawns)
    with pytest.raises(RuntimeError, match="ambiguous dispatch"):
        _ = dispatch.run(tmp_path, TASKS)
    assert len(host.spawns) == reached


# meiva:note
# The receipt cannot be committed atomically with the spawn. Here the disk fails between them: while the host is still answering the first spawn, a directory takes the name of the temporary file the receipt is written through.
def test_crash_after_acceptance_does_not_spawn_again(host: _Host, tmp_path: Path) -> None:
    host.before_answer = (tmp_path / "dispatch.tmp").mkdir

    with pytest.raises(OSError):
        _ = dispatch.run(tmp_path, TASKS)
    host.before_answer = None
    with pytest.raises(RuntimeError, match="ambiguous dispatch"):
        _ = dispatch.run(tmp_path, TASKS)
    assert len(_spawned(host)) == 1


@pytest.mark.parametrize(
    "overrides", [{"input_hash": "old-input"}, {"task_id": "other"}, {"result": "partial"}]
)
def test_invalid_result_stops_before_any_spawn(
    host: _Host, tmp_path: Path, overrides: dict[str, object]
) -> None:
    write_result(tmp_path, TASKS[1], **overrides)
    with pytest.raises(ValueError, match="invalid or stale"):
        _ = dispatch.run(tmp_path, TASKS)
    assert host.spawns == []


def test_changed_task_cannot_adopt_old_receipt(host: _Host, tmp_path: Path) -> None:
    _ = dispatch.run(tmp_path, TASKS)
    changed = [{"id": "one", "prompt": "Different source input"}, TASKS[1]]
    with pytest.raises(ValueError, match="changed"):
        _ = dispatch.run(tmp_path, changed)
    assert len(_spawned(host)) == 2


def test_unknown_phase_fails_before_dispatch(host: _Host, tmp_path: Path) -> None:
    state = {
        "one": {
            "input_hash": hashlib.sha256(TASKS[0]["prompt"].encode()).hexdigest(),
            "phase": "typo",
        }
    }
    (tmp_path / "dispatch.json").write_text(json.dumps(state))
    with pytest.raises(ValueError, match="unknown dispatch phase"):
        _ = dispatch.run(tmp_path, TASKS)
    assert host.spawns == []


def test_a_malformed_batch_is_refused_before_anything_is_read_or_created(
    host: _Host, tmp_path: Path
) -> None:
    handoff = tmp_path / "run"
    for tasks in (
        [],
        [{"id": "../escape", "prompt": "x"}],
        [{"id": "dup", "prompt": "x"}, {"id": "dup", "prompt": "y"}],
        [{"id": "blank", "prompt": "  "}],
    ):
        with pytest.raises(ValueError):
            _ = dispatch.run(handoff, tasks)
    assert not handoff.exists()
    assert host.spawns == []


def _plan(state: Mapping[str, object], texts: dict[str, str | None]) -> _Plan:
    return dispatch.plan_dispatch(Path("run"), TASKS, state, texts)


def _receipt(task: dict[str, str], phase: str, **fields: object) -> dict[str, object]:
    return {"input_hash": dispatch.fingerprint(task["prompt"]), "phase": phase, **fields}


def _envelope(task: dict[str, str], result: object = None) -> str:
    return json.dumps(
        {
            "task_id": task["id"],
            "input_hash": dispatch.fingerprint(task["prompt"]),
            "result": {"evidence": "ok"} if result is None else result,
        }
    )


def test_a_fresh_batch_prepares_every_task_in_order() -> None:
    plan = _plan({}, {"one": None, "two": None})

    assert [(p.task_id, p.path) for p in plan.prepared] == [
        ("one", Path("run/one.json")),
        ("two", Path("run/two.json")),
    ]
    assert (plan.results, plan.pending) == ({}, {})


def test_a_known_peer_stays_pending_and_a_finished_task_keeps_its_result() -> None:
    state = {
        "one": _receipt(TASKS[0], "assigned", agent_id=101),
        "two": _receipt(TASKS[1], "assigned", agent_id=102),
    }

    plan = _plan(state, {"one": None, "two": _envelope(TASKS[1])})

    assert plan.pending == {"one": 101}
    assert plan.results == {"two": {"evidence": "ok"}}
    assert plan.prepared == []


def test_a_result_wins_over_an_unreconciled_intent() -> None:
    state = {
        "one": _receipt(TASKS[0], "dispatching"),
        "two": _receipt(TASKS[1], "assigned", agent_id=5),
    }

    plan = _plan(state, {"one": _envelope(TASKS[0]), "two": None})

    assert plan.results == {"one": {"evidence": "ok"}}
    assert plan.pending == {"two": 5}


def test_an_intent_without_a_receipt_or_result_is_ambiguous() -> None:
    with pytest.raises(RuntimeError, match="ambiguous dispatch for one"):
        _plan({"one": _receipt(TASKS[0], "dispatching")}, {"one": None, "two": None})


def test_the_receipt_check_precedes_the_result_check_of_the_same_task() -> None:
    changed = {"one": {"input_hash": "old", "phase": "assigned", "agent_id": 1}}

    with pytest.raises(ValueError, match="task one changed"):
        _plan(changed, {"one": "not json at all", "two": None})


@pytest.mark.parametrize(
    "text",
    [
        json.dumps({"task_id": "one", "input_hash": "stale", "result": {}}),
        json.dumps({"task_id": "two", "input_hash": "x", "result": {}}),
        json.dumps({"task_id": "one", "result": "partial"}),
        json.dumps(["not", "an", "object"]),
    ],
)
def test_a_result_that_is_not_this_tasks_current_envelope_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match=r"invalid or stale result: run/one\.json"):
        _plan({}, {"one": text, "two": None})


def test_unparseable_result_text_is_an_error_not_an_absent_result() -> None:
    with pytest.raises(json.JSONDecodeError):
        _plan({}, {"one": "{", "two": None})
