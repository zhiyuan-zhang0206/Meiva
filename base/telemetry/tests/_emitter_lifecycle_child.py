from __future__ import annotations

import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from base import telemetry
from base.api_contracts.agent_contract import EventSink
from base.clock.tests.fakes import system_clock
from base.log import logger
from base.paths import meiva_home
from base.telemetry.delivery.pipeline import EventPipeline
from base.telemetry.delivery.receipts import Event
from base.telemetry.delivery.state import process_state


def _event() -> Event:
    return Event(
        datetime.now(UTC),
        None,
        None,
        None,
        "test",
        "test",
        "test",
        "log",
        "log",
        "info",
        "test",
        None,
    )


def owned_writer() -> None:
    written: list[Event] = []
    prior = set(threading.enumerate())
    pipeline = telemetry.EventPipeline(now=system_clock().now, writer=written.extend)
    try:
        telemetry.init_telemetry(
            home=meiva_home(),
            process="owned-process",
            pipeline=pipeline,
            machine_reader=lambda: "owned-machine",
        )
        assert len(set(threading.enumerate()) - prior) == 1
        telemetry.emit("log", "log", attributes={"owned": True})
        assert pipeline.sync(timeout=1).status is telemetry.DrainStatus.COMPLETED
        assert len(written) == 1
        assert written[0].machine == "owned-machine"
        assert written[0].process == "owned-process"
    finally:
        pipeline.stop(timeout=1)


# meiva:note
# Three emissions, three names, one loss: this process has no pipeline to send any of them and
# says so for the first one only. A raise here would fail the business write these calls sit in;
# silence would make a blind process read as an idle one. `remove()` leaves one sink so the
# parent counts records rather than copies of one record.
# meiva:link base/telemetry/README.md
def cold_emit() -> None:
    logger.remove()
    logger.add(sys.stderr, enqueue=False)
    prior_threads = set(threading.enumerate())
    telemetry.emit("log", "shell_ttl_expired", attributes={"cold": 1})
    telemetry.emit("log", "shell_ttl_expired", attributes={"cold": 2})
    telemetry.emit("log", "log", attributes={"cold": 3})
    assert set(threading.enumerate()) == prior_threads, "emit must not construct a writer"
    assert telemetry.flush().status is telemetry.DrainStatus.COMPLETED


# meiva:note
# A producer that answers `NoPipelineFactoryError` is declaring an absence, not failing: three
# emissions over two causes, one line per cause, and no traceback anywhere. `remove()` leaves
# one sink so the parent counts records rather than copies of one record.
# meiva:link base/telemetry/README.md
def emit_without_a_factory() -> None:
    logger.remove()
    logger.add(sys.stderr, enqueue=False)
    # meiva:note
    # The process this scenario is about: identity and its clock bound, no event stream.
    telemetry.bind_identity(process="no-stream", home=meiva_home(), now=system_clock().now)

    def no_factory() -> EventSink:
        raise telemetry.NoPipelineFactoryError("this context has no event pipeline factory")

    prior_threads = set(threading.enumerate())
    telemetry.emit("log", "shell_ttl_expired", producer=no_factory)
    telemetry.emit("log", "shell_ttl_expired", producer=no_factory)
    telemetry.emit("log", "log", producer=no_factory)
    assert set(threading.enumerate()) == prior_threads, "emit must not construct a writer"


# meiva:note
# The other half of the same seam: a producer whose own defect is a real sink failure keeps the
# report and the traceback. Folding it into the one-line absence would swallow the failure.
# meiva:link base/telemetry/README.md
def failing_producer() -> None:
    logger.remove()
    logger.add(sys.stderr, enqueue=False)
    telemetry.bind_identity(process="no-stream", home=meiva_home(), now=system_clock().now)

    def defective() -> EventSink:
        raise RuntimeError("sink defect")

    telemetry.emit("log", "log", producer=defective)


def replace_live_owner() -> None:
    first = telemetry.EventPipeline(now=system_clock().now, writer=lambda _batch: None)
    second = telemetry.EventPipeline(now=system_clock().now, writer=lambda _batch: None)
    try:
        telemetry.init_telemetry(home=meiva_home(), process="original-owner", pipeline=first)
        try:
            telemetry.init_telemetry(home=meiva_home(), process="replacement", pipeline=second)
        except RuntimeError as exc:
            assert "another event pipeline" in str(exc)
        else:
            raise AssertionError("a live process writer was replaced")
        assert telemetry.process_name() == "original-owner"
    finally:
        first.stop(timeout=1)
        second.stop(timeout=1)


