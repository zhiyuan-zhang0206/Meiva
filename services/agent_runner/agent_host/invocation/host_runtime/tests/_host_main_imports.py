"""Print the `host_json_ops` modules loaded by importing the Agent Host entry point."""

import sys

from services.agent_runner.agent_host.invocation.host_runtime import __main__ as host_main

loaded = sorted(name for name in sys.modules if name.endswith(".host_json_ops"))
_ = sys.stdout.write(f"{host_main.__name__} {loaded}\n")
