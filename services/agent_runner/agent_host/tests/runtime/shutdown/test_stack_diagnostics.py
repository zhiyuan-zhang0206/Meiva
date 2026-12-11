import asyncio
import logging
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import override

from services.agent_runner.agent_host.lifecycle.diagnostics import stack_diagnostics


def _wait_in_worker(started: threading.Event, finished: threading.Event) -> None:
    started.set()
    _ = finished.wait()


async def _bottom(started: asyncio.Event) -> None:
    started.set()
    _ = await asyncio.Event().wait()


async def _record_writer(started: asyncio.Event) -> None:
    await _bottom(started)


async def _exercise_signal(directory: Path) -> None:
    loop = asyncio.get_running_loop()
    dump_written = asyncio.Event()

    class ObserveDump(logging.Handler):
        @override
        def emit(self, record: logging.LogRecord) -> None:
            assert threading.current_thread() is not threading.main_thread()
            _ = sys.stderr.write(record.getMessage() + "\n")
            _ = loop.call_soon_threadsafe(dump_written.set)

    logger = logging.getLogger("stack-probe")
    logger.addHandler(ObserveDump())
    started, finished = threading.Event(), threading.Event()
    worker = threading.Thread(target=_wait_in_worker, args=(started, finished))
    worker.start()
    try:
        assert started.wait(2)
        task_started = asyncio.Event()
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(_record_writer(task_started), name="record-writer")
            _ = await task_started.wait()
            with stack_diagnostics(loop, directory, logger):
                signal.raise_signal(signal.SIGUSR2)
                _ = await asyncio.wait_for(dump_written.wait(), 3)
                assert not task.done()
            _ = task.cancel()
    finally:
        finished.set()
        worker.join()


def _send_signal(directory: Path) -> str:
    result = subprocess.run(  # noqa: S603 - disposable child, fixed module and test directory
        [
            sys.executable,
            "-m",
            "services.agent_runner.agent_host.tests.runtime.shutdown.test_stack_diagnostics",
            str(directory),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stderr


def test_sigusr2_writes_threads_and_await_chains_to_a_private_file(tmp_path: Path) -> None:
    log = _send_signal(tmp_path)
    (dump,) = tmp_path.glob("sigusr2-*.txt")
    assert log == f"SIGUSR2 stack dump written to {dump}\n"
    assert dump.stat().st_mode & 0o077 == 0
    body = dump.read_text()
    assert "SIGUSR2 stack dump" in body
    assert "_wait_in_worker" in body
    assert "Task 'record-writer'" in body
    assert "in _record_writer" in body
    assert "in _bottom" in body
    assert "awaiting FutureIter" in body


def test_sigusr2_file_error_does_not_stop_the_main_task(tmp_path: Path) -> None:
    log = _send_signal(tmp_path / "missing")
    assert log == "SIGUSR2 stack dump failed (FileNotFoundError)\n"


if __name__ == "__main__":
    asyncio.run(_exercise_signal(Path(sys.argv[1])))
