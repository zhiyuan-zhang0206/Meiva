"""Bounded one-shot requests to the Meiva Harness CLI."""

from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel

from base.api_contracts.harness.arp.jsonl import MAX_HARNESS_FRAME_BYTES, dump_frame
from base.host.env.lifecycle import run_bounded
from base.host.env.process_lifecycle import ProcessKind


def request_harness[T: BaseModel](
    executable: Path,
    environment: Mapping[str, str],
    request: BaseModel,
    response: type[T],
    *,
    command: str,
    timeout: float,
) -> T:
    child = run_bounded(
        ProcessKind.MEIVA_HARNESS,
        (str(executable.resolve(strict=True)), command),
        timeout,
        input=dump_frame(request),
        capture_output=True,
        env={
            name: value
            for name, value in environment.items()
            if name not in {"PYTHONPATH", "PYTHONHOME"}
        },
    )
    if child.returncode:
        detail = child.stderr.decode("utf-8", errors="replace").strip()[-2000:]
        raise ValueError(f"Meiva Harness command exited with {child.returncode}: {detail}")
    output = child.stdout
    if (
        len(output) > MAX_HARNESS_FRAME_BYTES
        or not output.endswith(b"\n")
        or output.count(b"\n") != 1
    ):
        raise ValueError("Meiva Harness command did not return one bounded JSONL frame")
    return response.model_validate_json(output)
