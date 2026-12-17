"""The `meiva` entry owns one event pipeline per command.

`cli.main.dispatch_parsed` builds the command's producer once, hands the same owner to the
command, and drains and closes it when the command returns, whether its body succeeded or
failed.
"""

from __future__ import annotations

import argparse
import re
import sys
import threading
from pathlib import Path

import pytest

import cli.main as _main
from base import telemetry
from base.clock.tests.fakes import system_clock
from base.cluster.machine import MachineIdentityReader
from base.telemetry import EventPipeline
from cli.database import OperatorEventPipeline, operator_event_pipeline
from cli.database.runtime import CommandRuntime
from cli.database.tests.command_inputs import command_runtime as command_runtime

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def test_logging_and_dispatch_borrow_the_same_producer(
    tmp_path: Path, cli_log_sinks: list[str]
) -> None:
    machines: list[MachineIdentityReader] = []
    homes: list[Path] = []
    pipelines: list[EventPipeline] = []
    inputs: list[EventPipeline] = []

    def producer_factory(
        machine: MachineIdentityReader, home: Path, command: CommandRuntime
    ) -> OperatorEventPipeline:
        machines.append(machine)
        homes.append(home)
        pipeline = telemetry.EventPipeline(now=system_clock().now, writer=lambda _batch: None)
        pipelines.append(pipeline)
        owner = OperatorEventPipeline.wrapping(
            pipeline,
            machine=machine,
            home=home,
            now=system_clock().now,
            otlp_enabled=command.otlp_enabled,
            otlp_endpoint=command.otlp_endpoint,
            rng=command.rng,
        )
        owner.log_sinks = cli_log_sinks
        return owner

    def dispatch(args: argparse.Namespace) -> int:
        assert args.runtime.machine is machines[-1]
        assert args.runtime.home == homes[-1], "the producer and the runtime name one home"
        inputs.append(args.producer())
        return 0

    for _ in range(2):
        args = _main.parse_command_args(["pty", "status"])
        args.func = dispatch
        assert (
            _main.dispatch_parsed(
                args,
                declared=tmp_path,
                producer_factory=producer_factory,
            )
            == 0
        )

    assert cli_log_sinks == []
    assert homes == [tmp_path.resolve(), tmp_path.resolve()]
    assert machines[0] is not machines[1]
    assert inputs == pipelines
    assert all(p.stopped for p in pipelines)


# meiva:note
# A handler that reports without building telemetry of its own: its one event reaches the pipeline
# only through the producer the entry hands it.
def _cold_report(args: argparse.Namespace) -> int:
    telemetry.emit(
        "telemetry",
        "converge_file_overwritten",
        producer=args.producer,
        level="error",
        source="cli-cold-report",
        attributes={"path": "/dev/null", "key": "probe", "surface": "cli"},
    )
    return 2


def test_cold_reporter_delivers_through_main_owned_pipeline(tmp_path: Path) -> None:
    event = "converge_file_overwritten"
    result = 2
    events: list[telemetry.Event] = []
    pipelines: list[telemetry.EventPipeline] = []

    def producer_factory(
        machine: MachineIdentityReader, home: Path, command: CommandRuntime
    ) -> OperatorEventPipeline:
        pipeline = telemetry.EventPipeline(now=system_clock().now, writer=events.extend)
        pipelines.append(pipeline)
        return OperatorEventPipeline.wrapping(
            pipeline,
            machine=machine,
            home=home,
            now=system_clock().now,
            otlp_enabled=command.otlp_enabled,
            otlp_endpoint=command.otlp_endpoint,
            rng=command.rng,
        )

    args = _main.parse_command_args(["pty", "status"])
    args.func = _cold_report
    before_process_pipeline = telemetry.process_state["pipeline"]
    assert (
        _main.dispatch_parsed(
            args,
            declared=tmp_path,
            producer_factory=producer_factory,
        )
        == result
    )
    assert telemetry.process_state["pipeline"] is before_process_pipeline
    assert len(pipelines) == 1 and pipelines[0].stopped
    assert [record.event_name for record in events] == [event]


def test_quiet_command_does_not_construct_pipeline(
    command_runtime: CommandRuntime, tmp_path: Path
) -> None:
    owner = operator_event_pipeline(
        machine=command_runtime.machine,
        home=tmp_path,
        now=system_clock().now,
        otlp_enabled=command_runtime.otlp_enabled,
        otlp_endpoint=command_runtime.otlp_endpoint,
        rng=command_runtime.rng,
    )
    assert owner.close() is None

    producers: list[OperatorEventPipeline] = []

    def quiet(args: argparse.Namespace) -> int:
        producers.append(args.producer)
        return 0

    args = _main.parse_command_args(["pty", "status"])
    args.func = quiet
    assert (
        _main.dispatch_parsed(
            args,
            declared=tmp_path,
            producer_factory=_main.operator_producer,
        )
        == 0
    )
    assert len(producers) == 1
    assert producers[0].close() is None


