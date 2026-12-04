# meiva:note
# POST /api/agents/{id}/reply-suggestion through the real gateway app.

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from uuid import uuid4

import psycopg
import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres import PostgresSaver

from base.agents.history.runtime_locators import anchor_digest, source_key
from base.agents.runtime_events.model import key_bytes
from base.agents.to_user.delivery.reference import record_reference
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db import Database
from base.host.env.tests.env_files import unit_env_path
from base.lm.catalog import ModelCatalog
from base.lm.catalog.provider_contract import BuildContext
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from base.packages.tests.model_catalog import inert_keys
from gateway.agents.reply_suggestion.tests.provider_wire import (
    DraftReply,
    GateReply,
    ProviderWire,
    as_object,
)
from gateway.agents.reply_suggestion.tests.support import Harness
from gateway.tests.auth.gateway_config import gateway_test_client

_KEYS = (
    "TYPESAFE_API_KEY=ts-test-key\n"
    "LIQUID_API_KEY=liquid-test-key\n"
    "GEMINI_API_KEY=gemini-test-key\n"
    "DEEPSEEK_API_KEY=sk-test-key\n"
)


@pytest.fixture
def make_harness(
    db_conn: psycopg.Connection,
    database: Database,
    model_catalog: ModelCatalog,
    unit_home: Path,
    tmp_path: Path,
) -> Iterator[Callable[[GateReply], Harness]]:
    unit_env_path().write_text(_KEYS)
    with ExitStack() as resources:

        def make(gate: GateReply) -> Harness:
            wire = resources.enter_context(
                ProviderWire(tmp_path / "provider", (gate,), DraftReply())
            )
            return Harness(
                db_conn, database, model_catalog, wire=wire, keys=inert_keys(model_catalog)
            )

        yield make


@pytest.fixture
def harness(make_harness: Callable[[GateReply], Harness]) -> Harness:
    return make_harness(GateReply())


# meiva:note
# Ask the gateway for a suggestion; its service answers through the harness's gate wire and draft chat.
def post(harness: Harness, agent_id: int | str | None = None, **fields: object):
    with gateway_test_client(fields=fields, catalog=harness.catalog) as client:  # pyright: ignore[reportArgumentType]
        target = harness.agent_id if agent_id is None else agent_id
        return client.post(f"/api/agents/{target}/reply-suggestion")


def test_the_route_returns_the_services_suggestion(harness: Harness) -> None:
    response = post(harness)

    assert response.status_code == 200
    body = response.json()
    assert isinstance(body["offer_id"], int) and body["offer_id"] > 0
    assert body == {
        "suggestions": ["Yes, go ahead.", "Wait, explain the plan first."],
        "reason": None,
        "offer_id": body["offer_id"],
    }
    assert len(harness.wire.gate_receipts()) == 1


def test_the_route_reports_why_there_is_no_suggestion_as_a_200(
    make_harness: Callable[[GateReply], Harness],
) -> None:
    harness = make_harness(GateReply(0.1))

    response = post(harness)

    assert response.status_code == 200
    assert response.json() == {"suggestions": [], "reason": "not_useful", "offer_id": None}


def test_the_switch_in_the_gateways_own_config_turns_the_route_off(harness: Harness) -> None:
    response = post(harness, reply_suggestion_enabled=False)

    assert response.status_code == 200
    assert response.json() == {"suggestions": [], "reason": "disabled", "offer_id": None}
    assert harness.wire.gate_receipts() == []


def test_bad_model_configuration_is_an_explicit_capability_failure(harness: Harness) -> None:
    response = post(harness, reply_suggestion_gate_model="deepseek-flash")

    assert response.status_code == 503
    assert response.json()["code"] == "reply_suggestion_unavailable"
    assert response.json()["retryable"] is False
    assert "deepseek-flash" not in response.text
    assert harness.wire.gate_receipts() == []


def test_a_non_integer_agent_id_is_rejected(harness: Harness) -> None:
    assert post(harness, "abc").status_code == 422


def test_the_route_does_not_swallow_an_unknown_agent(harness: Harness) -> None:
    response = post(harness, 404404)

    assert response.status_code == 404
    assert response.json()["reason"] == "agent_not_found"


def test_a_missing_draft_key_is_no_suggestion_not_a_server_error(
    harness: Harness, loguru_records: LogRecords
) -> None:
    assert isinstance(harness.catalog, ModelCatalog)
    drafting = harness.catalog.bindings["deepseek-"]

    def build_without_key(context: BuildContext) -> object:
        return context.keys.require("REPLY_SUGGESTION_TEST_UNSET_KEY")

    unkeyed = replace(
        harness.catalog,
        bindings=MappingProxyType(
            {**harness.catalog.bindings, "deepseek-": replace(drafting, build=build_without_key)}
        ),
    )

    path = f"/api/agents/{harness.agent_id}/reply-suggestion"
    with gateway_test_client(catalog=unkeyed) as client:
        responses = [client.post(path), client.post(path)]

    for response in responses:
        assert response.status_code == 200
        assert response.json() == {
            "suggestions": [],
            "reason": "generation_failed",
            "offer_id": None,
        }
    warnings = loguru_records.extras(event="reply_suggestion_model_key_missing")
    assert [extra["stage"] for extra in warnings] == ["draft"]


def test_an_unavailable_memory_indexer_degrades_the_recall_not_the_request(
    harness: Harness, loguru_records: LogRecords
) -> None:
    response = post(harness)

    assert response.status_code == 200
    assert response.json()["suggestions"]
    assert "Reply suggestion memory recall unavailable" in loguru_records.messages("WARNING")


