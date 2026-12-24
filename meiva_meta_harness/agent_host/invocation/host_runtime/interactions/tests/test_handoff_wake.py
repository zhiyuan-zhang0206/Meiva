"""The wake a harness switch asks for follows the inputs that open a turn."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_kind import InboxKind
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    HarnessTransition,
    StoredRuntimePin,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions import runtime_overrides
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.quiet_notice import QUIET_NOTICE_PAYLOAD
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER

_AT = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _writes(path: Path) -> HostLocalWrites:
    (path / str(AGENT)).mkdir(parents=True)
    node = HostLocalNode(
        path, path / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _origin, target: target == AGENT, _NoWake())
    writes.activate(AGENT)
    record_hosted(node.host_db, AGENT)
    return writes


def _pin() -> StoredRuntimePin:
    return StoredRuntimePin(
        harness=Harness.CODEX,
        model="gpt-fixture",
        reasoning_effort=None,
        transition=HarnessTransition(
            from_harness=Harness.CLAUDE_CODE,
            to_harness=Harness.CODEX,
            reason="the user requested a harness switch",
            decided_at=_AT,
            wake=True,
        ),
    )


def _message(writes: HostLocalWrites) -> None:
    _ = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey("user-message"),
            InboxKind.USER,
            "hello",
        )
    )


def _quiet_notice(writes: HostLocalWrites) -> None:
    _ = writes.store_notice(
        InboundRequest(
            AGENT,
            OriginPrincipal("system"),
            OperationKey("quiet-notice"),
            InboxKind.SYSTEM_NOTICE,
            "quiet notice",
            payload_json=QUIET_NOTICE_PAYLOAD,
        )
    )


@pytest.mark.parametrize(
    ("message", "notice", "wake"),
    [(False, False, True), (False, True, True), (True, False, False), (True, True, False)],
)
def test_a_switch_wakes_only_when_no_other_input_opens_the_turn(
    tmp_path: Path, message: bool, notice: bool, wake: bool
) -> None:
    writes = _writes(tmp_path)
    if message:
        _message(writes)
    if notice:
        _quiet_notice(writes)

    switched = runtime_overrides.switch_handoff(writes, AGENT, _pin(), None)

    assert switched is not None and switched.transition is not None
    assert switched.transition.wake is wake