def test_unfinished_command_writer_remains_owned_until_join(
    command_runtime: CommandRuntime,
    tmp_path: Path,
) -> None:
    entered = threading.Event()
    release = threading.Event()

    def write(_batch: list[telemetry.Event]) -> None:
        entered.set()
        assert release.wait(5)

    pipeline = telemetry.EventPipeline(now=system_clock().now, writer=write, batch_size=1)
    owner = OperatorEventPipeline.wrapping(
        pipeline,
        machine=command_runtime.machine,
        home=tmp_path,
        now=system_clock().now,
        otlp_enabled=command_runtime.otlp_enabled,
        otlp_endpoint=command_runtime.otlp_endpoint,
        rng=command_runtime.rng,
    )
    try:
        telemetry.emit("telemetry", "converge_file_overwritten", producer=owner)
        assert entered.wait(5)
        receipt = owner.close(timeout=0)
        assert receipt is not None
        assert receipt.status is telemetry.DrainStatus.UNFINISHED
        assert owner() is pipeline and not pipeline.stopped
    finally:
        release.set()
        receipt = owner.close()
        assert receipt is not None
        assert receipt.status is telemetry.DrainStatus.COMPLETED


@pytest.mark.parametrize("body_fails", [False, True])
def test_command_close_preserves_original_writer_error_and_primary(
    body_fails: bool,
    tmp_path: Path,
) -> None:
    primary = ValueError("command failed")
    cleanup = RuntimeError("writer failed")

    def write(_batch: list[telemetry.Event]) -> None:
        raise cleanup

    pipeline = telemetry.EventPipeline(now=system_clock().now, writer=write)

    def producer_factory(
        machine: MachineIdentityReader, home: Path, command: CommandRuntime
    ) -> OperatorEventPipeline:
        return OperatorEventPipeline.wrapping(
            pipeline,
            machine=machine,
            home=home,
            now=system_clock().now,
            otlp_enabled=command.otlp_enabled,
            otlp_endpoint=command.otlp_endpoint,
            rng=command.rng,
        )

    def dispatch(args: argparse.Namespace) -> int:
        telemetry.emit("telemetry", "converge_file_overwritten", producer=args.producer)
        if body_fails:
            raise primary
        return 0

    args = _main.parse_command_args(["pty", "status"])
    args.func = dispatch
    with pytest.raises(ValueError if body_fails else RuntimeError) as caught:
        _main.dispatch_parsed(
            args,
            declared=tmp_path,
            producer_factory=producer_factory,
        )
    assert caught.value is (primary if body_fails else cleanup)
    assert pipeline.stopped
    with pytest.raises(RuntimeError) as repeated:
        args.producer.close(timeout=0)
    assert repeated.value is cleanup
    if body_fails:
        assert any("writer failed" in note for note in primary.__notes__)


@pytest.mark.parametrize("body_fails", [False, True])
def test_embedded_command_releases_sinks_before_its_stderr_closes(
    command_runtime: CommandRuntime,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    body_fails: bool,
) -> None:
    from contextlib import redirect_stderr
    from io import StringIO

    from base.log import logger

    def fail_command() -> None:
        raise ValueError("command failure")

    records: list[str] = []
    caller_sink = logger.add(lambda message: records.append(str(message)), diagnose=False)
    try:
        for _ in range(2):
            owner = OperatorEventPipeline.wrapping(
                EventPipeline(now=system_clock().now, writer=lambda _rows: None),
                attach_process_logging=True,
                machine=command_runtime.machine,
                home=tmp_path,
                now=system_clock().now,
                otlp_enabled=command_runtime.otlp_enabled,
                otlp_endpoint=command_runtime.otlp_endpoint,
                rng=command_runtime.rng,
            )
            with StringIO() as stream, redirect_stderr(stream):
                try:
                    owner.initialize_logging("embedded")
                    logger.warning("inside embedded command")
                    assert "inside embedded command" in stream.getvalue()
                    if body_fails:
                        fail_command()
                except ValueError:
                    owner.close_command(primary=sys.exception())
                else:
                    owner.close_command(primary=None)
            logger.warning("after stream closed")
        assert sum("after stream closed" in record for record in records) == 2
        assert "closed file" not in capsys.readouterr().err
    finally:
        logger.remove(caller_sink)


@pytest.mark.parametrize("malformed_header", [False, True], ids=["raw-url", "invalid-token"])
def test_bootstrap_failure_keeps_credentials_and_gateway_url_out_of_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], malformed_header: bool
) -> None:
    from base.host.env.boot_policy import BootstrapFetch
    from base.host.env.bootstrap import resolve_bootstrap_config
    from base.host.net.tests.local_http import closed_port_url, serve_json

    args = _main.parse_command_args(["pty", "status"])
    sensitive_marker = "synthetic-header-marker"
    url_marker = "synthetic-url-marker"
    with serve_json({}) as gateway:
        url = (
            gateway.url
            if malformed_header
            else closed_port_url().replace("://", f"://user:{url_marker}@")
        )

        def dispatch(_args: argparse.Namespace) -> int:
            _ = resolve_bootstrap_config(
                {
                    "MEIVA_GATEWAY_URL": url,
                    "MEIVA_API_TOKEN": f"{sensitive_marker}\ninvalid",
                },
                home=tmp_path,
                now=0.0,
                tuning=BootstrapFetch(attempts=1),
            )
            pytest.fail("expected bootstrap to reject the request")

        args.func = dispatch
        assert (
            _main.dispatch_parsed(
                args,
                declared=tmp_path,
                producer_factory=lambda machine, home, command: OperatorEventPipeline.recording(
                    machine=machine,
                    home=home,
                    now=system_clock().now,
                    log_sinks=[],
                    otlp_enabled=command.otlp_enabled,
                    otlp_endpoint=command.otlp_endpoint,
                    rng=command.rng,
                ),
            )
            == 1
        )

    err = capsys.readouterr().err
    assert ("LocalProtocolError" if malformed_header else "no snapshot") in err
    assert sensitive_marker not in err and url_marker not in err
