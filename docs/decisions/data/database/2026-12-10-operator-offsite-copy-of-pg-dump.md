# The production dump is copied to other cluster machines by an operator schedule

## Context

[No off-site backup](2026-11-12-no-offsite-postgres-backup.md) left every Postgres backup
on the gateway host's own disk and made any copy elsewhere an operator's act. From
2026-12-09 the gateway host (ubuntu) began hard-freezing several times a day with no
trace left behind, a hardware fault not yet located. A failing disk would then lose the
database and all seven daily dumps together, and the dump's decryption passphrase lived
only on that same disk.

## Decision

The operator (#1818) keeps copies of the encrypted daily dump on other machines of the
cluster's own network, with schedules it owns, not with Meiva code:

- daily, the newest finished dump to macbook-air (same LAN as the gateway), newest 2 kept;
- weekly, to company-air (office network), newest 1 kept;
- each copy is mode 0600, proved by sha256 on both ends, and moved at the lowest IO priority;
- the passphrase is copied once to macmini under `~/.meiva/private/` (0600), a different
  machine from every dump copy, so no single machine other than the gateway holds both.

The first copy was proved restorable by decrypting it and listing it with `pg_restore --list`.
Agent workspaces are not copied.

## Alternatives rejected

- **Restore the OSS publish leg or WAL-G.** Reverses the 11-12 ruling and brings back a
  credentialed cloud surface; copies inside the cluster's machines cover the disk-loss risk.
- **Put the copies on macmini.** Its link to the gateway runs at about 1 MB/s and it holds
  the passphrase, so the copy and the key would share a machine.
- **Only company-air.** Reachable only through a relay at about 0.5 MB/s, too slow for a
  daily 9 GB copy.

## Consequences

- Meiva code is unchanged; losing the schedules silently stops the copies, and a failure
  run messages the owning agent.
- The recovery point is still the last daily dump.
- A dump copy alone is useless without macmini, and macmini alone holds no data.

Superseded on 2026-12-11 by [2026-12-11-offsite-copy-after-gateway-move](2026-12-11-offsite-copy-after-gateway-move.md), after the gateway moved to macbook-air.
