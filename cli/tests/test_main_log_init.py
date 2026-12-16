"""The `meiva` entry owns one event pipeline per command.

`cli.main.dispatch_parsed` builds the command's producer once, hands the same owner to the
command, and drains and closes it when the command returns, whether its body succeeded or
failed.
"""

from __future__ import annotations

import argparse
import os
import random
import re
import sys
import threading
from pathlib import Path
from typing import Literal

import pytest
import yaml

import cli.main as _main
from base import telemetry
from base.clock import Clock, ClockConfig
from base.clock.tests.fakes import system_clock
from base.clock.tests.manual_timers import ManualTimers
from base.cluster.dataplane.direct_url import ClusterDirectUrl
from base.cluster.machine import MachineIdentityReader
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.config import DbConfig
from base.host.env.dotenv_boot import PLACEHOLDER_DB_URL
from base.host.system.tests.fake_commands import DARWIN_ARM64, fake_host
from base.paths.scratch import SYSTEM_SCRATCH
from base.sessions.tests.refuse_helper import refuse_helper
from base.telemetry import EventPipeline
from cli.database import (
    OperatorEventPipeline,
    open_operator_database,
    operator_event_pipeline,
)
from cli.database.runtime import CommandRuntime, UserSession
from cli.database.tests.cli_tests import operator_database as operator_database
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
                open_database=open_operator_database,
            )
            == 0
        )

    assert cli_log_sinks == []
    assert homes == [tmp_path.resolve(), tmp_path.resolve()]
    assert machines[0] is not machines[1]
    assert inputs == pipelines
    assert all(p.stopped for p in pipelines)


def _cold_report(
    name: Literal["schedule", "dashboard"],
    args: argparse.Namespace,
    path: Path,
) -> int:
    args.database_factory.adopt_login(PLACEHOLDER_DB_URL)
    if name == "schedule":
        from cli.commands.management import schedules_verify

        args.check_file = args.rows_file = None
        args.no_notify = False
        return schedules_verify.h_schedules_verify(args)
    from cli.commands.converge.spec import ConvergeCtx
    from cli.commands.observability import lgtm_native
    from cli.commands.observability.plans.lgtm.install import platform_tag

    repo = _REPO_ROOT
    tag = platform_tag(DARWIN_ARM64.system, DARWIN_ARM64.machine)
    assert tag is not None
    native = path / "lgtm/native"
    native.mkdir(parents=True)
    versions = yaml.safe_load((repo / "deploy/lgtm/native/versions.yml").read_text())
    (native / "version-prometheus").write_text(versions["prometheus"]["version"])
    (native / "platform-prometheus").write_text(tag)
    args.runtime.config.set_field("lgtm_storage_dir", str(path / "storage"))
    destination = native / "config/provisioning/dashboards/meiva-ops-main.json"
    destination.parent.mkdir(parents=True)
    destination.write_text("previous dashboard")
    args.runtime.machine.set(role="observability-station")
    context = ConvergeCtx(
        secure_rng=random.SystemRandom(),
        repo=repo,
        meiva_home=path,
        roles=frozenset({"observability-station"}),
        config=args.runtime.config,
        machine=args.runtime.machine,
        database_factory=args.database_factory,
        producer=args.producer,
        services=frozenset({"prometheus"}),
        helper=refuse_helper,
        host=fake_host(platform=DARWIN_ARM64, uid=os.geteuid()),
        session=UserSession(user_home=path, login_shell="/bin/zsh", interactive=False),
        timers=ManualTimers(),
        clock=Clock(
            ClockConfig("UTC", None, message_timestamp_weekday=False), timers=ManualTimers()
        ),
        terminal=args.runtime.terminal,
        scratch=SYSTEM_SCRATCH,
    )
    lgtm_native.ensure_lgtm_native_step(context)
    return 0


@pytest.mark.parametrize(
    ("name", "event", "result"),
    [
        ("schedule", "schedule_verify_failed", 2),
        ("dashboard", "lgtm_dashboard_render_failed", 0),
    ],
)
def test_cold_reporter_delivers_through_main_owned_pipeline(
    name: Literal["schedule", "dashboard"],
    event: str,
    result: int,
    tmp_path: Path,
) -> None:
    events: list[telemetry.Event] = []
    gates: list[ProcessDbGate] = []
    pipelines: list[telemetry.EventPipeline] = []

    # Handles are never dialed; the command's work opens its handles through one real operator gate.
    def open_database(
        config: DbConfig, gate: ProcessDbGate, direct_url: ClusterDirectUrl
    ) -> Database:
        gates.append(gate)
        return open_operator_database(config, gate, direct_url)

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

    def dispatch(args: argparse.Namespace) -> int:
        args.database_factory()
        return _cold_report(name, args, tmp_path)

    args = _main.parse_command_args(["pty", "status"])
    args.func = dispatch
    before_process_pipeline = telemetry.process_state["pipeline"]
    assert (
        _main.dispatch_parsed(
            args,
            declared=tmp_path,
            producer_factory=producer_factory,
            open_database=open_database,
        )
        == result
    )
    assert telemetry.process_state["pipeline"] is before_process_pipeline
    if name == "dashboard":
        destination = tmp_path / "lgtm/native/config/provisioning/dashboards/meiva-ops-main.json"
        reference = (
            _REPO_ROOT / "deploy/lgtm/config/grafana/provisioning/dashboards/meiva-ops-main.json"
        )
        assert destination.read_text() == reference.read_text()
    assert len(pipelines) == 1 and pipelines[0].stopped
    assert [record.event_name for record in events] == [event]
    assert gates and all(gate is gates[0] for gate in gates)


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
            open_database=open_operator_database,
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
        telemetry.emit("telemetry", "schedule_verify_failed", producer=owner)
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
        telemetry.emit("telemetry", "schedule_verify_failed", producer=args.producer)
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
            open_database=open_operator_database,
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
                open_database=open_operator_database,
            )
            == 1
        )

    err = capsys.readouterr().err
    assert ("LocalProtocolError" if malformed_header else "no snapshot") in err
    assert sensitive_marker not in err and url_marker not in err
