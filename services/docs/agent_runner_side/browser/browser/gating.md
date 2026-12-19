# Browser Service Gating

## Browser

`browser` runs where its launchd unit is installed and requires `browser_incapability()`
(display, Chrome, and npx) to pass. The converge browser step calls the same `browser_incapability()`
with the configured `MEIVA_CHROME_BINARY` from its read config.

On macOS, these static prongs are necessary but not sufficient at daemon launch.
`services/desktop/browser/macos_readiness.py` additionally waits for the current service
account to be the console GUI user, to have a `launchctl gui/<uid>` namespace,
and for its login Keychain to answer a read-only readiness query. The browser
session stays alive while waiting, retries every five seconds and logs
**DEGRADED** instead of exiting into a launchd respawn loop. Launchd, and
host_deploy on a release reload, restarts the `browser` unit when the daemon
exits non-zero. This runtime gate never unlocks the Keychain or changes Chrome
profile data.

## Browser MCP

The in-unit `browser-mcp` child of `browser` requires the same browser prongs
(`browser_incapability()`). The `chrome` MCP entry declares `requires: {display}`.
