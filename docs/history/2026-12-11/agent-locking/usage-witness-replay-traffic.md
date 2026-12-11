# Usage witness replay traffic on the office runner

The gateway linked a company-air agent-host socket with over 300 KB pending
outbound data to repeated PostgreSQL `ClientRead` waits in the usage witness
reader. Three pending Codex receipts repeatedly sent 338–400 KB of adapted
witness keys. Each original turn lacked its terminal row, and the subsequent
record contained proof that the session had opened another turn. All original
bytes in the returned windows had matching evidence.

Usage recovery now selects witnesses by binding and byte interval. The exact
row key, position and digest still determine proof. Proven successor openings
resolve the orphaned Codex receipts as missing evidence, since the partial
samples do not prove complete billing. This removes the array from the Codex
and Claude read and ends the repeated treatment of those receipts as waiting.
Read-only replay of the three original windows measured binds of 45–47 bytes.

Review reproduced false missing outcomes for a child opening and for a
byte-for-byte replay of an older root opening. A successor must now be a
root according to the record attribution and occupy its canonical identity's
first sealed coordinates. The proof uses the witnesses already present in
the range response. Absent attribution or an unproved identity leaves usage
eligible for recovery.

A concurrent forward index bounds the database side of the interval lookup.
Production had 636,017 fact rows and a 168.58 MiB heap before the change. An
isolated forward apply on 636,017 synthetic facts built the index in 0.214
seconds on warm storage and used an Index Scan for a small interval. The
production build also waits for conflicting locks and old snapshots, which
the isolated measurement excludes.
