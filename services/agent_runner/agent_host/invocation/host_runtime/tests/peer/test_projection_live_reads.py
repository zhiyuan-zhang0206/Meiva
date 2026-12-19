from asyncio import Event, create_task
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.inbox.sqlite_store import read_inbound_fact
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.tests.ids import AGENT
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostScopeCheck,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_facts import read_timeline_rows
from services.agent_runner.agent_host.invocation.host_turn_store import has_turn_schema
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnNotSubmittedError,
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    result_turn_key,
)
from services.agent_runner.agent_host.invocation.settlement.cli_turns import record_cli_turn
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    attach_projected_reply_publication,
    ensure_projection_schema,
    has_projection_schema,
    read_projected_turn_for_inbox,
    write_projected_turn,
)

from ...capabilities.user.contracts import QuotaTransition
from ...interactions.runtime_overrides import prepare_handoff
from ...routes import LocalRoutes
from ..host_fixture import fixed_now, fixed_reply, fixture_host, submit_chat

_OBJECT = TypeAdapter(dict[str, JsonValue])
_ROWS = TypeAdapter(list[dict[str, JsonValue]])
_USER = OriginPrincipal("user:fixture")


def _meiva_result() -> HostTurnResult:
    return HostTurnResult(
        harness="meiva",
        session_id="meiva-session",
        provider_turn_id="meiva-turn",
        evidence_ref="meiva-evidence",
        reply_ref="meiva-reply",
    )


async def _live_meiva_reply(
    agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
) -> str | None:
    del agent, inbox_id, authorize
    return "Meiva harness reply"


async def _live_meiva_turn(
    writes: HostLocalWrites,
) -> tuple[HostTurnExecutor, int]:
    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        return _meiva_result()

    turns = HostTurnExecutor(writes, execute, fixed_now)
    inbox_id = submit_chat(writes, "hello")
    settled = await turns.run_next(AGENT)
    assert settled is not None and settled.status is HostTurnStatus.COMPLETED
    assert settled.publication_id is not None
    return turns, inbox_id


class _ReplyEvidence:
    def read_reply(self, query: object) -> str | None:
        del query
        return "Meiva harness reply"

    def read_work(self, query: object) -> None:
        del query

    def read_input_timestamp(self, query: object) -> str | None:
        del query
        return None


def _project_meiva_turn(writes: HostLocalWrites, inbox_id: int) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        fact = read_inbound_fact(conn, AGENT, inbox_id)
        assert fact is not None
        result = ProjectedTurnResult(
            harness="meiva",
            session_id="meiva-session",
            provider_turn_id="meiva-turn",
            checkpoint_id="meiva-evidence",
        )
        key = result_turn_key(result)
        _ = write_projected_turn(
            conn,
            ProjectedTurn(key, ProjectedTurnStatus.COMPLETED, result),
            inbox_ids=(inbox_id,),
        )
        _ = attach_projected_reply_publication(
            conn,
            key,
            inbox_operation_id=fact.receipt.inbox_operation_id,
            mode="naive",
            created_at=fixed_now(),
        )


