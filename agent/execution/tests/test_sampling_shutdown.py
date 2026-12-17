import errno
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from loguru import logger

from agent.execution import child
from agent.execution.protocol import ResultPayload
from base.agents.sdk import call_policy
from base.agents.sdk.tests.sampling_owners import gated_sampling_owner
from base.packages.plugin_config_images import DiskPluginConfigImages
from base.packages.plugins.extensions import ExtensionRegistry, PluginContributions, SdkNamespace
from base.paths.home import resolve_meiva_home
from meiva.sdk_surface import install
from meiva.tests.fixtures.pin_agent import pin_agent


def _assert_outcome(
    payload: ResultPayload,
    outcome: str,
    sampling: call_policy.SamplingPolicyOwner,
    body_error: ValueError,
    reports: list[str],
) -> None:
    if outcome == "blocked":
        assert payload.kind == "done"
        assert sampling.worker is not None and sampling.worker.thread.is_alive()
        assert any("refresh unfinished" in report for report in reports)
    elif outcome == "body_failure":
        assert payload.kind == "crashed" and payload.exc_type == "ValueError"
        assert payload.full_traceback is not None
        assert "UnicodeDecodeError" in payload.full_traceback
        assert body_error.__notes__ and "shutdown also failed" in body_error.__notes__[0]
    else:
        assert payload.kind == "crashed" and payload.exc_type == "UnicodeDecodeError"


# meiva:note
# The writing end of the refresh's FIFO, opened once the refresh is blocked opening the reading end:
# a non-blocking writer open fails with ENXIO until a reader is waiting.
def _writer_once_read(fifo: Path, *, timeout_s: float = 2.0) -> int:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            return os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as exc:
            if exc.errno != errno.ENXIO or time.monotonic() > deadline:
                raise
            time.sleep(0.01)


@pytest.mark.usefixtures("emitted_events")
@pytest.mark.parametrize("outcome", ["blocked", "body_failure", "refresh_failure"])
def test_run_code_collects_sampling_at_its_result_boundary(outcome: str, tmp_path: Path) -> None:
    body_error = ValueError("agent body failed")
    fifo = tmp_path / ".env"
    sampling = gated_sampling_owner(fifo)
    writer: list[int] = []

    def body() -> None:
        # Held open without bytes, the writer keeps a "blocked" refresh waiting in its read.
        writer.append(_writer_once_read(fifo))
        if outcome != "blocked":
            _ = os.write(writer[0], b"MEIVA_SDK_CALL_SAMPLE_EVERY=\xff\xfe\n")
            os.close(writer.pop())
            assert sampling.worker is not None and sampling.worker.completed.wait(5)
        if outcome == "body_failure":
            raise body_error

    install.uninstall()
    install.install(
        ExtensionRegistry(
            (
                (
                    "probe",
                    PluginContributions(
                        sdk_namespaces=(SdkNamespace("probe", SimpleNamespace(body=body)),)
                    ),
                ),
            )
        ),
        sampling=sampling,
        config_images=DiskPluginConfigImages(resolve_meiva_home()),
    )
    pin_agent(37)
    payload = ResultPayload(kind="done")
    reports: list[str] = []
    sink = logger.add(lambda message: reports.append(str(message)))
    try:
        child.run_code("import meiva; meiva.probe.body()", payload)
        assert payload.code_reached
        _assert_outcome(payload, outcome, sampling, body_error, reports)
        assert sampling.error is None or isinstance(sampling.error[0], UnicodeDecodeError)
    finally:
        for fd in writer:
            os.close(fd)
        if sampling.worker is not None:
            assert sampling.worker.completed.wait(5)
            assert sampling.worker.stop(2)
        logger.remove(sink)
        install.uninstall()
