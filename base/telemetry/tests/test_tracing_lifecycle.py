from __future__ import annotations

import threading
from pathlib import Path

import pytest

from base.telemetry.otlp.trace_workers import CollectorRetry, TraceArm
from base.telemetry.tests.capture.trace_process import run_trace_scenario


def test_first_use_timeout_still_allows_late_arm_success(tmp_path: Path) -> None:
    run_trace_scenario(tmp_path, "late-success", lifecycle=True)


def test_real_sdk_arm_block_does_not_hold_stop_lock(tmp_path: Path) -> None:
    run_trace_scenario(tmp_path, "shutdown", lifecycle=True)


def test_unknown_late_arm_error_retains_identity_after_an_unfinished_stop() -> None:
    entered, release = threading.Event(), threading.Event()
    failure = BaseException("unexpected late owner defect")

    def initialize(_endpoint: str, _stop: threading.Event) -> None:
        entered.set()
        assert release.wait(5)
        raise failure

    owner = TraceArm("unused", initialize)
    assert owner.start()
    try:
        assert entered.wait(5)
        assert not owner.stop(timeout=0.01)
    finally:
        release.set()
        assert owner.finished.wait(5)
        with pytest.raises(BaseException) as raised:
            owner.stop(timeout=5)
        assert raised.value is failure


def test_collector_wait_does_not_run_preflight_and_stop_wakes_it(tmp_path: Path) -> None:
    receipt = tmp_path / "preflight"
    owner = CollectorRetry(
        initialize=receipt.touch,
        resolved=receipt.exists,
        interval=lambda: 300.0,
    )
    try:
        assert not receipt.exists()
        assert owner.stop(timeout=1)
        assert owner.finished.is_set()
        assert not receipt.exists()
    finally:
        owner.stop(timeout=5)


def test_retry_unknown_error_retains_identity() -> None:
    failure = BaseException("unexpected retry preflight")

    def initialize() -> None:
        raise failure

    owner = CollectorRetry(initialize=initialize, resolved=lambda: False, interval=lambda: 0)
    assert owner.finished.wait(5)
    with pytest.raises(BaseException) as raised:
        owner.stop(timeout=5)
    assert raised.value is failure


def test_stopped_synchronous_initializer_cancels_before_sdk_import(tmp_path: Path) -> None:
    run_trace_scenario(tmp_path, "cancelled-sync", lifecycle=True)
