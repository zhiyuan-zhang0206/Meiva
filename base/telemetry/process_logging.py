"""The process-logging entry point of a long-running service.

`base.log.process.start_process_logging` owns the process-level sinks and their idempotency guard
(stderr, the `<name>.log` file, the stdlib intercept); this module names the service's file and writes
its `service_started` line.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from base.log import logger
from base.log.process import start_process_logging

__all__ = ["LoadedImage", "init_gateway_process"]


class LoadedImage(Protocol):
    """What a service boot stamps on its start line: the loaded source commit.

    `base.native_process.loaded_commit.LoadedCommit` is the production capture; only `sha` is read.
    """

    @property
    def sha(self) -> str | None: ...


# meiva:note
# Called once at a long-running service's start: stderr (human) + file (`<name>.log`) under the
# `logs/` directory of the `home` the entry resolved. Each service writes its own `<name>.log`, so
# its lines (including a top-level crash traceback) are isolated and postmortem-able.
#
# Idempotent: a repeat in the same process is a no-op (see `base.log.process.init_done`), so a
# service that reuses a healthcheck which calls this again accumulates no sinks.
def init_gateway_process(
    name: str = "gateway",
    *,
    machine_reader: Callable[[], str],
    image: LoadedImage,
    home: Path,
) -> None:
    def announce() -> None:
        # One `service_started` line per service boot; pid, sha and host tell restarts apart.
        logger.info(
            "service started: {name} (pid={pid}, sha={sha}, host={host})",
            event="service_started",
            name=name,
            pid=os.getpid(),
            sha=image.sha,
            host=machine_reader(),
        )

    start_process_logging(name, announce=announce, home=home)
