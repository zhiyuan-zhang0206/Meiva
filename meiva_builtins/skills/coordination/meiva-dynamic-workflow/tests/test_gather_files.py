# meiva:note
# The checkpoint watcher template: what has landed, how many files it waits for, and the wake.

import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Protocol, cast

import pytest

from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import (
    SendDelivered,
    SendToAgent,
)
from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
)
from base.daemon.tests.host_sdk_stub import HostSDKStub
from meiva.tests.fixtures.host_sdk import bound_host
from meiva.tests.fixtures.pin_agent import pin_agent
from meiva_builtins.skills.tests.skill_script import load_skill_script


class _Checkpoint(Protocol):
    handoff_dir: str
    expected_files: tuple[str, ...]
    match_glob: str
    required_count: int
    orchestrator_id: str


class _CheckpointFactory(Protocol):
    def __call__(
        self,
        handoff_dir: str,
        expected_files: tuple[str, ...],
        match_glob: str,
        required_count: int,
        orchestrator_id: str,
    ) -> _Checkpoint: ...


class _GatherModule(Protocol):
    WAKE_OPERATION_KEY: str
    Checkpoint: _CheckpointFactory

    def landed(self, checkpoint: _Checkpoint) -> list[str]: ...
    def threshold(self, checkpoint: _Checkpoint) -> int: ...
    def watch(self, checkpoint: _Checkpoint, interval_s: float = 3.0) -> None: ...


_ORCHESTRATOR = "42"
gather = cast(
    _GatherModule,
    load_skill_script("coordination", "meiva-dynamic-workflow", "references", "gather_files.py"),
)


def _checkpoint(
    directory: Path,
    expected: tuple[str, ...] = (),
    *,
    glob: str = "",
    required: int = 0,
) -> _Checkpoint:
    return gather.Checkpoint(str(directory), expected, glob, required, _ORCHESTRATOR)


def _accept(request: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
    assert isinstance(request, SendToAgent)
    return SendDelivered()


@pytest.fixture
def orchestrator(sdk_environment: object) -> Iterator[HostSDKStub]:
    pin_agent(7)
    with bound_host(_accept) as host:
        yield host


def test_landed_by_glob_lists_sorted_matches_whatever_the_names(tmp_path: Path) -> None:
    for name in ("w5_feedback_2.json", "w5_feedback_1.json", "w4_other.json"):
        (tmp_path / name).write_text("{}")

    checkpoint = _checkpoint(tmp_path, glob="w5_feedback_*.json", required=2)

    assert gather.landed(checkpoint) == ["w5_feedback_1.json", "w5_feedback_2.json"]


def test_a_glob_without_a_count_and_an_empty_checkpoint_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="needs an explicit REQUIRED_COUNT"):
        gather.threshold(_checkpoint(tmp_path, glob="*.json"))
    with pytest.raises(ValueError, match="configure EXPECTED_FILES"):
        gather.threshold(_checkpoint(tmp_path))


def test_a_k_of_n_checkpoint_wakes_when_the_kth_file_lands(
    orchestrator: HostSDKStub, tmp_path: Path
) -> None:
    (tmp_path / "a.json").write_text("{}")
    checkpoint = _checkpoint(tmp_path, ("a.json", "b.json", "c.json"), required=2)

    def second_file_lands() -> None:
        (tmp_path / "b.json").write_text("{}")

    timer = threading.Timer(0.1, second_file_lands)
    timer.start()
    try:
        gather.watch(checkpoint, 0.01)
    finally:
        timer.cancel()
        timer.join()

    [sent] = orchestrator.requests
    assert isinstance(sent, SendToAgent)
    assert (sent.target, sent.operation_key) == (int(_ORCHESTRATOR), gather.WAKE_OPERATION_KEY)
    assert sent.content == f"checkpoint reached in {tmp_path} (2/2): a.json, b.json"