def unreleasable_writer() -> None:
    logger.add(sys.stderr)
    entered = threading.Event()

    def blocked(batch: list[Event]) -> None:
        entered.set()
        threading.Event().wait()

    pipe = EventPipeline(now=system_clock().now, writer=blocked, batch_size=1, queue_maxsize=1)
    event = _event()
    pipe.enqueue(event)
    assert entered.wait(1)
    pipe.enqueue(event)
    started = time.monotonic()
    assert pipe.stop(timeout=0.03).status is telemetry.DrainStatus.UNFINISHED
    assert time.monotonic() - started < 0.5


def zero_sink_failure() -> None:
    logger.remove()

    def broken(batch: list[Event]) -> None:
        raise RuntimeError("zero-sink worker defect")

    pipe = EventPipeline(now=system_clock().now, writer=broken, batch_size=1)
    pipe.enqueue(_event())
    assert pipe._finished.wait(1)
    try:
        pipe.stop(timeout=1)
    except RuntimeError as exc:
        assert str(exc) == "zero-sink worker defect"
    else:
        raise AssertionError("worker failure was falsely acknowledged")


def reuse_joined_owner() -> None:
    first = telemetry.EventPipeline(now=system_clock().now, writer=lambda _batch: None)
    second = telemetry.EventPipeline(now=system_clock().now, writer=lambda _batch: None)
    try:
        telemetry.init_telemetry(home=meiva_home(), process="first", pipeline=first)
        assert not first.stopped
        assert first.stop(timeout=1).status is telemetry.DrainStatus.COMPLETED
        assert first.stopped
        telemetry.init_telemetry(home=meiva_home(), process="second", pipeline=second)
        assert telemetry.process_name() == "second"
        assert telemetry.sync(timeout=1).status is telemetry.DrainStatus.COMPLETED
    finally:
        first.stop(timeout=1)
        second.stop(timeout=1)


def collect_failed_owner() -> None:
    error = ValueError("original writer failure")

    def fail(batch: list[Event]) -> None:
        raise error

    first = telemetry.EventPipeline(now=system_clock().now, writer=fail, batch_size=1)
    second = telemetry.EventPipeline(now=system_clock().now, writer=lambda _batch: None)
    telemetry.init_telemetry(home=meiva_home(), process="first", pipeline=first)
    telemetry.emit("log", "log")
    try:
        first.stop(timeout=1)
    except ValueError as caught:
        assert caught is error
    assert first.stopped
    try:
        telemetry.init_telemetry(home=meiva_home(), process="second", pipeline=second)
    except ValueError as caught:
        assert caught is error
    else:
        raise AssertionError("a failed writer was silently replaced")
    assert telemetry.process_name() == "first"
    second.stop(timeout=1)


def init_without_dotenv() -> None:
    with tempfile.TemporaryDirectory() as raw_home:
        pipe = telemetry.EventPipeline(now=system_clock().now, writer=lambda _batch: None)
        try:
            telemetry.init_telemetry(
                home=Path(raw_home),
                process="computer-mcp",
                pipeline=pipe,
                machine_reader=lambda: "codex-user",
            )
            assert process_state["machine"] == "codex-user"
            assert process_state["machine_warned"] is False
        finally:
            assert pipe.stop(timeout=1).status is telemetry.DrainStatus.COMPLETED


SCENARIOS = {
    "owned_writer": owned_writer,
    "cold_emit": cold_emit,
    "emit_without_a_factory": emit_without_a_factory,
    "failing_producer": failing_producer,
    "replace_live_owner": replace_live_owner,
    "unreleasable_writer": unreleasable_writer,
    "zero_sink_failure": zero_sink_failure,
    "reuse_joined_owner": reuse_joined_owner,
    "collect_failed_owner": collect_failed_owner,
    "init_without_dotenv": init_without_dotenv,
}

if __name__ == "__main__":
    SCENARIOS[sys.argv[1]]()
