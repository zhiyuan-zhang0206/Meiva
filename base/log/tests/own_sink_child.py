# meiva:note
# Child process for the "opens its own sink" half of the redaction test: no `init_*`, no
# `prepare_process_logging` -- exactly the shape of `pty_sessions` and the MCP daemon,
# which add their own stderr sink and would otherwise log every record unmasked.

from __future__ import annotations

import sys
from pathlib import Path

from base.log import logger
from base.log.sinks import add_sink

# meiva:note
# A constant rather than a literal at the call site: the bandit rule reads a literal handed to a
# `token=` argument as a real credential.
_FAKE_TOKEN = "fixture-value-sink"  # noqa: S105


def main(target: str) -> None:
    add_sink(Path(target), format="{message} {extra}", level="INFO")
    logger.info("dial", token=_FAKE_TOKEN, token_count=3)


if __name__ == "__main__":
    main(sys.argv[1])
