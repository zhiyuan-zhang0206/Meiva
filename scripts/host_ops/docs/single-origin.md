# Browser entry

The web page has one address: the Next.js web server (`127.0.0.1:8290` by default). It serves
the pages and assets and forwards `/api` to the Agent Host browser port (`127.0.0.1:8280`), which
serves the API, MCP and the Bridge and no web page; an unknown path there is a 404. The web client
only makes same-origin requests. The host deployer gives the Host the web server's loopback
origins; a Host started by hand needs them as `--browser-origin`.

A request from this computer to this computer's own address needs no login. Every other name must be
configured, and signs in
([who has to sign in](../../../docs/conventions/data/reachability-and-credentials.md#a-browser-on-this-computer-needs-no-login)).

For other computers, point a tunnel or reverse proxy at the web server. Operate the tunnel, routing
rules and TLS outside Meiva. It routes by hostname, passes `Host` unchanged and says
`X-Forwarded-Proto: https`; it needs no list of paths. Configure each HTTPS web origin in
`host.json` `deploy.host.browser_origins`; the host deployer renders each as
`--browser-origin <origin>` in the Agent Host launch arguments. The host browser session
database and optional TLS certificate/key paths live in the same `deploy.host` block.
