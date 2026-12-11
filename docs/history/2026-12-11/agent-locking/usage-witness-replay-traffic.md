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
