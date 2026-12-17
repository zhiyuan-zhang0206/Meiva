from __future__ import annotations

import json
import sys

from base.config import ConfigBoot
from base.daemon.endpoints import ServiceEndpoints
from base.paths import meiva_home, run_dir


def main() -> None:
    # meiva:note
    # The reader is named here, at the process's own entry: the table module holds no default.
    config = ConfigBoot()
    table = ServiceEndpoints.from_fields(config.get_field, runtime=run_dir(meiva_home()))
    sys.stdout.write(
        json.dumps(
            {
                endpoint.name: {
                    "port": endpoint.health_port,
                    "pidfile": str(endpoint.pidfile),
                    "override": config.get_field(f"{endpoint.name}_health_port"),
                    "legacy_pidfile": str(run_dir(meiva_home()) / f"{endpoint.name}.pid"),
                }
                for endpoint in table
            }
        )
    )


if __name__ == "__main__":
    main()
