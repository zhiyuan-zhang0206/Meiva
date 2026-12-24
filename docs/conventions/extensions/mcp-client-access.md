# Connecting external MCP clients to the host

The host serves Streamable HTTP at `/mcp`. Connect a client to
`http://<host-address>:<port>/mcp` and configure a Bearer credential. The
endpoint uses the host's unified `<host_home>/meiva.token` (the same bearer
credential used by browser login, CLI, and peer auth). An issuer configured
with `--external-mcp-issuer-url`
also supports OAuth discovery and authorization. A client on another computer has
to come in by the issuer's name: the Host refuses other names, and that name
opens `/mcp` and OAuth only.

Use the client's MCP connection test to initialize the session and call
`tools/list`. The host returns the tool catalog as JSON. A missing or
invalid credential returns HTTP 401. Clients carry the `Mcp-Session-Id`
returned at initialization into subsequent requests.

The [external MCP bridge](../../../meiva_meta_harness/agent_host/invocation/host_runtime/interactions/external_mcp_bridge.py)
builds the router from the host's launch configuration and registered
capabilities. See [Reachability and credentials](../data/reachability-and-credentials.md)
for the token file and host access contract.
