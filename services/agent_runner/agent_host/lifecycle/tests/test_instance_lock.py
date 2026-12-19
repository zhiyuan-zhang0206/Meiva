from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from base.native_process.ownership import OwnedProcess
from base.paths import agent_host_lock_path
from services.agent_runner.agent_host.lifecycle.instance import (
    AlreadyRunningError,
    HeldInstanceLock,
)


def test_a_second_holder_of_the_same_host_lock_is_refused(tmp_path: Path) -> None:
    first = HeldInstanceLock(tmp_path)
    try:
        with pytest.raises(AlreadyRunningError, match=r"agent_host\.lock"):
            HeldInstanceLock(tmp_path)
    finally:
        first.close()
    HeldInstanceLock(tmp_path).close()


def test_the_lock_records_the_holders_native_identity(tmp_path: Path) -> None:
    lock = HeldInstanceLock(tmp_path)
    try:
        record = json.loads(agent_host_lock_path(tmp_path).read_text(encoding="utf-8"))
        assert OwnedProcess.from_record(record).pid == os.getpid()
    finally:
        lock.close()
