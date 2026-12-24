from pathlib import Path
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter

from base.api_contracts.agent_contract import Harness
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    TurnEvidencePlan,
    write_projection,
)
from meiva_meta_harness.agent_host.invocation.settlement.settled_input import settle_without_record
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT

from ...capabilities.user.contracts import HarnessTransition
from ...interactions.runtime_overrides import prepare_handoff
from ...routes import LocalRoutes
from ..host_fixture import fixed_now, fixture_host, submit_chat

_OBJECT = TypeAdapter(dict[str, JsonValue])
_ITEMS = TypeAdapter(list[dict[str, JsonValue]])
_USER = OriginPrincipal("user:fixture")


def _record_turn(
    writes: HostLocalWrites,
    identity: str,
    inbox_id: int | None,
    *,
    failed: bool = False,
    reply_text: str | None = "Projected reply",
) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        fact = None if inbox_id is None else read_inbound_fact(conn, AGENT, inbox_id)
        assert fact is not None or inbox_id is None
        result = ProjectedTurnResult(
            harness="claude_code",
            session_id="fixture-session",
            provider_turn_id=identity,
        )
        observation = TurnObservation(
            result,
            ProjectedTurnStatus.FAILED if failed else ProjectedTurnStatus.COMPLETED,
            () if fact is None else (fact.receipt.inbox_operation_id,),
            origin="harness" if fact is None else "input",
            failure_reason=ProjectedTurnFailure.PROVIDER_FAILED if failed else None,
        )
        _ = write_projection(
            conn,
            observation,
            TurnEvidencePlan((), not failed, "naive", None if failed else reply_text),
            now=fixed_now(),
        )


class _IdleDelivery:
    def running_turn_id(self, agent: UUID) -> str | None:
        return None

    async def queue_compact(self, agent: UUID, operation_key: str) -> None:
        raise AssertionError("Read routes never queue compaction")

    async def request_cancel(self, agent: UUID, *, turn_id: str) -> bool:
        raise AssertionError("Read routes never interrupt")

    async def read_reply(self, agent: UUID, inbox_id: int) -> str | None:
        return None


def _routes(writes: HostLocalWrites, projection: ProjectionReader | None) -> LocalRoutes:
    return LocalRoutes(
        writes,
        _IdleDelivery(),
        {AGENT: Harness.CLAUDE_CODE},
        _USER,
        projection=projection,
    )


async def test_projection_reads_reply_in_timeline_and_last_message(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "hello")
    _record_turn(writes, "reply", inbox_id)
    reader = ProjectionReader(writes, now=fixed_now)
    routes = _routes(writes, reader)
    status, raw, _ = await routes.apply_user(
        "timeline",
        AGENT,
        _OBJECT.dump_json({"agent": str(AGENT)}),
    )
    assert status == 200
    items = _ITEMS.validate_python(_OBJECT.validate_json(raw)["items"])
    assert [(row["kind"], row["status"]) for row in items] == [
        ("user_message", "completed"),
        ("assistant_message", "completed"),
    ]
    assert items[1]["payload"] == "Projected reply"
    assert await reader.read_latest_reply(AGENT) == "Projected reply"


async def test_published_reply_without_body_is_unavailable(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "hello")
    _record_turn(writes, "reply", inbox_id, reply_text=None)
    reader = ProjectionReader(writes, now=fixed_now)
    assert await reader.read_latest_reply(AGENT) is None


async def _handoff(reader: ProjectionReader) -> str:
    transition = HarnessTransition(
        from_harness=Harness.CLAUDE_CODE,
        to_harness=Harness.CODEX,
        reason="fixture switch",
        decided_at=fixed_now(),
    )
    request = await prepare_handoff(reader, AGENT, transition, None, "revision")
    assert request.payload_json is not None
    return request.payload_json


async def test_a_switch_leaves_out_a_reply_that_cannot_be_read_and_says_so(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    reader = ProjectionReader(writes, now=fixed_now)
    for name in ("first", "second"):
        inbox_id = submit_chat(writes, f"{name} question")
        _record_turn(writes, name, inbox_id, reply_text=f"{name} answer")
    assert "could not be read" not in await _handoff(reader)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(
            """UPDATE timeline_items SET meta_json = '{"reply_mode": "unknown"}' """
            "WHERE payload = 'second answer'"
        )

    payload = await _handoff(reader)

    assert "Human: first question\\nVisible reply: first answer" in payload
    assert "Human: second question" in payload
    assert "second answer" not in payload
    assert "1 timeline row could not be read and is left out" in payload
    # The previous reply that the next session is told of comes from the same rows.
    assert await reader.read_latest_reply(AGENT) == "first answer"


@pytest.mark.parametrize("running", [False, True])
async def test_handoff_counts_only_pending_inputs_and_excludes_autonomous_replies(
    tmp_path: Path,
    running: bool,
) -> None:
    writes = fixture_host(tmp_path)
    finished = submit_chat(writes, "finished input")
    _record_turn(writes, "finished", finished)
    failed = submit_chat(writes, "failed input")
    _record_turn(writes, "failed", failed, failed=True)
    stopped = submit_chat(writes, "stopped input")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        settle_without_record(conn, (stopped,), None)
    pending = submit_chat(writes, "waiting input")
    for index in range(40):
        _record_turn(writes, f"autonomous {index}", None)
    reader = ProjectionReader(
        writes,
        running_inputs=lambda _agent: (pending,) if running else (),
        now=fixed_now,
    )
    payload = await _handoff(reader)
    assert f"Unprocessed inbox: {0 if running else 1}." in payload
    assert "Visible reply: Projected reply" in payload
    assert "waiting input" not in payload
