# meiva:note
# The control pipe a live Execution Host holds for an exec child that it has released, for tests
# that spawn the child themselves.

import os
from collections.abc import Generator
from contextlib import contextmanager


# meiva:note
# The read end to pass as the child's ``stdin``; the write end stays open for the block.
#
# An exec child waits for one release byte on its stdin before any user code, and kills its own
# process group when its stdin reaches end-of-file, so a test that starts `agent.execution.child`
# outside the Execution Host gets the byte already written and holds the write end open until
# the child has exited, exactly as the Execution Host keeps its end until the reap.
@contextmanager
def live_host_control() -> Generator[int]:
    read_end, write_end = os.pipe()
    _ = os.write(write_end, b"\x01")
    try:
        yield read_end
    finally:
        os.close(write_end)
        os.close(read_end)
