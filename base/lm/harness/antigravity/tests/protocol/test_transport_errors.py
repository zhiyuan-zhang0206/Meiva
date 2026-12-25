from __future__ import annotations

from pathlib import Path

import pytest

from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import (
    AssistantText,
    InputInContext,
    InputLost,
    TurnCompleted,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
    UnsolicitedOutput,
)
from base.lm.harness.antigravity.tests.support import seed_replay_history, start
from base.lm.harness.delivery import HarnessInput


async def test_provider_transcript_error_is_reported_as_a_turn_fault(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.deliver([HarnessInput.of("first", "transcript-error")])
        fault = await harness.wait_for_type(TurnFaulted)
        assert fault.error == "turn failed: Individual quota reached."
    finally:
        await harness.stop()


@pytest.mark.parametrize("attributed", [False, True])
@pytest.mark.parametrize(
    "command",
    [
        "provider-error",
        "provider-error-after-tool",
        "provider-error-after-background-reply",
        "provider-error-true-index",
    ],
)
async def test_an_error_kept_out_of_the_transcript_fails_the_turn(
    tmp_path: Path, command: str, attributed: bool
) -> None:
    if attributed:
        seed_replay_history(tmp_path)
    harness = await start(tmp_path, resume="conv-acp" if attributed else None)
    try:
        await harness.session.deliver([HarnessInput.of("first", command)])
        fault = await harness.wait_for_type(TurnFaulted)
        assert fault.error == "turn failed: EXHAUSTED (code 429): Quota reached."
        await harness.session.deliver([HarnessInput.of("second", "next")])
        assert (await harness.wait_for_type(TurnCompleted)).text == "OK"
    finally:
        await harness.stop()


@pytest.mark.parametrize(
    "command", ["background-error", "background-error-late-reply", "background-error-notice-first"]
)
async def test_a_background_error_does_not_fail_an_answered_turn(
    tmp_path: Path, command: str
) -> None:
    seed_replay_history(tmp_path)
    harness = await start(tmp_path, resume="conv-acp")
    try:
        await harness.session.deliver([HarnessInput.of("first", command)])
        ended = await harness.wait_for(lambda e: isinstance(e, TurnCompleted | TurnFaulted))
        assert isinstance(ended, TurnCompleted)
    finally:
        await harness.stop()


@pytest.mark.parametrize("extra_args", [(), ("--test-terminal-before-steer",)])
async def test_an_error_releases_a_steer_that_the_transcript_does_not_hold(
    tmp_path: Path, extra_args: tuple[str, ...]
) -> None:
    harness = await start(tmp_path, extra_args=extra_args)
    try:
        await harness.session.deliver([HarnessInput.of("first", "hold")])
        started = await harness.wait_for_type(TurnStarted)
        _ = await harness.wait_for(lambda e: isinstance(e, InputInContext) and e.key == "first")
        assert await harness.session.steer(
            SteerCommand(
                HarnessInput.of("steer", "provider-error-unrecorded"),
                started.turn_id,
                harness.session.generation,
            )
        )
        lost = await harness.wait_for_type(InputLost)
        fault = await harness.wait_for_type(TurnFaulted)
        assert lost.key == "steer" and "Quota reached." in fault.error
        assert harness.events.index(fault) < harness.events.index(lost)
    finally:
        await harness.stop()


@pytest.mark.parametrize("command", ["provider-error-retried", "provider-error-truncated"])
async def test_a_stop_without_a_known_error_does_not_fail_the_turn(
    tmp_path: Path, command: str
) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.deliver([HarnessInput.of("first", command)])
        assert not (await harness.wait_for_type(TurnCompleted)).is_error
    finally:
        await harness.stop()


@pytest.mark.parametrize("order", ["native-first", "foreground-first"])
async def test_equal_usage_leaves_both_replies_unassigned(tmp_path: Path, order: str) -> None:
    seed_replay_history(tmp_path)
    sink: list[UnsolicitedOutput] = []
    harness = await start(tmp_path, resume="conv-acp", unsolicited=sink.append, reply_seconds=0.2)
    try:
        await harness.session.deliver([HarnessInput.of("first", "unresolved-attribution")])
        first = await harness.wait_for_type(TurnCompleted)
        assert first.text == "" and first.usage_uncertain
        pid = harness.session.cli_pid
        await harness.session.deliver([HarnessInput.of("second", f"usage-tie-{order}")])
        second = await harness.wait_for_type(
            TurnCompleted, lambda event: event.turn_id != first.turn_id
        )
        assert second.text == "" and second.usage_uncertain
        assert second.stop_reason == "end_turn" and not second.is_error
        assert [e.origin for e in harness.events if isinstance(e, TurnStarted)] == [
            TurnOrigin.INPUT,
            TurnOrigin.INPUT,
        ]
        assert not any(isinstance(e, AssistantText) for e in harness.events)
        assert sink == [] and harness.session.cli_pid == pid
    finally:
        await harness.stop()
