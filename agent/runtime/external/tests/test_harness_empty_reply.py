from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

import psycopg
import pytest

from agent.llm.errors import FatalLLMStreamError
from agent.ownership.tests.ownership_support import agent_row
from agent.runtime.external.tests.harness_support import (
    FakeEngine,
    RuntimeFixture,
    in_a_turn,
    input_key,
    insert_row,
    row_status,
    run_turn,
)
from agent.runtime.external.tests.harness_support import harness_runtime as harness_runtime
from base.config.tests.configuration import defaults
from base.host.env.agent_slices import AgentSlices
from base.lm.harness import AssistantText, BridgeEvent, HarnessInput, ReasoningText
from meiva.tests.fixtures.pin_agent import hosted_resources as hosted_resources


async def test_human_wake_whitespace_only_reply_triggers_one_shot_correction_and_delivers(
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = agent_row(db_conn)
    row = insert_row(db_conn, agent_id, "chat", "user", "2")
    attempt = 0

    def script(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
        nonlocal attempt
        attempt += 1
        keys = [item.key for item in inputs]
        if attempt == 1:
            return in_a_turn(
                keys,
                "\n",
                turn_id="t1",
                activity=[
                    ReasoningText(turn_id="t1", text="long thinking only"),
                    AssistantText(turn_id="t1", text="\n"),
                ],
            )
        reply = "MEIVA_DISPLAY_TO_USER\nHere is the actual reply."
        return in_a_turn(
            keys,
            reply,
            turn_id="t2",
            activity=[AssistantText(turn_id="t2", text=reply)],
        )

    engine = FakeEngine(script=script)
    result = await run_turn(harness_runtime(engine, agent_id=agent_id), agent_id)
    assert result.pending_inputs == []
    assert row_status(db_conn, row) == "done"
    [(original, original_key), (correction, correction_key)] = engine.submitted
    assert original_key == input_key(row)
    assert "2" in original
    assert correction_key == f"{original_key}:empty-reply-correction"
    assert "no text body" in correction
    assert "MEIVA_DISPLAY_TO_USER" in correction


@pytest.mark.parametrize("delivery_mode", ["prefix", "naive"])
async def test_human_wake_repeated_empty_reply_fails_loudly_instead_of_silent_idle(
    delivery_mode: str,
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = agent_row(db_conn)
    row = insert_row(db_conn, agent_id, "chat", "user", "2")
    turn_seq = 0

    def script(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
        nonlocal turn_seq
        turn_seq += 1
        keys = [item.key for item in inputs]
        tid = f"t{turn_seq}"
        return in_a_turn(
            keys,
            "\n",
            turn_id=tid,
            activity=[
                ReasoningText(turn_id=tid, text="thinking"),
                AssistantText(turn_id=tid, text="\n"),
            ],
        )

    engine = FakeEngine(script=script)
    base = harness_runtime(engine, agent_id=agent_id)
    ctx = replace(
        base,
        agent=AgentSlices.resolve({"user_delivery_mode": delivery_mode}, default_reader=defaults()),
    )
    with pytest.raises(FatalLLMStreamError, match="Empty assistant reply"):
        _ = await run_turn(ctx, agent_id)
    assert len(engine.submitted) == 2
    assert engine.submitted[1][1] == f"{input_key(row)}:empty-reply-correction"
    assert ("MEIVA_DISPLAY_TO_USER" in engine.submitted[1][0]) == (delivery_mode == "prefix")


async def test_non_human_wake_and_explicit_hide_do_not_trigger_empty_reply_correction(
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = agent_row(db_conn)
    peer_engine = FakeEngine(reply="\n")
    _ = await run_turn(
        harness_runtime(peer_engine, agent_id=agent_id),
        agent_id,
        harness_inputs=({"key": "peer-1", "prompt": "background status"},),
        non_human_wake=True,
    )
    assert len(peer_engine.submitted) == 1

    for hidden_reply in ("MEIVA_HIDE_FROM_USER", "MEIVA_HIDE_FROM_USER\nNo user action needed."):
        hide_engine = FakeEngine(reply=hidden_reply)
        _ = await run_turn(
            harness_runtime(hide_engine, agent_id=agent_id),
            agent_id,
            harness_inputs=({"key": "human-1", "prompt": "ping"},),
            non_human_wake=False,
        )
        assert len(hide_engine.submitted) == 1
