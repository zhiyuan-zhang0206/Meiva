"""The SDK sampling policy is a launch-time value and never loads a file."""

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from base.clock.tests.seeded_rng import seeded_rng
from meiva.support.sdk import call_policy
from meiva.support.sdk.call_policy import SamplingPolicy, process_sampling_owner

_ENABLED_EVERY_3 = {"MEIVA_SDK_CALL_SAMPLING_ENABLED": "true", "MEIVA_SDK_CALL_SAMPLE_EVERY": "3"}


def test_the_launch_environment_supplies_the_policy() -> None:
    assert call_policy.policy_from_aliases({}) == SamplingPolicy()
    assert call_policy.policy_from_aliases(_ENABLED_EVERY_3) == SamplingPolicy(
        sampling_enabled=True, sample_every=3
    )
    owner = process_sampling_owner(seeded_rng(), environ=_ENABLED_EVERY_3)
    try:
        assert owner.read() == SamplingPolicy(sampling_enabled=True, sample_every=3)
    finally:
        owner.close()


def test_an_invalid_launch_policy_fails_at_construction() -> None:
    with pytest.raises(ValidationError):
        process_sampling_owner(seeded_rng(), environ={"MEIVA_SDK_CALL_SAMPLE_EVERY": "0"})


@pytest.mark.parametrize("value", [0, -1, 1.5])
def test_ratio_rejects_invalid_values(value: Any) -> None:
    with pytest.raises(ValidationError):
        SamplingPolicy(sample_every=value)


def test_stop_fences_reads_and_writes_nothing() -> None:
    owner = process_sampling_owner(seeded_rng(), environ={})
    assert owner.stop(0.02) is True
    assert owner.stopped is True
    with pytest.raises(RuntimeError, match="has stopped"):
        owner.read()


def test_a_negative_stop_timeout_is_refused() -> None:
    owner = process_sampling_owner(seeded_rng(), environ={})
    with pytest.raises(ValueError, match="nonnegative"):
        owner.stop(-1.0)
    owner.close()


def test_sdk_telemetry_cold_import_does_not_load_httpx(tmp_path: Path) -> None:
    result = subprocess.run(  # noqa: S603 — fixed argv, this interpreter runs the child script
        [
            sys.executable,
            "-I",
            str(Path(__file__).with_name("_sdk_cold_child.py")),
            "cold_import_loads_no_httpx",
        ],
        cwd=tmp_path,
        env={**os.environ, "MEIVA_HOME": str(tmp_path / "home")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
