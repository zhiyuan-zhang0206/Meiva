from __future__ import annotations

import importlib.util
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path
from types import ModuleType
from uuid import UUID

import pytest

from base.api_contracts.host.agent_roster import AgentDirectoryRow
from meiva.sdk_surface import process_context
from meiva.support.context import MeivaContext
from meiva.support.context.tests.agents import fixture_identity
from meiva.support.host_sdk import (
    AgentStatusRead,
    CallerIdentity,
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
    IdentifyCaller,
    ReadAgentStatus,
    SendDelivered,
    SendToAgent,
)
from meiva.support.tests.host_sdk.host_sdk_stub import HostSDKStub, host_sdk_stub

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SNIPPET_PATH = "meiva_builtins/skills/coordination/meiva-goal/scripts/watch_idle.py"

type Answer = HostSDKResult | HostSDKRefusal

_LAUNCHER = UUID("0190a5b8-0000-7000-8000-000000000007")
_TARGET = AgentDirectoryRow(uuid="0190a000-0000-7000-8000-00000000f001", alias=42, label="Worker")


def _load_snippet() -> ModuleType:
    spec = importlib.util.spec_from_file_location("goal_watch_idle", _REPO_ROOT / _SNIPPET_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# meiva:note
# The watcher runs in the launching agent's background shell, so it reaches the host through
# that agent's SDK socket: status reads answer in the order a test scripts them, and the wake is
# accepted.
def _host(statuses: list[Answer]) -> Callable[[HostSDKRequest], Answer]:
    def answer(request: HostSDKRequest) -> Answer:
        if isinstance(request, ReadAgentStatus) and statuses:
            return statuses.pop(0)
        if isinstance(request, IdentifyCaller):
            return CallerIdentity(agent=_LAUNCHER, workspace=Path("/workspace"), alias=7)
        if isinstance(request, SendToAgent):
            return SendDelivered()
        return HostSDKRefusal(reason="invalid_request")

    return answer


@pytest.fixture
def bound_watcher() -> Iterator[Callable[[list[Answer]], HostSDKStub]]:
    previous = process_context.bound_context()
    stack = ExitStack()

    def bind(statuses: list[Answer]) -> HostSDKStub:
        stub = stack.enter_context(host_sdk_stub(_host(statuses)))
        process_context.bind_context(
            MeivaContext(identity=fixture_identity(7, owns_loop=False), environ=stub.environ)
        )
        return stub

    try:
        with stack:
            yield bind
    finally:
        if previous is None:
            _ = process_context.unbind_context()
        else:
            process_context.bind_context(previous)


def test_an_already_idle_target_wakes_on_the_first_read(
    bound_watcher: Callable[[list[Answer]], HostSDKStub],
) -> None:
    host = bound_watcher([AgentStatusRead(status="idling", agent=_TARGET)])
    vars(_load_snippet())["watch"](42, interval_s=0)
    [read, _identity, wake] = host.requests
    assert read == ReadAgentStatus(target=42)
    assert isinstance(wake, SendToAgent)
    assert wake.target == _LAUNCHER


def test_watch_reads_status_until_idle_through_a_host_refusal(
    bound_watcher: Callable[[list[Answer]], HostSDKStub],
) -> None:
    host = bound_watcher(
        [
            HostSDKRefusal(reason="unavailable"),
            AgentStatusRead(status="running", agent=_TARGET),
            AgentStatusRead(status="idling", agent=_TARGET),
        ]
    )
    vars(_load_snippet())["watch"](42, interval_s=0)
    *reads, _identity, wake = host.requests
    assert reads == [ReadAgentStatus(target=42)] * 3
    assert isinstance(wake, SendToAgent)
    assert "target an agent idled" in wake.content


def test_watch_retries_unavailable_as_a_failed_status_observation(
    bound_watcher: Callable[[list[Answer]], HostSDKStub],
    capsys: pytest.CaptureFixture[str],
) -> None:
    host = bound_watcher(
        [
            AgentStatusRead(status="unavailable", agent=_TARGET),
            AgentStatusRead(status="unavailable", agent=_TARGET),
            AgentStatusRead(status="running", agent=_TARGET),
            AgentStatusRead(status="idling", agent=_TARGET),
        ]
    )
    vars(_load_snippet())["watch"](42, interval_s=0)
    *reads, _identity, wake = host.requests
    assert reads == [ReadAgentStatus(target=42)] * 4
    assert isinstance(wake, SendToAgent)
    assert wake.target == _LAUNCHER
    output = capsys.readouterr().out
    assert output.count("status read failed") == 1
    assert "status read recovered" in output
