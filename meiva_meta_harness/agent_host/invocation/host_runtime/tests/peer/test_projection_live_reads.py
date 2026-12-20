from pathlib import Path
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter

from base.api_contracts.agent_contract import Harness
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites, HostScopeCheck
from meiva_meta_harness.agent_host.invocation.host_turn_projection import ProjectedTurnQuery
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    write_projection,
)
from meiva_meta_harness.cluster.authority.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact

from ...capabilities.user.contracts import HarnessTransition
from ...interactions.runtime_overrides import prepare_handoff
from ...routes import LocalRoutes
from ..host_fixture import fixed_now, fixture_host, submit_chat

_OBJECT = TypeAdapter(dict[str, JsonValue])
_USER = OriginPrincipal("user:fixture")


class _ReplyEvidence:
    def read_reply(self, query: ProjectedTurnQuery) -> str | None:
        return "Projected reply"

    def read_work(self, query: ProjectedTurnQuery) -> None:
        return None

    def read_input_timestamp(self, query: ProjectedTurnQuery) -> str | None:
        return None


def _record_turn(
    writes: HostLocalWrites, identity: str, inbox_id: int | None, *, failed: bool = False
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
            profile=RecordProfile("claude_code"),
            now=fixed_now(),
            has_reply=not failed,
        )


class _IdleDelivery:
    def running_turn_id(self, agent: UUID) -> str | None:
        return None

    def queue_compact(self, agent: UUID, operation_key: str) -> None:
        raise AssertionError("Read routes never queue compaction")

    def request_cancel(
        self, agent: UUID, *, turn_id: str, authorize: HostScopeCheck | None = None
    ) -> bool:
        raise AssertionError("Read routes never interrupt")

    async def read_reply(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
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
    reader = ProjectionReader(writes, evidence=lambda _agent, _: _ReplyEvidence(), now=fixed_now)
    routes = _routes(writes, reader)
    status, raw, _ = await routes.apply_user(
        "timeline",
        AGENT,
        _OBJECT.dump_json({"agent": str(AGENT), "order": "asc"}),
        lambda _state: None,
    )
    assert status == 200
    (row,) = TypeAdapter(list[dict[str, JsonValue]]).validate_python(
        _OBJECT.validate_json(raw)["entries"]
    )
    assert row["status"] == "completed" and row["reply"] == "Projected reply"
    assert await reader.read_latest_reply(AGENT, authorize=lambda _state: None) == "Projected reply"


async def test_timeline_preserves_historical_quota_entries(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    warning = InboundRequest(
        AGENT,
        OriginPrincipal("system"),
        OperationKey("quota-warning:old"),
        "quota_warning",
        "Previous window warning",
        None,
    )
    retry = InboundRequest(
        AGENT, _USER, OperationKey("quota-retry:old"), "quota_retry", "Earlier retry", None
    )
    _ = writes.accept(warning)
    inbox_id = writes.accept(retry).receipt.inbox_id
    _record_turn(writes, "retried", inbox_id)
    reader = ProjectionReader(writes, evidence=lambda _agent, _: _ReplyEvidence(), now=fixed_now)

    status, raw, _ = await _routes(writes, reader).apply_user(
        "timeline",
        AGENT,
        _OBJECT.dump_json({"agent": str(AGENT), "order": "asc"}),
        lambda _state: None,
    )

    assert status == 200
    warning_row, retry_row = TypeAdapter(list[dict[str, JsonValue]]).validate_python(
        _OBJECT.validate_json(raw)["entries"]
    )
    assert (warning_row["kind"], warning_row["status"]) == ("quota_warning", "received")
    assert (retry_row["kind"], retry_row["status"]) == ("quota_retry", "completed")
    assert retry_row["reply"] == "Projected reply"


async def test_published_reply_without_record_is_unavailable(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "hello")
    _record_turn(writes, "reply", inbox_id)
    reader = ProjectionReader(writes, now=fixed_now)
    resolved = await reader.resolve_turn(
        AGENT,
        inbox_id,
        authorize=None,
        replay_work=False,
        need_reply=True,
        need_timestamp=False,
    )
    assert resolved.reply is None and resolved.reply_unavailable


async def test_running_turn_reads_the_live_session_state(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "running")
    reader = ProjectionReader(writes, running_inputs=lambda _agent: (inbox_id,))
    status, raw, _ = await _routes(writes, reader).apply_user(
        "timeline",
        AGENT,
        _OBJECT.dump_json({"agent": str(AGENT), "order": "asc"}),
        lambda _state: None,
    )
    assert status == 200
    (row,) = TypeAdapter(list[dict[str, JsonValue]]).validate_python(
        _OBJECT.validate_json(raw)["entries"]
    )
    assert row["status"] == "running" and row["reply"] is None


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
    pending = submit_chat(writes, "waiting input")
    for index in range(40):
        _record_turn(writes, f"autonomous {index}", None)
    reader = ProjectionReader(
        writes,
        evidence=lambda _agent, _: _ReplyEvidence(),
        running_inputs=lambda _agent: (pending,) if running else (),
        now=fixed_now,
    )
    request = await prepare_handoff(
        reader,
        AGENT,
        HarnessTransition(
            from_harness=Harness.CLAUDE_CODE,
            to_harness=Harness.CODEX,
            reason="fixture switch",
            decided_at=fixed_now(),
        ),
        None,
    )
    assert request.payload_json is not None
    assert f"Unprocessed inbox: {0 if running else 1}." in request.payload_json
    assert "Visible reply: Projected reply" in request.payload_json
    assert "waiting input" not in request.payload_json


async def test_timeline_route_requires_the_projection_reader(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    with pytest.raises(RuntimeError, match="Host projection reader"):
        _ = await _routes(writes, None).read_timeline(_OBJECT.dump_json({"agent": str(AGENT)}))
