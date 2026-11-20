"""Probes of what an exec child's exit and first record import; run by test_lazy_child_telemetry.

`python -I -B -X utf8 child_lazy_telemetry.py <probe>` runs one scenario in a fresh interpreter and
prints one JSON report on its last line. Every probe imports inside its own function: a
module-level import would change what the probe measures.
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from base.clock.tests.fakes import system_clock


def zero_record_exit() -> list[str]:
    import agent.execution.child as exec_child  # the module under test

    exec_child.finalize_telemetry(clients=None)  # the zero-record exit path

    watched = ("base.telemetry", "base.telemetry.otlp.telemetry_otlp")
    return sorted(
        name for name in sys.modules if name.startswith("opentelemetry") or name in watched
    )


def identity_child_record() -> dict[str, object]:
    """The real identity-child arm path, then the exporter check.

    `init_logger` is the exact arm seam (file sink + event-pipeline sink + deferred OTLP arm);
    `emit_child_boot_timing` is the record that used to bring the exporter stack up within the
    first drain tick. A writer receipt observes that tick; the exporter's public flush reports the
    retained tail.
    """

    import agent.execution.child as exec_child
    from base.agents.context.clients import ClientSet
    from base.telemetry.delivery.receipts import DrainStatus, Event
    from base.telemetry.otlp import telemetry_otlp_exporting
    from base.telemetry.otlp.telemetry_otlp import OtlpBackend, default_exporter

    backends: list[OtlpBackend] = []

    def writer(events: list[Event], backend: OtlpBackend) -> None:
        backends.append(backend)
        backend.export_batch(events)

    with tempfile.TemporaryDirectory(prefix="lazy-child-") as home:
        pipeline = telemetry_otlp_exporting.ExportingEventPipeline(
            now=system_clock().now,
            writer=writer,
            exporter=default_exporter(
                now=system_clock().now,
                export_allowed=lambda: True,
                mirror_dir=Path(home),
                home=Path(home),
                enabled=lambda: True,
                endpoint=lambda: "http://127.0.0.1:4318",
                instance_id="test-instance",
            ),
        )
        clients = ClientSet(pipeline_factory=lambda: pipeline)
        exec_child.init_logger(
            999999,
            clients=clients,
            machine_reader=lambda: "lazy-child-probe",
            environ={},
            home=Path(home),
        )  # the real arm path (an earlier task M4b)
        # The boot clock is all the record reads; the SDK modules stay unimported.
        child = exec_child.ChildContext(
            meiva=None,  # pyright: ignore[reportArgumentType]
            boot_started_at=time.perf_counter(),
        )
        exec_child.emit_child_boot_timing(child, clients=clients, now=time.perf_counter())
        assert pipeline.sync(timeout=5.0).status is DrainStatus.COMPLETED
        assert backends
        unfinished = backends[0].flush(timeout=0).status is DrainStatus.UNFINISHED
        deferred = clients.exports_deferred()
        pipeline.stop(timeout=5.0)

    forbidden = (
        "opentelemetry.sdk._logs",
        "opentelemetry.exporter",
        "opentelemetry.proto",
        "requests",
        "urllib3",
        "google.protobuf",
    )
    loaded = sorted(name for name in sys.modules if name.startswith(forbidden))
    return {"deferred": deferred, "unfinished": unfinished, "forbidden": loaded}


PROBES: dict[str, Callable[[], object]] = {
    "zero_record_exit": zero_record_exit,
    "identity_child_record": identity_child_record,
}

if __name__ == "__main__":
    sys.stdout.write(json.dumps(PROBES[sys.argv[1]]()) + "\n")
