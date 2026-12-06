from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import psycopg
import pytest

from base.agents.history.runtime_locators import source_key
from base.agents.messages.inbound import EXTERNAL_TIMELINE_PICKUP
from base.agents.runtime_events.boundaries import turn_event
from base.agents.runtime_events.model import key_bytes
from gateway.tests.auth.gateway_config import gateway_test_client
from gateway.tests.events.test_questions_endpoint import seed_agent

pytestmark = pytest.mark.usefixtures("gateway_data_plane")

_START = datetime(2026, 12, 5, tzinfo=UTC)


def _instant(seconds: int) -> datetime:
    return _START + timedelta(seconds=seconds)


def _seed_stream(
    conn: psycopg.Connection, agent: int, context: UUID, *, head: int, floor: int
) -> None:
    _ = conn.execute(
        "UPDATE agents_meta SET status='idling' WHERE id=%s",
        (agent,),
    )
    _ = conn.execute(
        "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by,started_at,ended_at) "
        "VALUES (%s,0,'codex','birth',%s,%s), (%s,1,'claude_code','backfill',%s,NULL) "
        "ON CONFLICT (agent_id,seq) DO UPDATE SET ended_at=EXCLUDED.ended_at",
        (agent, _START, _instant(1), agent, _instant(1)),
    )
    _ = conn.execute(
        "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active,last_seq,retention_floor) "
        "VALUES (%s,1,%s,true,%s,%s)",
        (agent, context, head, floor),
    )


def _opening(
    conn: psycopg.Connection,
    agent: int,
    context: UUID,
    turn: UUID,
    *,
    seq: int,
    epoch: int,
    started: datetime | None,
    visible: bool,
) -> None:
    event = turn_event(agent, epoch, context, turn, boundary="opened", at=started or _START)
    _ = conn.execute(
        "INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,"
        "semantic_digest,provenance,visible,quote_eligible,turn_id,started_at,ended_at) "
        "VALUES(%s,%s,%s,%s,'turn_opened',%s,%s,'host',%s,false,%s,%s,%s)",
        (
            agent,
            seq,
            epoch,
            context,
            key_bytes(event.source_key),
            bytes.fromhex(event.semantic_digest),
            visible,
            turn,
            started,
            started,
        ),
    )


def _pickup(
    conn: psycopg.Connection,
    agent: int,
    context: UUID,
    *,
    source: str,
    at: datetime | None,
    seq: int = 3,
) -> None:
    inbound = conn.execute(
        "INSERT INTO inbound_messages(agent_id,kind,source,content,status,payload) "
        "VALUES(%s,'chat',%s,'steer','done',jsonb_build_object(%s::text, true)) RETURNING id",
        (agent, source, EXTERNAL_TIMELINE_PICKUP),
    ).fetchone()
    assert inbound is not None
    _ = conn.execute(
        "INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,"
        "semantic_digest,provenance,visible,quote_eligible,block_id,fact_ref,started_at,ended_at) "
        "VALUES(%s,%s,1,%s,'input_ack',%s,%s,'inbound',true,false,%s,%s,%s,%s)",
        (
            agent,
            seq,
            context,
            key_bytes(source_key(agent, "pickup", str(seq), "input_ack")),
            bytes(32),
            uuid4(),
            inbound[0],
            at,
            at,
        ),
    )


def _activity(
    conn: psycopg.Connection, agent: int, context: UUID, turn: UUID, *, seq: int, kind: str
) -> None:
    at = _instant(25 if kind == "reasoning" else 40)
    _ = conn.execute(
        "INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,"
        "semantic_digest,provenance,visible,quote_eligible,turn_id,started_at,ended_at) "
        "VALUES(%s,%s,1,%s,%s,%s,%s,'host',true,false,%s,%s,%s)",
        (
            agent,
            seq,
            context,
            kind,
            key_bytes(source_key(agent, "activity", str(turn), kind)),
            bytes(32),
            turn,
            at,
            at,
        ),
    )


def _seed_case(
    db_conn: psycopg.Connection,
    agent: int,
    context: UUID,
    turn: UUID,
    case: str,
    *,
    head: int,
) -> None:
    later = case == "later"
    with db_conn.transaction():
        _seed_stream(db_conn, agent, context, head=head, floor=int(case == "expired"))
        if case != "missing-opening":
            _opening(
                db_conn,
                agent,
                uuid4() if case == "other-context" else context,
                turn,
                seq=4 if later else 1,
                epoch=0 if case == "other-epoch" else 1,
                started=None if case == "missing-clock" else _instant(23 if later else 10),
                visible=case != "hidden",
            )
        _pickup(
            db_conn,
            agent,
            context,
            source="agent:1" if case == "ordinary" else "user",
            at=None if case == "untimed" else _instant(20),
        )
        _activity(db_conn, agent, context, turn, seq=head - 1, kind="reasoning")
        _activity(db_conn, agent, context, turn, seq=head, kind="turn_ended")


