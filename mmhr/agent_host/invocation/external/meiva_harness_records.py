"""Read and validate an MH-owned batch over the source CLI."""

from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from base.api_contracts.harness import ForkThreadRequest, ForkThreadResult
from base.api_contracts.harness.arp.jsonl import RecordBatch, RecordRequest
from base.lm.harness.request import request_harness
from base.paths import harness_root


def checkpoint_database(meiva_home: Path, agent: UUID) -> Path:
    """The native CLI owns this file. The Host only locates it for lifecycle checks."""
    return harness_root(meiva_home) / "state" / "agents" / str(agent) / "meiva_harness.db"


def read_records(
    executable: Path, environment: Mapping[str, str], request: RecordRequest
) -> RecordBatch:
    batch = request_harness(
        executable, environment, request, RecordBatch, command="--records", timeout=30
    )
    batch.check_request(request)
    return batch


def read_call_page(
    executable: Path,
    environment: Mapping[str, str],
    *,
    agent: UUID,
    thread_id: str,
    meiva_home: Path,
    after_seq: int,
) -> RecordBatch:
    """Read agent-wide usage evidence without opening the checkpoint database."""
    return read_records(
        executable,
        environment,
        RecordRequest(
            version=3,
            type="read_records",
            agent=agent,
            thread_id=thread_id,
            meiva_home=meiva_home,
            input_keys=(),
            turn_refs=(),
            after_seq=after_seq,
        ),
    )


def fork_thread(
    executable: Path, environment: Mapping[str, str], request: ForkThreadRequest
) -> ForkThreadResult:
    result = request_harness(
        executable, environment, request, ForkThreadResult, command="--fork", timeout=30
    )
    result.check_request(request)
    return result
