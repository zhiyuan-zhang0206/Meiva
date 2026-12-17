"""Lite-boot probes of the explicit configuration authority; never imported by a production entry.

Run as ``python -B _service_read_lite_child.py <scenario> [later-home]`` from the repository root.
The last stdout line is the JSON observation checked by the parent.
"""

from __future__ import annotations

import json
import sys


def import_stays_lite() -> None:
    import base.config as c
    import base.config.service_read  # noqa: F401  # pyright: ignore[reportUnusedImport]

    sys.stdout.write(
        json.dumps(
            {
                "boot": c.boot_state(),
                "pydantic_settings": "pydantic_settings" in sys.modules,
                "config_modules": sorted(m for m in sys.modules if m.startswith("base.config")),
            }
        )
        + "\n"
    )


if __name__ == "__main__":
    import_stays_lite()
