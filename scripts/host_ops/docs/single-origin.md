# Single-origin browser entry

The Agent Host browser port (`127.0.0.1:8280` by default) serves the API and MCP and forwards
web page requests to the loopback Next.js listener via `--web-upstream-port`.
Set `deploy.single_origin` in the host's `host.json` to build the web client for same-origin requests.

A public entry can use any tunnel or reverse proxy pointed at the browser port. Operate the
tunnel, routing rules and TLS outside Meiva. Configure each HTTPS web entry with
`--browser-origin <origin>` in the Agent Host launch arguments to allow browser sign-in.
