"""Read and validate an MH-owned batch over the source CLI."""

from collections.abc import Mapping
from pathlib import Path

from base.api_contracts.harness import ForkThreadRequest, ForkThreadResult
from base.api_contracts.harness.arp.jsonl import RecordBatch, RecordRequest
from meiva.sdk_surface.operations.harness_cli import request_harness


def read_records(
    executable: Path, environment: Mapping[str, str], request: RecordRequest
) -> RecordBatch:
    batch = request_harness(
        executable, environment, request, RecordBatch, command="--records", timeout=30
    )
    batch.check_request(request)
    return batch


def fork_thread(
    executable: Path, environment: Mapping[str, str], request: ForkThreadRequest
) -> ForkThreadResult:
    result = request_harness(
        executable, environment, request, ForkThreadResult, command="--fork", timeout=30
    )
    result.check_request(request)
    return result
