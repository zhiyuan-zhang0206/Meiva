"""Run a Host entrypoint in a fresh interpreter and inspect its loaded modules."""

from __future__ import annotations

import sys


def main(mode: str) -> None:
    assert "meiva" not in sys.modules
    match mode:
        case "daemon":
            from mmhr.entrypoints import mcp_server

            assert callable(mcp_server.main)
        case "cli":
            from mmhr.cli.main import main as cli_main

            assert cli_main(["mcp", "list"]) == 0
        case "host":
            from mmhr.agent_host.invocation.host_runtime.serve import host_process

            assert host_process.__name__.endswith("host_process")
        case "pty":
            from mmhr.pty_sessions import daemon

            assert callable(daemon.main)
        case "skill":
            from mmhr.cli.main import main as cli_main

            assert cli_main(["skill", "scan", sys.argv[2]]) == 0
        case _:
            raise ValueError(f"unknown Host entrypoint probe: {mode}")
    assert "meiva" not in sys.modules


if __name__ == "__main__":
    main(sys.argv[1])
