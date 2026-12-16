# meiva:note
# The environment a session forwards is the mapping its caller hands the builder, not a second read
# of `os.environ`.
from __future__ import annotations

import os
import sys
from pathlib import Path

from base.host.env.harness_binaries import GIT_SHIM_DIR
from meiva.shell.sessions import session_host


# meiva:note
# The builder is a function of the mapping it is handed: the PATH the session receives ends with
# the caller's, not this process's. `PATH` is present in both, so a builder that read the process
# environment instead would answer the wrong suffix.
def test_the_session_host_forwards_the_mapping_it_is_handed() -> None:
    host = session_host({"PATH": "/only-the-caller/bin"})
    assert host.forwarded["PATH"].endswith("/only-the-caller/bin")
    assert "VIRTUAL_ENV" in host.forwarded
    assert Path(host.forwarded["MEIVA_PYTHON"]).name == "meiva_python.sh"
    assert host.forwarded["MEIVA_PYTHON_EXECUTABLE"] == sys.executable


def test_the_session_host_puts_the_git_shim_first() -> None:
    host = session_host({"PATH": "/only-the-caller/bin"})
    entries = host.forwarded["PATH"].split(os.pathsep)
    assert entries[0] == str(GIT_SHIM_DIR.resolve())
    assert "/only-the-caller/bin" in entries
