# Native test resource isolation

Each requested native resource has one session owner per pytest process;
xdist workers own separate sessions. Function fixtures install its URL in
settings and in the private `.env`, then restore both. The process environment
keeps the unreachable sentinel: a boot built inside a test, or a child process
it starts, is handed `data_plane_environment()` (`base/config/tests/configuration`)
instead, so the URL reaches exactly the readers the test names. Unrelated tests
keep the sentinels and driver refusal.
Static processes refuse native resource requests but retain session safety
hooks. Entry image resolution occurs before tests can replace subprocess
behavior. Gateway clients receive only the test secret; authentication tests
explicitly remove it. The first bootstrap also drops inherited native agent IDs
and external harness handles before project imports. Tests that exercise attachment
inject their own isolated registration/launch markers after bootstrap; the suite
never borrows the launching agent's identity.

The session-start guard refuses a non-test database before fixtures or tests can
run. The full-run guard resolves positional arguments against the invocation
directory as well as the repository and recognizes options that consume values.
The cleanup table list is AST-audited against schema tables: non-FK derived rows,
including timeline projections, must be listed. The optional list covers
backend-created tables such as `memory_embeddings`. Cleanup truncates those
public tables whenever they exist, including when a test creates one after
session provisioning. The audit covers both lists and owns the singleton and
infrastructure exemptions. `cluster_defaults_unset` snapshots and restores
the seeded default instead of truncating it.

Before database cleanup, the telemetry barrier drains both its queued and held
batch. Quiescing reads each sink through `loaded_attribute`: `sys.modules.get`
returns a module another thread may still be executing, whose attributes are not
there yet, and a module that has not finished importing has created no sink to
close (task #5860). TRUNCATE keeps sequences advancing: a late writer then targets a dead ID,
not the next test's reused ID. Conflicting relation locks can require a bounded
deadlock retry. The test database owner disables append-only triggers only for
that cleanup transaction. Redis consumers flush only their admitted instance.

Session end detects new or modified OS jobs but never removes them: a concurrent
operator action might own the job. It also fails on excessive in-process memory;
macOS uses physical-footprint peak because compression hides anonymous memory
from RSS, falling back to ru_maxrss when its output lacks the gauge. The fixed
footprint command uses the owned bounded-process helper. Linux uses peak RSS.
Child Postgres/Redis memory is outside this gauge. These failure diagnostics go
to stderr. Finally the temporary home is removed; native fixture owners already
tear down their own processes and data directories.

Driver refusal batches all boundaries through one static scan of the currently
loaded modules. Same-name aliases match by object identity, including shared
callables and repeated targets; each new refusal window scans again for late
imports. The scan reads module dictionaries without invoking PEP 562 attributes.
Resource admission still restores each driver descriptor in its own function
fixture window, and teardown restores the prior refusal before the outer guard.

Sync and async connection fixtures share these guards. Async pools use
check_connection and autocommit, and inbound listeners own a dedicated
reconnecting subscription that closes on teardown. Tests needing a particular
agent channel construct that listener explicitly.

Daemon cleanup checks distinguish invocation-owned sessions from other tagged
clients in the same test database. A unique gate identifies the tested handle;
a separate baseline-relative global guard rejects newly surviving sessions even
outside that gate. Baseline PID/backend-start anchors remain in diagnostics so
an earlier client's lifetime is not attributed to the daemon being stopped.
Pool.closed alone is insufficient while a synchronous worker holds a borrow.

Daemon probes report server-side owned state and async task status. When the
existing daemon seam does not expose its pool or Python workers, diagnostics mark
those objects unavailable; they do not infer borrow release from pool.closed.

The activity probe does not retrieve SQL statement text. Every query field is a
fixed unknown/omitted marker, including incomplete or unrecognized statements;
server state and wait metadata provide diagnostics without a partial SQL lexer.
