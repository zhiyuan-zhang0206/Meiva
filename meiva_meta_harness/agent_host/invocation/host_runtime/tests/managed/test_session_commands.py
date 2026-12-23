import json
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from meiva_meta_harness.agent_host.invocation.host_local import HostScopeCheck
from meiva_meta_harness.browser_http.contracts.receipts import (
    CancelTurnReceipt,
    CompactQueuedReceipt,
    SendReceipt,
)
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal, PrincipalNotAuthorizedError
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts

from ...capabilities.tests.service_fixture import ROOT, capability_host
from ...routes import LocalRoutes


@dataclass
class SessionCommands:
    compactions: list[tuple[UUID, str]] = field(default_factory=list[tuple[UUID, str]])
    stops: list[str] = field(default_factory=list[str])

    def running_turn_id(self, agent: UUID) -> str | None:
        del agent
        return "harness-turn"

    async def queue_compact(self, agent: UUID, operation_key: str) -> None:
        self.compactions.append((agent, operation_key))

    async def request_cancel(
        self, agent: UUID, *, turn_id: str, authorize: HostScopeCheck | None = None
    ) -> bool:
        del agent, authorize
        if turn_id != "harness-turn":
            return False
        self.stops.append(turn_id)
        return True

    async def read_reply(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        del agent, inbox_id, authorize
        return None


@pytest.mark.parametrize("harness", [Harness.MEIVA, Harness.CODEX])
async def test_composer_compact_is_a_control_for_every_managed_harness(
    tmp_path: Path, harness: Harness
) -> None:
    writes = capability_host(tmp_path).writes
    commands = SessionCommands()
    routes = LocalRoutes(writes, commands, {ROOT: harness}, OriginPrincipal("user:fixture"))
    key = "node-send-v2:00000000-0000-4000-9000-00000000f016"

    def body(text: str) -> bytes:
        return json.dumps({"agent": str(ROOT), "operation_key": key, "content": text}).encode()

    submit = routes.build(None)["POST", "/host-local/inbox"]
    status, raw, _ = await submit(body(" /compact "))
    assert status == 202
    assert CompactQueuedReceipt.model_validate_json(raw) == CompactQueuedReceipt(
        kind="compact_queued", agent=ROOT, operation_key=key
    )
    assert commands.compactions == [(ROOT, key)]
    with writes.local_turn_transaction(ROOT, write=False) as (conn, _):
        assert read_inbound_facts(conn, ROOT, after_id=0, limit=3) == []

    status, raw, _ = await submit(body("/compact this section"))
    assert status == 200
    receipt = SendReceipt.model_validate_json(raw)
    with writes.local_turn_transaction(ROOT, write=False) as (conn, _):
        facts = read_inbound_facts(conn, ROOT, after_id=0, limit=3)
    assert [(fact.receipt.inbox_id, fact.content) for fact in facts] == [
        (receipt.inbox_id, "/compact this section")
    ]


async def test_unauthorized_compact_does_not_reach_the_lane(tmp_path: Path) -> None:
    writes = capability_host(tmp_path).writes
    commands = SessionCommands()
    routes = LocalRoutes(writes, commands, {ROOT: Harness.MEIVA}, OriginPrincipal("user:fixture"))

    def refuse(_state: object) -> None:
        raise PrincipalNotAuthorizedError("denied test scope")

    body = json.dumps(
        {
            "agent": str(ROOT),
            "operation_key": "node-send-v2:00000000-0000-4000-9000-00000000f017",
            "content": "/compact",
        }
    ).encode()
    status, _, _ = await routes.apply_user("send", ROOT, body, refuse)
    assert status == 404
    assert commands.compactions == []


async def test_cancel_addresses_a_live_turn_with_no_inbox_row(tmp_path: Path) -> None:
    writes = capability_host(tmp_path).writes
    commands = SessionCommands()
    routes = LocalRoutes(writes, commands, {ROOT: Harness.MEIVA}, OriginPrincipal("user:fixture"))
    cancel = routes.build(None)["POST", "/host-local/cancel"]

    for turn_id, accepted in (("retired-turn", False), ("harness-turn", True)):
        status, raw, _ = await cancel(json.dumps({"agent": str(ROOT), "turn_id": turn_id}).encode())
        assert status == 200
        assert CancelTurnReceipt.model_validate_json(raw) == CancelTurnReceipt(
            agent=ROOT, turn_id=turn_id, cancel_requested=accepted
        )
    assert commands.stops == ["harness-turn"]
