import asyncio
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import psutil
import pytest

from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.file_routes import (
    LocalFileStreams,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.to_user.host_workspace import HostFileMediaRead


class _SlowCustody:
    """The custody check before the file is opened, held until the test lets it go."""

    node = SimpleNamespace(local_node="here")

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.go_on = threading.Event()
        self.left = threading.Event()

    @contextmanager
    def local_turn_transaction(self, *_args: object, **_options: object) -> Generator[None]:
        self.entered.set()
        assert self.go_on.wait(5)
        yield


async def test_a_request_cancelled_while_its_file_is_opened_leaves_nothing_open(
    tmp_path: Path,
) -> None:
    workspace = tmp_path.resolve()
    clip = workspace / "clip.mp4"
    _ = clip.write_bytes(b"0123456789")
    custody = _SlowCustody()
    files = LocalFileStreams(cast("HostLocalWrites", custody), {AGENT: workspace})

    async def request() -> None:
        async with files.open(HostFileMediaRead(agent=AGENT, path="clip.mp4")):
            pytest.fail("a cancelled request got its file")

    task = asyncio.create_task(request())
    assert await asyncio.to_thread(custody.entered.wait, 5)
    _ = task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    custody.go_on.set()
    await asyncio.get_running_loop().shutdown_default_executor()
    assert not any(Path(opened.path) == clip for opened in psutil.Process().open_files())
