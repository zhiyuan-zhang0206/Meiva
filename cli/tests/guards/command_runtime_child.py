# meiva:note
# A real unavailable configuration must not prevent constructing independent command roots.

import sys
from pathlib import Path

from cli.database.runtime import CommandRuntime


def main(home: Path) -> None:
    first = CommandRuntime.create(home)
    second = CommandRuntime.create(home)
    assert first.machine is not second.machine
    assert first.environment.values is None and second.environment.values is None


if __name__ == "__main__":
    main(Path(sys.argv[1]))
