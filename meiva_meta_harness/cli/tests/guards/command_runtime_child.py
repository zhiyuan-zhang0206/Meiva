# meiva:note
# A real unavailable configuration must not prevent constructing independent command roots.

import sys
from pathlib import Path

from meiva_meta_harness.cli.database.runtime import CommandRuntime


def main(home: Path) -> None:
    first = CommandRuntime.create(home)
    second = CommandRuntime.create(home)
    assert first.machine is not second.machine
    assert first.host.environ == second.host.environ


if __name__ == "__main__":
    main(Path(sys.argv[1]))
