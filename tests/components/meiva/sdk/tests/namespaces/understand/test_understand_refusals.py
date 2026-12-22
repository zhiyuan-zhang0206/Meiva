# meiva:note
# What the caller of `meiva.understand` is told when the model process refuses a request. The
# result crosses a process boundary, so the reason has to be in it and the keys must not be.
# meiva:link meiva/understand/README.md

from __future__ import annotations

from pathlib import Path

from base.api_contracts.harness.arp.jsonl import (
    SDKModelResult,
    UnderstandRequest,
    UnderstandTarget,
)
from base.clock import Clock, ClockConfig
from base.clock.tests.manual_timers import ManualTimers
from base.clock.tests.seeded_rng import seeded_rng
from base.host.env.tests.configuration import model_overrides
from meiva_harness.sdk.model import outgoing_answers, run_model
from meiva_harness.sdk.targets import TargetFailure

KEY = "sk-not-a-real-key"


def _run(home: Path, *targets: UnderstandTarget) -> SDKModelResult:
    timers = ManualTimers()
    return run_model(
        UnderstandRequest(
            version=3,
            type="understand",
            meiva_home=home,
            credentials={"DEEPSEEK_API_KEY": KEY},
            overrides=model_overrides(),
            timezone="UTC",
            effort=None,
            max_concurrent=1,
            workspace=home,
            output_directory=None,
            targets=targets,
        ),
        Clock(ClockConfig("UTC", "UTC"), timers=timers, now=timers.now),
        seeded_rng(),
    )


def test_a_missing_file_is_named_and_a_key_is_not(tmp_path: Path) -> None:
    result = _run(tmp_path, UnderstandTarget(prompt="x", text=None, paths=(f"missing-{KEY}.md",)))

    assert result.error is not None
    assert "'missing-[redacted].md' does not name an existing file" in result.error


def test_when_every_target_fails_the_reason_of_each_is_given(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        UnderstandTarget(prompt="x", text=None, paths=("first.md",)),
        UnderstandTarget(prompt="x", text=None, paths=(f"second-{KEY}.md",)),
    )

    assert result.answers == ()
    assert result.error is not None
    assert "targets[0]: path 'first.md'" in result.error
    assert "targets[1]: path 'second-[redacted].md'" in result.error


def test_a_failed_target_is_marked_in_its_place_without_the_key() -> None:
    answers = outgoing_answers(
        ["an answer", TargetFailure(f"key {KEY} was refused")], {"DEEPSEEK_API_KEY": KEY}
    )

    assert answers == ("an answer", "[failed] key [redacted] was refused")
