from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from base.host.proc import run_bounded

CHILD = Path(__file__).with_name("_boot_process_environment_child.py")


def test_the_home_env_file_and_its_timezone_reach_the_process(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text("MEIVA_MACHINE_NAME=desk\nMEIVA_TIMEZONE=Asia/Shanghai\n")
    env = {key: value for key, value in os.environ.items() if not key.startswith("MEIVA_")} | {
        "TZ": "UTC"
    }
    result = run_bounded(
        [sys.executable, str(CHILD), str(home)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "home": str(home),
        "machine": "desk",
        "tz": "Asia/Shanghai",
        "live": "desk",
    }
