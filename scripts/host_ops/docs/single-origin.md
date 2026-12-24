# Browser entry

The web page has one address: the Next.js web server (`127.0.0.1:8290` by default). It serves
the pages and assets and forwards `/api` to the Agent Host browser port (`127.0.0.1:8280`), which
serves the API, MCP and the Bridge and no web page; an unknown path there is a 404. The web client
only makes same-origin requests. The host deployer gives the Host the web server's loopback
origins; a Host started by hand needs them as `--browser-origin`.

A listener without TLS is the local entry. It asks for no login and serves only requests
sent to this computer's own addresses: `127.0.0.1` or `localhost` at the browser or web server
port, or a configured loopback origin. Every other computer comes in by the public entry
(`host.json` `deploy.public_port`, rendered as `--public-port`), which always asks for one
([the two entries and what each costs](../../../docs/conventions/data/reachability-and-credentials.md#a-browser-on-this-computer-needs-no-login)).

A public entry can use any tunnel or reverse proxy pointed at the public port. Operate the
tunnel, routing rules and TLS outside Meiva. It routes by hostname and needs no list of
paths: the public port does not mount the routes of local programs. It passes `Host`
unchanged and says `X-Forwarded-Proto: https`. Configure each HTTPS web entry in
`host.json` `deploy.host.browser_origins`; the host deployer renders each as
`--browser-origin <origin>` in the Agent Host launch arguments. The host browser session
database and optional TLS certificate/key paths live in the same `deploy.host` block. The
loopback web upstream port is the `host.json` `web_upstream_port` bootstrap field.
