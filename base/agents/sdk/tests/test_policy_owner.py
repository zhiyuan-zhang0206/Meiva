import threading
import time
from pathlib import Path

import pytest

from base.agents.sdk.tests.sampling_owners import gated_sampling_owner

_UNREADABLE = b"MEIVA_SDK_CALL_SAMPLE_EVERY=\xff\xfe\n"


def _write_fifo(path: Path, content: bytes) -> threading.Thread:
    def write() -> None:
        with path.open("wb") as fifo:
            fifo.write(content)

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    return writer


def test_stop_retains_late_failure_and_actual_worker(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    owner = gated_sampling_owner(env_path)
    owner.read()
    worker = owner.worker
    assert worker is not None
    started = time.monotonic()
    assert owner.stop(0.02) is False
    assert time.monotonic() - started < 1
    assert owner.worker is worker and worker.thread.is_alive()
    with pytest.raises(RuntimeError, match="has stopped"):
        owner.read()
    writer = _write_fifo(env_path, _UNREADABLE)
    assert worker.completed.wait(5)
    writer.join(5)
    with pytest.raises(UnicodeDecodeError) as caught:
        owner.stop()
    assert owner.error is not None and caught.value is owner.error[0]
    assert not worker.thread.is_alive()


def test_stop_precedes_success_receipt(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    owner = gated_sampling_owner(env_path)
    owner.read()
    worker = owner.worker
    assert worker is not None
    writer = _write_fifo(env_path, _UNREADABLE)
    assert worker.completed.wait(5)
    writer.join(5)
    receipts: list[str] = []
    with pytest.raises(UnicodeDecodeError) as caught:
        owner.stop()
        receipts.append("done")
    assert owner.error is not None and caught.value is owner.error[0]
    assert receipts == []