@pytest.mark.parametrize("model", ["liquid-d1.2-ultra", "gemini-decision-1", "jev-1.13.0"])
def test_explicit_decision_model_overrides_reach_the_native_adapter(
    harness: Harness, model: str
) -> None:
    response = post(harness, reply_suggestion_gate_model=model)
    assert response.status_code == 200
    assert response.json()["suggestions"]
    receipt = harness.wire.gate_receipts()
    assert len(receipt) == 1
    expected_wire_model = "d1.2-ultra" if model == "liquid-d1.2-ultra" else model
    assert receipt[0]["model"] == expected_wire_model
    expected_keys = ["q0"] if model == "gemini-decision-1" else ["useful_reply"]
    assert list(as_object(receipt[0]["questions"])) == expected_keys


def _publish_checkpoint_reference(
    db_conn: psycopg.Connection, db_url: str, aid: int, *, message_id: str, body: str
) -> int:
    message = AIMessage(id=message_id, content=body)
    context = uuid4()
    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = {"messages": [message]}
    checkpoint["channel_versions"] = {"messages": "review-source"}
    with PostgresSaver.from_conn_string(db_url) as saver:
        saver.put(
            {"configurable": {"thread_id": str(aid), "checkpoint_ns": ""}},
            checkpoint,
            {"source": "input", "step": 2, "parents": {}},
            {"messages": "review-source"},
        )
    key = key_bytes(source_key(aid, checkpoint["id"], message_id, "body"))
    with db_conn.transaction():
        db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
            "VALUES (%s,0,'meiva','birth') ON CONFLICT DO NOTHING",
            (aid,),
        )
        db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active,last_seq) "
            "VALUES (%s,0,%s,true,1)",
            (aid, context),
        )
        db_conn.execute(
            "INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,"
            "semantic_digest,provenance,visible,quote_eligible,started_at,ended_at,checkpoint_id,"
            "start_pos,end_pos,block_pos,anchor_digest) "
            "VALUES (%s,1,0,%s,'reply',%s,%s,'native',true,true,"
            "'2026-12-04T05:00:00.000Z','2026-12-04T05:00:00.000Z',%s,0,1,0,%s)",
            (
                aid,
                context,
                key,
                bytes(32),
                checkpoint["id"],
                bytes.fromhex(anchor_digest(message.model_dump(mode="json"))),
            ),
        )
        publication = record_reference(
            db_conn,
            aid,
            message_id,
            key,
            mode=UserDeliveryMode.NAIVE,
            created_at=datetime.now(UTC),
        )
        assert db_conn.execute(
            "SELECT content FROM agent_publications WHERE id=%s", (publication.id,)
        ).fetchone() == (None,)
    return publication.id


def _assert_publication_feed(
    harness: Harness, expected: list[tuple[int, str]], *, in_current_timeline: bool
) -> None:
    aid = harness.agent_id
    body = expected[0][1]
    with gateway_test_client(catalog=harness.catalog) as client:
        timeline = client.get(f"/api/agents/{aid}/timeline")
        assert timeline.status_code == 200, timeline.text
        assert (body in timeline.text) == in_current_timeline
        feed = client.get(f"/api/agents/{aid}/user-messages")
        assert feed.status_code == 200, feed.text
        assert [(row["id"], row["content"]) for row in feed.json()["items"]] == expected


@pytest.mark.parametrize("in_current_timeline", [False, True])
def test_reference_body_does_not_enter_suggestion_offer(
    harness: Harness, db_conn: psycopg.Connection, db_url: str, in_current_timeline: bool
) -> None:
    aid = harness.agent_id
    body = "isolated-publication-body-canary-9387-9209"
    message_id = "review-reply"
    publication_id = _publish_checkpoint_reference(
        db_conn, db_url, aid, message_id=message_id, body=body
    )
    current = (
        AIMessage(id=message_id, content=body)
        if in_current_timeline
        else AIMessage(id="current-reply", content="Should I continue with the plan?")
    )
    harness.store([current])
    sdk_body = "Explicit SDK publication snapshot"
    sdk = db_conn.execute(
        "INSERT INTO agent_publications (agent_id,source_key,mode,content,suggestions) "
        "VALUES (%s,'sdk:update','sdk',%s,'[]') RETURNING id",
        (aid, sdk_body),
    ).fetchone()
    assert sdk is not None
    db_conn.commit()
    _assert_publication_feed(
        harness,
        [(publication_id, body), (sdk[0], sdk_body)],
        in_current_timeline=in_current_timeline,
    )
    response = post(harness, reply_suggestion_gate_model="liquid-d1.2-ultra")
    assert response.status_code == 200, response.text
    offer_id = response.json()["offer_id"]
    assert offer_id is not None, response.text
    stored = db_conn.execute(
        "SELECT context FROM reply_suggestion_offers WHERE id=%s", (offer_id,)
    ).fetchone()
    assert stored is not None
    saved = stored[0]
    assert body in json.dumps(harness.wire.gate_receipts())
    assert body in json.dumps(harness.wire.draft_receipts())
    assert body not in saved, "Reference-backed reply was copied into saved suggestion context"
    label, formal = saved.split("\n", 1)
    assert label == "[Formal messages]"
    assert json.loads(formal) == [
        {"id": publication_id, "reference": True},
        {"id": sdk[0], "content": sdk_body, "suggestions": []},
    ]
