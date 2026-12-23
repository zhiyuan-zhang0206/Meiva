# macOS Firewall Manifest

## Manifest and reconciliation

`meiva_meta_harness/host/system/macos_firewall.py` owns the declarative macOS Application Firewall
allow-list manifest. Each entry carries stable identity, purpose, machine scope,
and globbed paths so versioned Python, Postgres, Homebrew, browser, and
observability binaries are resolved after upgrades. Redis is absent by design:
it is loopback-only and its off-box relay uses Apple's system Python.

The audit reads membership from `--listapps`, never `--getappblocked`: the latter
reports "permitted" for a path with no rule and cannot detect a missing entry.
The status renderer joins the manifest to that audit and reports every pattern,
resolved path, and Allow/Block/Missing state.

Reconciliation prunes stale rules, then adds and unblocks managed rules.
Mutations can exit 0 without elevation while the
daemon silently persists nothing for an add whose bundle identifier already has
a rule (every uv interpreter shares identifier `-`), so every add is verified
by re-reading `--listapps` and only confirmed rules are reported; failed
mutations are retried with bounded, non-interactive `sudo -n`; if that also
fails, the reconciler reports the exact manual command (or points at the popup,
for identifier-colliding families) instead of blocking unattended startup.
`meiva firewall status` / `sync` run the audit and reconciler on demand from
`meiva_meta_harness/cli/commands/firewall/firewall.py` — see
[CLI Command Modules](../../../../meiva_meta_harness/cli/commands/docs/commands.md).


Parent: [session backend](session-backend.md).
