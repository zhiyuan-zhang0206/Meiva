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
from base.api_contracts.harness.model.reasoning_effort import ReasoningEffort
from base.clock import Clock, ClockConfig
from base.clock.tests.manual_timers import ManualTimers
from base.clock.tests.seeded_rng import seeded_rng
from base.host.env.tests.configuration import model_overrides
from meiva_harness.sdk.model import run_model

KEY = "sk-not-a-real-key"


def _refused(home: Path, target: UnderstandTarget, effort: ReasoningEffort) -> SDKModelResult:
    timers = ManualTimers()
    return run_model(
        UnderstandRequest(
            version=2,
            type="understand",
            meiva_home=home,
            credentials={"DEEPSEEK_API_KEY": KEY},
            overrides=model_overrides(),
            timezone="UTC",
            effort=effort,
            max_concurrent=1,
            workspace=home,
            output_directory=None,
            targets=(target,),
        ),
        Clock(ClockConfig("UTC", "UTC"), timers=timers, now=timers.now),
        seeded_rng(),
    )


def test_an_effort_the_model_does_not_have_is_named(tmp_path: Path) -> None:
    result = _refused(
        tmp_path, UnderstandTarget(prompt="x", text="y", paths=None), ReasoningEffort.LOW
    )

    assert result.error is not None
    assert "unsupported reasoning effort" in result.error


def test_a_missing_file_is_named_and_a_key_is_not(tmp_path: Path) -> None:
    result = _refused(
        tmp_path,
        UnderstandTarget(prompt="x", text=None, paths=(f"missing-{KEY}.md",)),
        ReasoningEffort.MAX,
    )

    assert result.error is not None
    assert "'missing-[redacted].md' does not name an existing file" in result.error
