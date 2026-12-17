from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from base.host.env.boot_actions import boot_process_environment

assert "base.config" not in sys.modules
home = Path(sys.argv[1])
env = boot_process_environment(home)
sys.stdout.write(
    json.dumps(
        {
            "home": env["MEIVA_HOME"],
            "machine": env.get("MEIVA_MACHINE_NAME"),
            "tz": os.environ.get("TZ"),
            "live": os.environ.get("MEIVA_MACHINE_NAME"),
        }
    )
    + "\n"
)
assert "base.config" not in sys.modules
