# meiva:note
# The Execution Host's entry: `python -I -B -X utf8 -m meiva_exec --control-fd N`, spawned only by
# the host (`supervisor.py`), which keeps the other end of the inherited E7 socketpair. It reads
# its own interpreter and the checkout that interpreter is installed from, then serves until the
# host closes E7.
# meiva:link meiva_exec/README.md

from __future__ import annotations

import asyncio
import logging
import socket
import sys

from base.clock import SYSTEM_TIMERS
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from base.toolchain.editable_install import current_interpreter_source_root

from .service import ExecHostService
from .unit import ExecHostConfig, UnitPorts, editable_guard
from .wire import FramedSocket


def main(argv: list[str]) -> None:
    if len(argv) != 2 or argv[0] != "--control-fd" or not argv[1].isdigit():
        raise SystemExit("usage: python -m meiva_exec --control-fd N")
    logging.basicConfig(
        stream=sys.stderr, level=logging.INFO, format="meiva_exec %(levelname)s %(message)s"
    )
    control = FramedSocket(socket.socket(fileno=int(argv[1])))
    config = ExecHostConfig(sys.executable, current_interpreter_source_root(sys.executable))
    refusal = editable_guard(config)
    if refusal is not None:
        logging.getLogger(__name__).error(
            "the interpreter's editable install is invalid; every unit is refused: %s %s",
            refusal.message,
            "; ".join(refusal.violations),
        )
    ports = UnitPorts(SYSTEM_PROCESS_CONTROL, SYSTEM_TIMERS.monotonic, SYSTEM_TIMERS.asleep)
    asyncio.run(ExecHostService(control, config, ports).serve())


if __name__ == "__main__":
    main(sys.argv[1:])
