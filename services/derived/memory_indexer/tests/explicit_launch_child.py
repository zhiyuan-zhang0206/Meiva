"""Child process of the explicit-launch test: the service must serve without building ConfigBoot."""

from __future__ import annotations

import sys

from base.config import ConfigBoot
from services.derived.memory_indexer import daemon


def _refuse() -> ConfigBoot:
    raise AssertionError("ConfigBoot must not be built in explicit launch")


if __name__ == "__main__":
    daemon.main(sys.argv[1:], new_boot=_refuse)
