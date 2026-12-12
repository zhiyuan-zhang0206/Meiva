# Single-round runner composition

Each due fire starts a gated process for one `run.py` payload. The parent records
process custody before releasing the launch gate. The runner executes the script
with `sys.argv` containing only its script path, so ordinary `argparse` scripts
receive the same inputs as a direct Python invocation. It restores the entry argv
when execution ends, including script exceptions.

Tests use real child processes for successful execution, timeout, restart recovery,
and process-group cleanup. Process-control ports supply denied-signal faults.
Durable run rows enforce single flight; recurring schedules advance only after a
run has settled.

## Owner-local schedules

The [owner-local runner](../owner_local.py) reads declarative definitions and
launch cursors from each Agent's SQLite database. Agent-owned definitions can
move with the Agent. Machine-owned schedules keep their own placement.

An opted-in Agent requires approval of each schedule ID and script digest.
The approved Python script runs through the fixed single-round runner with
configuration fetch disabled. The runner executes local work while the old
gateway is unreachable. Explicit remote operations in the payload still depend
on their services. A declared secret requires the local resolver to supply it
before the occurrence is claimed.

The owner commits the schedule ID and nominal fire before releasing the child
gate. A successful child outcome settles the claim, after which the definition
advances to its next fire. A retry can advance a cursor still pointing to a
completed occurrence. Existing claims and uncertain outcomes remain available
for reconciliation and prevent another launch of that occurrence after a
daemon restart or transfer. A freeze admits no fresh occurrence and leaves the
old owner able to settle a child admitted by that ownership generation.
