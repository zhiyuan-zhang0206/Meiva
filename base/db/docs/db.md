# Database access

`base/db/` owns shared database connections, transaction access and database process identity.
Its component nodes describe the current contracts and implementation.

## Documented components

- [Process database gate](code-version-gate.md) — Process database gate.

## Direct (admin-plane) dials

The URL a `direct=True` dial uses is derived from the home's cluster record (the root hands the resolver the home it runs under), which sits above
this layer. A composition root therefore hands its `Database` a resolver from
`base/cluster/dataplane/direct_url.py`:

```python
resolver = ClusterDirectUrl(machine.host, home=home)
database = Database(config, gate=gate, direct_url=resolver)
```

The resolver returns a `DirectResolution`: the URL to dial together with `is_direct` and, when
it could not resolve, a `reason` naming the URL's host:port and the record's port.

A dial that needs a real backend asks for one, and is refused rather than silently pooled:
`connect(direct=True)` and `Database.direct_url()` raise `DirectUnavailableError`, worded once in
`connections.require_direct`. The callers that must have one are the session advisory lock, a
`pg_dump` (one snapshot across many statements), `VACUUM`/`REINDEX`, and provisioning DDL. An
ordinary connection never asks the resolver at all, so an agent-runner that only reaches the
pooler keeps dialing its access URL. A caller that renders the cluster's address instead of
dialing it — the Grafana datasource host:port — takes `Database.direct_resolution().url` as the
best answer available. A host that cannot classify a URL refuses exactly when the work truly
needs the real backend; a read-only verification (the checkpoint schema check) dials the
ordinary access URL.

The resolver owns one dependency, the lazy local-host reader; `DbConfig` remains the database
connection slice. Resolution reads that reader only when pooling is on and the URL's host is not
loopback, to tell this box's URL from a foreign one. Placeholder, unparseable, portless (a Unix
socket) URLs and every URL while pooling is off are direct without reading it, and no
resolution reads the cluster record for those shapes. A handle built without a resolver refuses
a direct dial.

Agent identity and inbox operations live in the agent layer. See [Agent inbox](../../agents/inbox/README.md).

The synchronous `check_connections` flag enables the driver liveness check for direct pools.
Pools using the cluster access URL always restore the session on checkout.

`retryable_connection_error` recognizes a transport drop, a restore deadline, or a
PostgreSQL connection exception (SQLSTATE class 08). Connection acquisition and
read replay own their retry budgets. A write may replay only when its business
operation can reconcile an ambiguous commit using a stable receipt.

Test admission and dial-fixture evidence: [Test database admission](test-database-safety.md).

## Transactions on a pool

`write_transaction(pool)` takes a `ConnectionSource`: anything that lends one connection for a
`with` block and commits when the block ends normally. `psycopg_pool.ConnectionPool` is one.
`base/db/tests/lost_ack.py` holds the other, `LostAckPool`, whose n-th lending commits for real
and then raises; it produces the one fault a database cannot be asked for (durable work, lost
acknowledgement), so a function that takes its pool as an argument is tested without a patch.

The async twin is `AsyncConnectionSource` (anything that lends one connection for an `async with`
block; `AsyncConnectionPool` is one). A borrow that has to wait is built with the real pool: occupy
its connections and start the borrower. The one fault a real pool cannot be asked for is a lost
cancellation, which `base/db/tests/swallowed_cancel.py` holds as `CancelSwallowingPool`: its first
borrow waits until released and absorbs the first cancellation of that wait, and the interrupt
watcher's tests drive it instead of subclassing a pool.

## Work through a transaction pooler

A pool borrow checks connectivity, restores the backend it was lent for that check,
and enforces the cluster minimum code version. Transaction pooling may assign a
separate backend to the next transaction. A configured pooler access connection
therefore sets `search_path` to the database role's configured default and re-applies
the normal statement ceiling inside each work transaction. Caller transaction
settings such as `REPEATABLE READ`, `READ ONLY`, and a shorter local timeout can
still follow the baseline. Direct administrative dials retain their existing
connection-level policy.

The default cursor uses libpq pipeline support to apply the settings and run an
ordinary autocommit statement before the same synchronization. The connection
holds psycopg's wire lock through Sync so concurrent cursors keep their own work
and results. PostgreSQL still owns the transaction boundary. A standalone statement is committed and an explicit
`BEGIN`, including transaction modes, stays open until its caller ends it. An open
transaction or caller-owned pipeline keeps its boundaries. Code that sends a
compound SQL script with a raw client cursor includes `PG_WORK_TRANSACTION_SQL`
inside its explicit work transaction. Maintenance commands that require an
autonomous session use the direct dial.

Cancellation during pooled wire I/O drops the connection before cleanup can
write to it. A client deadline also ends a wait if the backend cannot respond
to a statement timeout. A lost commit acknowledgement leaves the write outcome
ambiguous, so retrying a write still requires the caller's idempotency contract.

## Typed rows

A cursor built with the default row factory hands back `tuple[Any, ...]`, so every column read by
position (`row[7]`) is untyped and a renamed column moves silently. A query whose result code
reads is run on `conn.cursor(row_factory=class_row(RowCls))`, where `RowCls` is a frozen dataclass
declared next to the query with one field per selected column, named as the column (`SELECT ... AS
name` where the column is computed). `cur.fetchone()` then returns `RowCls | None`, `fetchall()`
returns `list[RowCls]`, and `fetch_one(cur, context)` returns `RowCls` or raises when the query
returned no row. `fetch_one` takes the cursor's row type through, so a plain cursor still returns a
tuple. A column psycopg adapts to a Python type (`int`, `str`, `datetime`, `Decimal`, `list[int]`
for an array) is declared with that type; a `jsonb` column is declared `object` and narrowed where
it is read. `dict_row` is not a typed alternative: its values are `Any`.

`base/db/rows.py` is the shorthand for the common shape: `query_one(conn, RowCls, sql, params)`
opens the cursor, runs the statement and returns `RowCls | None`; `query_all` returns
`list[RowCls]`; `count_one(conn, sql, params)` runs a `SELECT count(*) AS n` statement and returns
the `int`, raising when an aggregate returns no row. Gateway, CLI and services read through them
instead of keeping a copy.
