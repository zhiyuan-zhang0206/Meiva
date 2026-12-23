# Single-origin browser entry

The Agent Host browser port (`127.0.0.1:8280` by default) serves the API and MCP and forwards
web page requests to the loopback Next.js listener via `--web-upstream-port`.
The web client only makes same-origin requests.

A listener without TLS admits sign-in from its own local addresses, `http://127.0.0.1:<port>` and
`http://localhost:<port>`, with the port it listens on. Every other browser origin has to be
configured.

A public entry can use any tunnel or reverse proxy pointed at the browser port. Operate the
tunnel, routing rules and TLS outside Meiva. Configure each HTTPS web entry in
`host.json` `deploy.host.browser_origins`; the host deployer renders each as
`--browser-origin <origin>` in the Agent Host launch arguments. The host browser session
database and optional TLS certificate/key paths live in the same `deploy.host` block. The
loopback web upstream port is the `host.json` `web_upstream_port` bootstrap field.
