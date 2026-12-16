"""The operator command's event pipeline owner and the parsed-command accessors."""

from __future__ import annotations

import argparse
import random
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from base.cluster.machine import MachineIdentityReader
from base.host.boundary.options import attribute, options
from base.telemetry import DrainResult, EventPipeline

__all__ = [
    "OperatorEventPipeline",
    "operator_event_pipeline",
    "pipeline_owner_of",
    "producer_of",
]


class OperatorEventPipeline:
    """Retain one lazy command writer and its finite shutdown result."""

    def __init__(
        self,
        *,
        machine: MachineIdentityReader,
        home: Path,
        now: Callable[[], datetime],
        otlp_enabled: Callable[[], bool],
        otlp_endpoint: Callable[[], str],
        rng: random.Random,
        flush_interval_s: float = 0.5,
    ) -> None:
        self._machine = machine
        # meiva:note
        # The command's one generator, built by `cli.main`'s runtime and handed down: the pipeline
        # mints the process's `service.instance.id` from it, and an identifier is not a secret.
        self._rng = rng
        self._home = home
        self._now = now
        self._otlp_enabled = otlp_enabled
        self._otlp_endpoint = otlp_endpoint
        self._flush_interval_s = flush_interval_s
        self._pipeline: EventPipeline | None = None
        self._close_logging: Callable[[], None] | None = None
        self._attach_process_logging = True
        self.log_sinks: list[str] = []

    # meiva:note
    # Bind an already-built `EventPipeline` to this command owner.
    @classmethod
    def wrapping(
        cls,
        pipeline: EventPipeline,
        *,
        machine: MachineIdentityReader,
        home: Path,
        now: Callable[[], datetime],
        otlp_enabled: Callable[[], bool],
        otlp_endpoint: Callable[[], str],
        rng: random.Random,
        attach_process_logging: bool = False,
    ) -> OperatorEventPipeline:
        owner = cls(
            machine=machine,
            home=home,
            now=now,
            otlp_enabled=otlp_enabled,
            otlp_endpoint=otlp_endpoint,
            rng=rng,
        )
        owner._pipeline = pipeline
        owner._attach_process_logging = attach_process_logging
        return owner

    # meiva:note
    # Record `initialize_logging` sink names into `log_sinks` without opening process-wide sinks.
    @classmethod
    def recording(
        cls,
        *,
        machine: MachineIdentityReader,
        home: Path,
        now: Callable[[], datetime],
        log_sinks: list[str],
        otlp_enabled: Callable[[], bool],
        otlp_endpoint: Callable[[], str],
        rng: random.Random,
    ) -> OperatorEventPipeline:
        owner = cls(
            machine=machine,
            home=home,
            now=now,
            otlp_enabled=otlp_enabled,
            otlp_endpoint=otlp_endpoint,
            rng=rng,
        )
        owner._attach_process_logging = False
        owner.log_sinks = log_sinks
        return owner

    def __call__(self) -> EventPipeline:
        if self._pipeline is None:
            from base.telemetry import build_pipeline

            self._pipeline = build_pipeline(
                machine=self._machine,
                home=self._home,
                now=self._now,
                otlp_enabled=self._otlp_enabled,
                otlp_endpoint=self._otlp_endpoint,
                flush_interval_s=self._flush_interval_s,
                rng=self._rng,
            )
        return self._pipeline

    def initialize_logging(self, name: str) -> None:
        """Bind logging to this command's lazy writer and identity reader."""
        self.log_sinks.append(name)
        if not self._attach_process_logging or self._close_logging is not None:
            return
        from base.native_process.loaded_commit import LoadedCommit
        from base.telemetry.process_logging import init_cli_process

        self._close_logging = init_cli_process(
            name=name,
            producer=self,
            machine_reader=self._machine.name,
            home=self._home,
            deployed_sha=LoadedCommit.capture().sha,
        )

    def close_command(self, *, primary: BaseException | None) -> None:
        """Report unfinished shutdown and preserve the command's primary error."""
        try:
            result = self.close(timeout=5.0)
            if result is not None:
                from base.telemetry import DrainStatus

                if result.status is DrainStatus.UNFINISHED:
                    print(
                        "meiva: command telemetry writer did not finish before exit",
                        file=sys.stderr,
                    )
        except BaseException as cleanup:
            if primary is None:
                raise
            primary.add_note(f"command telemetry shutdown failed: {cleanup!r}")

    def close(self, timeout: float = 5.0) -> DrainResult | None:
        """Stop only an existing writer; retain unfinished handles and errors."""
        if self._close_logging is not None:
            self._close_logging()
            self._close_logging = None
        if self._pipeline is None:
            return None
        return self._pipeline.stop(timeout=timeout)


def operator_event_pipeline(
    machine: MachineIdentityReader,
    home: Path,
    now: Callable[[], datetime],
    *,
    otlp_enabled: Callable[[], bool],
    otlp_endpoint: Callable[[], str],
    rng: random.Random,
) -> OperatorEventPipeline:
    """Construct a lazy command owner without opening a writer."""
    return OperatorEventPipeline(
        machine=machine,
        home=home,
        now=now,
        otlp_enabled=otlp_enabled,
        otlp_endpoint=otlp_endpoint,
        rng=rng,
    )


@dataclass(frozen=True)
class _Producer:
    producer: Callable[[], EventPipeline]


# meiva:note
# The command's event producer as the callable the commands take (`producer=`): `cli.main` binds
# an `OperatorEventPipeline`, and a command only ever calls it for the pipeline.
def producer_of(args: argparse.Namespace) -> Callable[[], EventPipeline]:
    return options(args, _Producer).producer


# meiva:note
# The event pipeline owner `cli.main` bound to the parsed command (`args.producer`), as the class it
# is, for the start path that also initializes logging and closes the command through it.
def pipeline_owner_of(args: argparse.Namespace) -> OperatorEventPipeline:
    return attribute(args, "producer", OperatorEventPipeline)
