from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from base.host.system.hostport import Host


def test_the_system_host_is_this_machine(tmp_path: Path) -> None:
    handed = {"DISPLAY": str(tmp_path / "x11"), "ONLY_IN_THE_HANDED_MAPPING": "1"}
    host = Host.system(environ=handed)
    assert dict(host.environ) == handed
    assert "ONLY_IN_THE_HANDED_MAPPING" not in os.environ
    child = host.run(["/usr/bin/env"], timeout=10, capture_output=True, text=True)
    assert f"DISPLAY={handed['DISPLAY']}" in child.stdout.splitlines()
    assert "ONLY_IN_THE_HANDED_MAPPING=" not in child.stdout
    assert host.which is shutil.which
    assert host.uid == os.getuid()
    assert host.platform.executable == sys.executable
    assert host.platform.machine == platform.machine()
    assert host.platform.system == ("darwin" if sys.platform == "darwin" else "linux")


def test_the_system_host_bounds_a_command_by_its_timeout() -> None:
    with pytest.raises(subprocess.TimeoutExpired):
        Host.system(environ={}).run(["sleep", "30"], timeout=0.5)
