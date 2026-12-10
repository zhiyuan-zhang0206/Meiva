# Off-box pg_dump copies after the gateway moved to macbook-air

Date: 2026-12-11. Supersedes the placement in
[2026-12-10-operator-offsite-copy-of-pg-dump](2026-12-10-operator-offsite-copy-of-pg-dump.md).

## Context

On 2026-12-11 00:41 the gateway, and with it the 03:00 logical dump, moved from ubuntu to
macbook-air. The daily copy used to land on macbook-air, which is now the source and cannot be its
own off-box copy.

## Decision

- Daily, the newest finished dump goes from macbook-air to macmini (same LAN), newest 2 kept.
- Weekly, it goes to company-air (office network, relay link, 150 KB/s), newest 1 kept.
- The off-box copy of the passphrase moves from macmini to company-mini, so no machine holds both
  a dump copy and the passphrase. The gateway keeps its own copy because the dump needs it.
- The gateway keeps one local dump (`MEIVA_BACKUP_KEEP=1`): the daily off-box copy covers the
  older days, and the gateway's disk is the scarcest in the cluster.

## Rejected

- **Keep copying to macbook-air.** That machine now holds the source.
- **Leave the passphrase on macmini.** macmini now holds dump copies; one stolen disk would be
  enough to read the data.
- **ubuntu as a target.** Its hardware freezes are why the gateway moved. It may become a third
  copy once it is fixed, never the primary one.