class _LegacyDelivery:
    def __init__(self, turns: HostTurnExecutor) -> None:
        self.turns = turns

    def request_cancel(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> HostTurnRecord:
        return self.turns.request_cancel(agent, inbox_id, authorize=authorize)

    async def read_reply(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        return await _live_meiva_reply(agent, inbox_id, authorize=authorize)


async def _no_turn(_turn: HostTurnInput) -> HostTurnResult:
    raise AssertionError("fixture reader runs no turn")


async def test_meiva_live_turn_keeps_reply_in_timeline_read_turn_last_message_and_handoff(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    turns, inbox_id = await _live_meiva_turn(writes)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert read_projected_turn_for_inbox(conn, inbox_id) is None
        assert not has_projection_schema(conn)
    reader = ProjectionReader(
        writes,
        evidence=lambda _agent, _conn: _ReplyEvidence(),
        live_reply=_live_meiva_reply,
        now=fixed_now,
    )
    routes = LocalRoutes(
        writes,
        _LegacyDelivery(turns),
        {AGENT: Harness.MEIVA},
        _USER,
        projection=reader,
    )

    status, raw, _ = await routes.apply_user(
        "timeline",
        AGENT,
        _OBJECT.dump_json({"agent": str(AGENT), "order": "asc"}),
        lambda _state: None,
    )
    assert status == 200
    (entry,) = _ROWS.validate_python(_OBJECT.validate_json(raw)["entries"])
    assert entry["status"] == "completed"
    assert entry["reply"] == "Meiva harness reply"
    assert entry["publication_id"] == 1
    assert isinstance(entry.get("reply_created_at"), str)
    assert "reply_unavailable" not in entry

    status, raw, _ = await routes.read_turn(
        _OBJECT.dump_json({"agent": str(AGENT), "inbox_id": inbox_id})
    )
    assert status == 200
    turn = _OBJECT.validate_json(raw)
    assert turn["status"] == "completed" and turn["reply"] == "Meiva harness reply"

    assert await reader.read_latest_reply(AGENT, authorize=lambda _state: None) == (
        "Meiva harness reply"
    )


async def test_live_turn_reply_failure_marks_reply_unavailable(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    turns, inbox_id = await _live_meiva_turn(writes)

    async def broken(
        agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        del agent, inbox_id, authorize
        raise ValueError("record is unavailable")

    reader = ProjectionReader(writes, live_reply=broken, now=fixed_now)
    routes = LocalRoutes(
        writes,
        _LegacyDelivery(turns),
        {AGENT: Harness.MEIVA},
        _USER,
        projection=reader,
    )
    status, raw, _ = await routes.apply_user(
        "timeline",
        AGENT,
        _OBJECT.dump_json({"agent": str(AGENT), "order": "asc"}),
        lambda _state: None,
    )
    assert status == 200
    (entry,) = _ROWS.validate_python(_OBJECT.validate_json(raw)["entries"])
    assert entry["reply"] is None and entry["reply_unavailable"] is True

    status, raw, _ = await routes.read_turn(
        _OBJECT.dump_json({"agent": str(AGENT), "inbox_id": inbox_id})
    )
    assert status == 503
    turn = _OBJECT.validate_json(raw)
    assert turn["reply"] is None and turn["reply_unavailable"] is True


async def test_read_turn_reads_a_projected_meiva_reply_from_the_delivery_service(
    tmp_path: Path,
) -> None:
    import json

    from base.agents.inbox.host_write import InboxDelivery
    from services.agent_runner.agent_host.invocation.host_turn_types import (
        HostTurnRecord,
        TurnObservation,
    )
    from services.agent_runner.agent_host.invocation.settlement.delivery_projection import (
        RecordProfile,
        write_projection,
    )

    writes = fixture_host(tmp_path)
    receipt = writes.accept(
        InboundRequest(
            AGENT,
            _USER,
            OperationKey("projected-meiva"),
            "chat",
            "hello",
            delivery=InboxDelivery.STEER,
        )
    ).receipt
    identity = ProjectedTurnResult(
        harness="meiva",
        session_id="meiva-session",
        provider_turn_id="meiva-turn",
        checkpoint_id="checkpoint",
    )
    observation = TurnObservation(
        identity,
        ProjectedTurnStatus.COMPLETED,
        (receipt.inbox_operation_id,),
        "input",
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = write_projection(
            conn,
            observation,
            profile=RecordProfile("meiva"),
            now=fixed_now(),
            has_reply=True,
            reply_mode="naive",
        )
        projected = read_projected_turn_for_inbox(conn, receipt.inbox_id)
    assert projected is not None and projected.publication_id is not None

    class _Delivery:
        def request_cancel(
            self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
        ) -> HostTurnRecord:
            del agent, inbox_id, authorize
            raise AssertionError("read_turn must not cancel")

        async def read_reply(
            self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
        ) -> str | None:
            assert (agent, inbox_id, authorize) == (AGENT, receipt.inbox_id, None)
            return "delivery meiva reply"

    routes = LocalRoutes(
        writes,
        _Delivery(),
        {AGENT: Harness.MEIVA},
        _USER,
        projection=ProjectionReader(writes, now=fixed_now),
    )
    status, raw, _ = await routes.read_turn(
        json.dumps({"agent": str(AGENT), "inbox_id": receipt.inbox_id}).encode()
    )
    assert status == 200
    assert json.loads(raw)["reply"] == "delivery meiva reply"


async def test_running_turn_read_turn_returns_the_live_turn(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    started, release = Event(), Event()

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        started.set()
        _ = await release.wait()
        return fixed_reply("done")

    turns = HostTurnExecutor(writes, execute, fixed_now)
    inbox_id = submit_chat(writes, "running")
    running = create_task(turns.run_next(AGENT))
    _ = await started.wait()
    try:
        reader = ProjectionReader(
            writes,
            evidence=lambda _agent, _conn: _ReplyEvidence(),
            live_reply=_live_meiva_reply,
            now=fixed_now,
        )
        routes = LocalRoutes(
            writes,
            _LegacyDelivery(turns),
            {AGENT: Harness.CLAUDE_CODE},
            _USER,
            projection=reader,
        )
        status, raw, _ = await routes.read_turn(
            _OBJECT.dump_json({"agent": str(AGENT), "inbox_id": inbox_id})
        )
        assert status == 200
        payload = _OBJECT.validate_json(raw)
        assert payload["status"] == "running" and payload["reply"] is None
    finally:
        release.set()
        _ = await running


async def test_handoff_pending_count_excludes_settled_and_failed_live_turns(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    _, inbox_id = await _live_meiva_turn(writes)
    _project_meiva_turn(writes, inbox_id)

    async def not_submitted(_turn: HostTurnInput) -> HostTurnResult:
        raise HostTurnNotSubmittedError("provider is unavailable")

    failed_turns = HostTurnExecutor(writes, not_submitted, fixed_now)
    failed_id = submit_chat(writes, "failed input")
    failed = await failed_turns.run_next(AGENT)
    assert failed is not None and failed.failure_reason is not None
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = write_projected_turn(
            conn,
            ProjectedTurn(
                "claude_code:test-session:failed",
                ProjectedTurnStatus.FAILED,
                ProjectedTurnResult(
                    harness="claude_code",
                    session_id="test-session",
                    provider_turn_id="failed",
                ),
                failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
            ),
            inbox_ids=(failed_id,),
        )
    reader = ProjectionReader(
        writes,
        evidence=lambda _agent, _conn: _ReplyEvidence(),
        live_reply=_live_meiva_reply,
        now=fixed_now,
    )
    request = await prepare_handoff(
        reader,
        AGENT,
        QuotaTransition(
            from_harness=Harness.MEIVA,
            to_harness=Harness.CLAUDE_CODE,
            reason="fixture switch",
            decided_at=fixed_now(),
        ),
        None,
    )
    assert request.payload_json is not None
    assert "Unprocessed inbox: 0." in request.payload_json
    assert "Visible reply: Meiva harness reply" in request.payload_json


async def test_handoff_pending_count_excludes_the_running_delivery_input(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    _, inbox_id = await _live_meiva_turn(writes)
    _project_meiva_turn(writes, inbox_id)
    running_id = submit_chat(writes, "running input")
    reader = ProjectionReader(
        writes,
        evidence=lambda _agent, _conn: _ReplyEvidence(),
        live_reply=_live_meiva_reply,
        running_inboxes=lambda _agent: frozenset({running_id}),
        now=fixed_now,
    )
    request = await prepare_handoff(
        reader,
        AGENT,
        QuotaTransition(
            from_harness=Harness.MEIVA,
            to_harness=Harness.CLAUDE_CODE,
            reason="fixture switch",
            decided_at=fixed_now(),
        ),
        None,
    )
    assert request.payload_json is not None
    assert "Unprocessed inbox: 0." in request.payload_json


async def test_handoff_skips_pending_inputs_and_cli_turns_in_recent_exchanges(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    _, inbox_id = await _live_meiva_turn(writes)
    _project_meiva_turn(writes, inbox_id)
    _ = submit_chat(writes, "waiting input")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        for index in range(40):
            assert (
                record_cli_turn(
                    conn,
                    f"cli:{index}",
                    fixed_reply(f"cli {index}"),
                    now=fixed_now(),
                )
                is not None
            )
    reader = ProjectionReader(
        writes,
        evidence=lambda _agent, _conn: _ReplyEvidence(),
        live_reply=_live_meiva_reply,
        now=fixed_now,
    )
    request = await prepare_handoff(
        reader,
        AGENT,
        QuotaTransition(
            from_harness=Harness.MEIVA,
            to_harness=Harness.CLAUDE_CODE,
            reason="fixture switch",
            decided_at=fixed_now(),
        ),
        None,
    )
    assert request.payload_json is not None
    assert "Unprocessed inbox: 1." in request.payload_json
    assert "Visible reply: Meiva harness reply" in request.payload_json
    assert "waiting input" not in request.payload_json


@pytest.mark.parametrize("projected", [False, True])
async def test_timeline_fails_fast_when_live_turn_receipt_is_stale(
    tmp_path: Path, projected: bool
) -> None:
    writes = fixture_host(tmp_path)
    if projected:

        async def execute(_turn: HostTurnInput) -> HostTurnResult:
            return fixed_reply("done")

        turns = HostTurnExecutor(writes, execute, fixed_now)
        inbox_id = submit_chat(writes, "projected")
        settled = await turns.run_next(AGENT)
        assert settled is not None and settled.publication_id is not None
    else:
        turns, inbox_id = await _live_meiva_turn(writes)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(
            "UPDATE host_turns SET receipt_digest = ? WHERE inbox_id = ?",
            ("0" * 64, inbox_id),
        )
    reader = ProjectionReader(
        writes,
        evidence=lambda _agent, _conn: _ReplyEvidence(),
        live_reply=_live_meiva_reply,
        now=fixed_now,
    )
    with pytest.raises(ValueError, match="no longer matches its accepted inbox receipt"):
        _ = reader.read_candidates(
            AGENT,
            cursor=None,
            descending=False,
            limit=10,
            authorize=None,
            replay_work=False,
        )
    with pytest.raises(ValueError, match="no longer matches its accepted inbox receipt"):
        _ = reader.read_projected_entry(AGENT, inbox_id, authorize=None)


async def test_legacy_harness_rows_use_projected_facts_after_host_turns_removal(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    settled = writes.accept(
        InboundRequest(AGENT, _USER, OperationKey("legacy-settled"), "harness_turn", "settled")
    ).receipt.inbox_id
    hidden = writes.accept(
        InboundRequest(AGENT, _USER, OperationKey("legacy-hidden"), "harness_turn", "hidden")
    ).receipt.inbox_id
    result = ProjectedTurnResult(
        harness="claude_code", session_id="legacy-session", provider_turn_id="legacy-turn"
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        assert not has_turn_schema(conn)
        ensure_projection_schema(conn)
        _ = write_projected_turn(
            conn,
            ProjectedTurn(result_turn_key(result), ProjectedTurnStatus.COMPLETED, result),
            inbox_ids=(settled,),
        )
        rows = read_timeline_rows(conn, cursor=None, descending=False, limit=10)
    assert [row.inbox_id for row in rows] == [settled]
    assert hidden != settled


async def test_timeline_route_requires_the_projection_reader(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    turns = HostTurnExecutor(writes, _no_turn, fixed_now)
    routes = LocalRoutes(
        writes,
        _LegacyDelivery(turns),
        {AGENT: Harness.CLAUDE_CODE},
        _USER,
    )
    with pytest.raises(RuntimeError, match="Host projection reader"):
        _ = await routes.read_timeline(_OBJECT.dump_json({"agent": str(AGENT)}))