@pytest.mark.parametrize(
    "case",
    [
        "earlier",
        "later",
        "ordinary",
        "untimed",
        "expired",
        "hidden",
        "other-context",
        "other-epoch",
        "missing-clock",
        "missing-opening",
    ],
)
def test_timeline_tail_carries_only_retained_provider_turn_opening_evidence(
    db_conn: psycopg.Connection, case: str
) -> None:
    agent = seed_agent(db_conn)
    context, turn = uuid4(), uuid4()
    later = case == "later"
    head = 6 if later else 5
    _seed_case(db_conn, agent, context, turn, case, head=head)
    path = f"/api/agents/{agent}/timeline/v2?limit={head - 2}"
    with gateway_test_client() as client:
        response = client.get(path)
        assert response.status_code == 200
        body = response.json()
        assert body["active_turn_id"] is None
        assert [item["seq"] for item in body["items"]] == [str(seq) for seq in range(3, head + 1)]
        assert body.get("turn_openings", []) == (
            [
                {
                    "epoch": 1,
                    "context_id": str(context),
                    "turn_id": str(turn),
                    "seq": "1",
                    "started_at": "2026-12-05T00:00:10.000Z",
                }
            ]
            if case == "earlier"
            else []
        )
        if later:
            assert body["items"][1]["started_at"] == "2026-12-05T00:00:23.000Z"
        if case == "earlier":
            for selector in ("", "&after_seq=3", "&before_seq=6", "&around_seq=5"):
                edge = client.get(f"/api/agents/{agent}/timeline/v2?limit=2{selector}").json()
                assert [item["seq"] for item in edge["items"]] == ["4", "5"]
                assert edge["turn_openings"] == body["turn_openings"]


def _tested_predecessor(
    db_conn: psycopg.Connection, agent: int, context: UUID, turn: UUID, case: str
) -> int:
    head = 135 if case == "outside-lookback" else 7
    _seed_case(db_conn, agent, context, turn, "earlier", head=5)
    prompt = case == "another-context-prompt"
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_runtime_events SET seq=seq+%s WHERE agent_id=%s AND seq>=4",
            (head - 5, agent),
        )
        _ = db_conn.execute(
            "UPDATE agent_runtime_streams SET last_seq=%s, retention_floor=%s WHERE agent_id=%s",
            (head, 3 if case == "expired" else 0, agent),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,"
            "semantic_digest,provenance,visible,quote_eligible,turn_id,started_at,ended_at) "
            "VALUES(%s,%s,1,%s,%s,%s,%s,'provider',%s,false,%s,%s,%s)",
            (
                agent,
                head - 2,
                uuid4() if prompt else context,
                "prompt" if prompt else "input",
                key_bytes(source_key(agent, "test-raw-edge", str(turn), "input")),
                bytes(32),
                prompt or case == "visible-intervening",
                turn,
                _instant(24),
                _instant(24),
            ),
        )
    return head


@pytest.mark.parametrize(
    "case",
    [
        "hidden-timing",
        "another-context-prompt",
        "visible-intervening",
        "expired",
        "outside-lookback",
    ],
)
def test_page_boundary_uses_the_nearest_visible_predecessor_within_retention(
    db_conn: psycopg.Connection, case: str
) -> None:
    agent = seed_agent(db_conn)
    context, turn = uuid4(), uuid4()
    head = _tested_predecessor(db_conn, agent, context, turn, case)
    expects_seed = case in {"hidden-timing", "another-context-prompt"}
    with gateway_test_client() as client:
        for selector in (
            "",
            f"&after_seq={head - 2}",
            f"&before_seq={head + 1}",
            f"&around_seq={head}",
        ):
            response = client.get(f"/api/agents/{agent}/timeline/v2?limit=2{selector}")
            assert response.status_code == 200
            body = response.json()
            assert [item["seq"] for item in body["items"]] == [str(head - 1), str(head)]
            assert body["scanned_through"] == str(head)
            assert body["older_before_seq"] == str(head - 1)
            assert [
                (entry["turn_id"], entry["started_at"]) for entry in body.get("turn_openings", [])
            ] == ([(str(turn), "2026-12-05T00:00:10.000Z")] if expects_seed else [])


@pytest.mark.parametrize("intervening", ["nonhuman-pickup", "other-turn-opening"])
def test_split_page_preserves_opening_across_nonhuman_pickup_only(
    db_conn: psycopg.Connection, intervening: str
) -> None:
    agent = seed_agent(db_conn)
    context, turn = uuid4(), uuid4()
    _seed_case(db_conn, agent, context, turn, "earlier", head=6)
    with db_conn.transaction():
        if intervening == "nonhuman-pickup":
            _pickup(db_conn, agent, context, source="agent:1", at=_instant(24), seq=4)
        else:
            _opening(
                db_conn, agent, context, uuid4(), seq=4, epoch=1, started=_instant(24), visible=True
            )
    path = f"/api/agents/{agent}/timeline/v2"
    with gateway_test_client() as client:
        whole = client.get(f"{path}?limit=4").json()
        newer = client.get(f"{path}?limit=2").json()
        older = client.get(f"{path}?limit=2&before_seq=5").json()
        assert [row["seq"] for row in whole["items"]] == ["3", "4", "5", "6"]
        assert older["items"] + newer["items"] == whole["items"]
        assert len(whole["turn_openings"]) == 1
        assert whole["turn_openings"][0]["started_at"] == "2026-12-05T00:00:10.000Z"
        assert newer.get("turn_openings", []) == (
            whole["turn_openings"] if intervening == "nonhuman-pickup" else []
        )
