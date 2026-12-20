# meiva:note
# The operation that points this process tree at a fresh temporary home. It is for a program's
# top level and nothing else calls it; it is the only code in `meiva_meta_harness.host.env` that writes
# `os.environ` directly.

from __future__ import annotations

import os
from pathlib import Path

__all__ = ["enter_scratch_home"]


# meiva:note
# Point this process tree at a fresh temporary home, whatever its environment carries.
#
# For a script that imports application code but must not touch the host's
# cluster (the scripts git hooks launch): it sets `MEIVA_HOME` to a new
# private directory, so nothing in the tree resolves `~/.meiva` or reads another
# home's `.env`. Call it
# before the tool's first application import, and only when the tool runs as a
# program (`if __name__ == "__main__":`): every descendant inherits the home,
# so a module that enters one while being imported replaces the importing
# process's own. The directory is removed at exit.
#
# A pytest process refuses: the session home is set before any project import
# and every later test reads it, so a tool imported at collection that entered
# a scratch home would silently redirect the whole worker.
def enter_scratch_home() -> Path:
    import atexit
    import shutil
    import sys
    import tempfile

    if "pytest" in sys.modules:
        raise RuntimeError(
            "enter_scratch_home() was called inside a pytest process: it would replace the "
            "session's MEIVA_HOME for every later test. A tool calls it only as a program, "
            'behind `if __name__ == "__main__":`; run the tool in a subprocess to test it.'
        )

    home = Path(tempfile.mkdtemp(prefix="meiva-scratch-home-"))
    os.environ["MEIVA_HOME"] = str(home)
    atexit.register(shutil.rmtree, home, ignore_errors=True)
    return home
