from __future__ import annotations

import json
import os
import sys

from base.daemon.endpoints import ServiceEndpoints
from base.paths import meiva_home, run_dir


def main() -> None:
    home = meiva_home()

    def read(name: str) -> int | None:
        raw = os.environ.get(f"MEIVA_{name.upper()}")
        return None if raw is None else int(raw)

    table = ServiceEndpoints.from_fields(read, runtime=run_dir(home))
    sys.stdout.write(
        json.dumps(
            {
                endpoint.name: {
                    "port": endpoint.health_port,
                    "pidfile": str(endpoint.pidfile),
                    "override": read(f"{endpoint.name}_health_port"),
                    "legacy_pidfile": str(run_dir(home) / f"{endpoint.name}.pid"),
                }
                for endpoint in table
            }
        )
    )


if __name__ == "__main__":
    main()
