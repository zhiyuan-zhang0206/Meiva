# Usage witness replay traffic on the office runner

The gateway linked a company-air agent-host socket with over 300 KB pending
outbound data to repeated PostgreSQL `ClientRead` waits in the usage witness
reader. Three pending Codex receipts repeatedly sent 338–400 KB of adapted
witness keys. Each original turn lacked its terminal row and remained pending.

Usage recovery now selects witnesses by binding and byte interval. The exact
row key, position and digest still determine proof. The Codex and Claude Code
queries send the interval bounds and witness key prefixes. Read-only replay
of the three original windows measured binds of 45–47 bytes.
The receipts stay pending under the existing settlement rules.

A concurrent forward index bounds the database side of the interval lookup.
Production had 636,017 fact rows and a 168.58 MiB heap before the change. An
isolated forward apply on 636,017 synthetic facts built the index in 0.214
seconds on warm storage and used an Index Scan for a small interval. The
production build also waits for conflicting locks and old snapshots, which
the isolated measurement excludes.
