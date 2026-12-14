from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable
from pathlib import Path

from base.log import logger

_log = logging.getLogger("services.agent_runner.agent_host.daemon")

STDOUT_LOG_ROTATE_BYTES = 1 << 30
_STDOUT_LOG_ROTATE_POLL_S = 60.0
_STDOUT_LOG_NAME = "meiva-agent-host"


def stdout_log_path(*, logs_dir: Path) -> Path:
    return logs_dir / f"{_STDOUT_LOG_NAME}.out.log"


def rotate_stdout_log_files(log_path: Path) -> None:
    one = log_path.with_name(log_path.name + ".1")
    two = log_path.with_name(log_path.name + ".2")
    with contextlib.suppress(OSError):
        two.unlink()
    log_path.replace(one)


def rotate_stdout_log_if_needed(
    *,
    log_path: Path,
    rotate_bytes: int = STDOUT_LOG_ROTATE_BYTES,
    open_fd: Callable[[Path, int, int], int] = os.open,
) -> int | None:
    try:
        size = os.fstat(1).st_size
    except OSError:
        return None
    if size < rotate_bytes:
        return None
    rotated = False
    try:
        rotate_stdout_log_files(log_path)
        rotated = True
        fd = open_fd(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    except OSError:
        if rotated:
            with contextlib.suppress(OSError):
                one = log_path.with_name(log_path.name + ".1")
                one.replace(log_path)
        _log.exception(
            "[agent-host] stdout log rotation failed — fd 1 still points at the old file"
        )
        return None
    try:
        os.dup2(fd, 1)
        os.dup2(fd, 2)
    finally:
        if fd > 2:
            os.close(fd)
    return size


async def rotate_stdout_log_forever(log_path: Path) -> None:
    rotate_stdout_log_if_needed(log_path=log_path)
    while True:
        await asyncio.sleep(_STDOUT_LOG_ROTATE_POLL_S)
        try:
            rotated_at = rotate_stdout_log_if_needed(log_path=log_path)
        except Exception:
            _log.exception("[agent-host] stdout log rotation pass failed — retrying next interval")
            continue
        if rotated_at is not None:
            logger.info(
                "[agent-host] rotated the raw stdout transcript at {size} bytes "
                "(ceiling {ceiling})",
                event="host_stdout_log_rotated",
                size=rotated_at,
                ceiling=STDOUT_LOG_ROTATE_BYTES,
            )
