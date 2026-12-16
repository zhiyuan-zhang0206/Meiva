# MetaHarness Node HTTP gateway

The gateway is the browser-facing listener of a MetaHarness node. It validates
browser sessions locally and relays owner operations to the node's agent host.
It runs inside the agent host process: the host starts it when given
`--browser-port` (see [the host entry point](../../services/agent_runner/agent_host/invocation/host_runtime/__main__.py)),
and [the browser listener](../../services/agent_runner/browser_http/server.py)
serves the routes that [the browser app](../../services/agent_runner/browser_http/app.py)
defines.
