# meiva:note
# A send without a caller key gets one from the runtime, stable across retries of that call.

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import replace
from uuid import NAMESPACE_URL, uuid5

import pytest

from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import (
    SendDelivered,
    SendToAgent,
)
from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    HostSDKRequest,
    HostSDKResult,
)
from base.api_contracts.runtime.agent.identity import AgentIdentity
from base.api_contracts.runtime.execution.operation_ids import ExecutionIdentity, OperationIds
from base.daemon.host_sdk import HostSDKError
from base.daemon.tests.host_sdk_stub import HostSDKStub, host_sdk_stub
from base.tests.agent_ids import agent_uuid
from meiva import agents
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.context.process.model.context import MeivaContext


@pytest.fixture
def restore_context() -> Iterator[None]:
    previous = process_context.unbind_context()
    try:
        yield
    finally:
        process_context.unbind_context()
        if previous is not None:
            process_context.bind_context(previous)


@contextmanager
def _exec_host(*, drop: int = 0) -> Generator[tuple[HostSDKStub, MeivaContext]]:
    dropped: list[HostSDKRequest] = []

    def answer(request: HostSDKRequest) -> HostSDKResult | None:
        if len(dropped) < drop:
            dropped.append(request)
            return None
        return SendDelivered()

    with host_sdk_stub(answer) as stub:
        identity = AgentIdentity(agent_id=agent_uuid(41), owns_loop=True)
        yield stub, MeivaContext(identity=identity, environ=stub.environ)


def _execution(context: MeivaContext) -> None:
    ids = OperationIds(ExecutionIdentity(uuid5(NAMESPACE_URL, "send-test"), None))
    process_context.bind_context(replace(context, operation_ids=ids))


def _keys(stub: HostSDKStub) -> list[str]:
    return [request.operation_key for request in stub.requests if isinstance(request, SendToAgent)]


@pytest.mark.usefixtures("restore_context")
def test_each_send_has_its_own_key_and_a_replayed_execution_repeats_them() -> None:
    with _exec_host() as (stub, context):
        for _ in range(2):
            _execution(context)
            agents.send_message(7, "hi")
            agents.send_message(7, "hi")
        first, second, replayed_first, replayed_second = _keys(stub)
    assert first != second
    assert (replayed_first, replayed_second) == (first, second)


@pytest.mark.usefixtures("restore_context")
def test_a_lost_reply_raises_with_the_key_that_is_safe_to_send_again() -> None:
    with _exec_host(drop=1) as (stub, context):
        _execution(context)
        with pytest.raises(HostSDKError, match="may have been delivered") as raised:
            agents.send_message(7, "hi")
        (key,) = _keys(stub)
    assert repr(key) in str(raised.value)
