# meiva:note
# Child process for the log-redaction test: open the process's own file sink, then log one record
# whose structured fields hold secret-named values, top level and nested, beside a field that must
# keep its value. Running it in its own interpreter exercises the wiring (`init_subprocess_logger`
# installing the patcher) without patching the module-level guard.

from __future__ import annotations

import sys
from pathlib import Path
from uuid import UUID

from base.log import logger
from base.log.process import init_subprocess_logger

# meiva:note
# Stand-ins for the masked values. Constants rather than literals at the call site: the bandit rule
# reads a literal handed to a `token=`/`password=` argument as a real credential.
_FAKE_PASSWORD = "fixture-value-argument"  # noqa: S105
_FAKE_TOKEN = "fixture-value-mapping"  # noqa: S105


def main(home: str) -> None:
    init_subprocess_logger(agent_id=UUID(int=7), home=Path(home))
    logger.info(
        "structured payload",
        event="log",
        token=_FAKE_TOKEN,
        password=_FAKE_PASSWORD,
        api={"gateway": "0e03", "token": _FAKE_TOKEN},
        token_count=3,
    )


if __name__ == "__main__":
    main(sys.argv[1])
