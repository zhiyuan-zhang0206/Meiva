# domain-owner-ok: 1-release compat shim for adopted bin/node_entry.py
from services.agent_runner.agent_host.invocation.host_runtime.__main__ import main

if __name__ == "__main__":
    main()
