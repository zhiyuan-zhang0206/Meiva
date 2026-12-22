# meiva:note
# Exercise process-owned logging state in a fresh interpreter.

from __future__ import annotations

import json
import sys
import threading
from functools import partial
from pathlib import Path
from uuid import UUID

from base.log import logger, prepare_process_logging
from base.log.process import init_subprocess_logger
from base.native_process.loaded_commit import LoadedCommit
from base.paths import logs_dir
from base.telemetry.process_logging import init_gateway_process


def main(role: str, home: Path) -> None:
    prepare_process_logging()
    before = set(threading.enumerate())
    try:
        for _ in range(3):
            if role == "subprocess":
                init_subprocess_logger(agent_id=UUID(int=17), home=home)
            else:
                initialize = partial(
                    init_gateway_process,
                    machine_reader=lambda: "test-host",
                    image=LoadedCommit(Path.cwd(), "test-image"),
                    home=home,
                )
                if role == "default-gateway":
                    initialize()
                else:
                    initialize("restarter")
                if role == "cross-role":
                    init_subprocess_logger(agent_id=UUID(int=17), home=home)
        logger.warning("idempotency-probe")
        new_threads = [thread.name for thread in threading.enumerate() if thread not in before]
    finally:
        logger.remove()
    sys.stdout.write(
        json.dumps(
            {
                "new_threads": new_threads,
                "files": {
                    path.name: [
                        json.loads(line)["record"] for line in path.read_text().splitlines()
                    ]
                    for path in logs_dir(home=home).glob("*.log")
                },
            }
        )
    )


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]))
