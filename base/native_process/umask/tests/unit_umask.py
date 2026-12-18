# meiva:note
# Run a block as a launchd unit runs: under the unit umask. A test that proves a spawn site resets
# the mask for its child needs a parent whose own mask is the unit's, or the child would get the
# wanted mask whether the site reset it or not.

import os
from collections.abc import Generator
from contextlib import contextmanager

from base.native_process.umask.masks import UNIT_UMASK


@contextmanager
def under_unit_umask() -> Generator[None]:
    previous = os.umask(UNIT_UMASK)
    try:
        yield
    finally:
        _ = os.umask(previous)
