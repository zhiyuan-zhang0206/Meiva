"""Live sampling uses validated snapshots and never blocks SDK calls on a refresh."""

import os
import subprocess
import sys
import threading
import traceback
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from base.agents.sdk import call_policy
from base.agents.sdk.call_policy import SamplingPolicy, SamplingSource
from base.agents.sdk.tests.sampling_owners import (
    gated_sampling_owner,
    sampling_owner_failing_to_read,
    sampling_owner_serving,
)

_ENABLED_EVERY_3 = {"MEIVA_SDK_CALL_SAMPLING_ENABLED": "true", "MEIVA_SDK_CALL_SAMPLE_EVERY": "3"}


def _write_fifo(path: Path, content: bytes) -> threading.Thread:
    def write() -> None:
        with path.open("wb") as fifo:
            fifo.write(content)

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    return writer


def test_policy_reads_the_live_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    source = SamplingSource(env_path=env_file)

    env_file.write_text("MEIVA_SDK_CALL_SAMPLING_ENABLED=true\nMEIVA_SDK_CALL_SAMPLE_EVERY=4\n")
    assert call_policy.read_policy(source) == SamplingPolicy(sampling_enabled=True, sample_every=4)
    env_file.write_text("MEIVA_SDK_CALL_SAMPLING_ENABLED=false\nMEIVA_SDK_CALL_SAMPLE_EVERY=7\n")
    assert call_policy.read_policy(source) == SamplingPolicy(sampling_enabled=False, sample_every=7)
    env_file.write_text("")
    assert call_policy.read_policy(source) == SamplingPolicy()


def test_the_launch_environment_alone_gives_the_first_snapshot() -> None:
    assert call_policy.policy_from_aliases({}) == SamplingPolicy()
    assert call_policy.policy_from_aliases(_ENABLED_EVERY_3) == SamplingPolicy(
        sampling_enabled=True, sample_every=3
    )


def test_a_negative_refresh_wait_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="nonnegative"):
        SamplingSource(env_path=tmp_path / ".env", refresh_seconds=-1.0)


def test_policy_refreshes_without_blocking_the_reader(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    cache = gated_sampling_owner(env_path)
    assert cache.read() == SamplingPolicy()
    worker = cache.worker
    assert worker is not None
    assert cache.read() == SamplingPolicy()
    writer = _write_fifo(
        env_path, b"MEIVA_SDK_CALL_SAMPLING_ENABLED=true\nMEIVA_SDK_CALL_SAMPLE_EVERY=3\n"
    )
    assert worker.completed.wait(5)
    writer.join(5)
    assert cache.read() == SamplingPolicy(sampling_enabled=True, sample_every=3)


def test_the_first_refresh_is_due_one_wait_after_the_owner_is_built(tmp_path: Path) -> None:
    owner = sampling_owner_serving(SamplingPolicy(), tmp_path / ".env", refresh_seconds=3600.0)
    for _ in range(3):
        assert owner.read() == SamplingPolicy()
    assert owner.worker is None


@pytest.mark.parametrize("value", [0, -1, 1.5])
def test_ratio_rejects_invalid_values(value: Any) -> None:
    with pytest.raises(ValidationError):
        SamplingPolicy(sample_every=value)


def test_a_refresh_error_persists_until_a_valid_snapshot(tmp_path: Path) -> None:
    cache = sampling_owner_failing_to_read(tmp_path / ".env", refresh_seconds=3600.0)
    cache.refresh()
    assert cache.error is not None
    original = cache.error[0]
    depths: list[int] = []
    for _ in range(2):
        with pytest.raises(type(original)) as caught:
            cache.read()
        assert caught.value is original
        depths.append(sum(1 for _ in traceback.walk_tb(caught.value.__traceback__)))
    assert depths[0] == depths[1]  # Repeated callers do not accumulate each other's stacks.
    assert cache.worker is None


def test_a_valid_snapshot_clears_an_invalid_configuration(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    cache = sampling_owner_failing_to_read(env_path, refresh_seconds=3600.0)
    cache.refresh()
    with pytest.raises(UnicodeDecodeError):
        cache.read()

    env_path.write_text("MEIVA_SDK_CALL_SAMPLING_ENABLED=true\nMEIVA_SDK_CALL_SAMPLE_EVERY=7\n")
    cache.refresh()

    assert cache.read() == SamplingPolicy(sampling_enabled=True, sample_every=7)


def test_invalid_schema_is_not_reported_as_a_retained_policy(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    cache = sampling_owner_serving(SamplingPolicy(), env_path)
    env_path.write_text("MEIVA_SDK_CALL_SAMPLE_EVERY=0\n")
    cache.refresh()
    with pytest.raises(ValidationError):
        cache.read()


def test_failed_policy_read_still_starts_a_refresh_when_due(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    cache = sampling_owner_serving(SamplingPolicy(), env_path, refresh_seconds=0.0)
    env_path.write_text("MEIVA_SDK_CALL_SAMPLE_EVERY=0\n")
    cache.refresh()
    snapshot = SamplingPolicy(sample_every=9)
    env_path.write_text("MEIVA_SDK_CALL_SAMPLE_EVERY=9\n")

    with pytest.raises(ValidationError):
        cache.read()
    worker = cache.worker
    assert worker is not None and worker.completed.wait(5)
    assert cache.read() == snapshot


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
