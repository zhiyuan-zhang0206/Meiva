# Database capability group grants

The grant matrix in `groups.py` is the single runner authority. Entries use fixed
privilege strings and quoted table identifiers. Gateway receives owner-like DML,
sequence access, routine execution and checkpoint MAINTAIN, without ownership,
DDL, TRUNCATE, REFERENCES or TRIGGER. Audit and telemetry tables are append-only. The usage
ledger is append-only except for one column-scoped gateway grant, `UPDATE (cost_usd, price_snapshot,
price_source)`, which the events-maintenance pass uses to price a row that has no price yet; the
table's `llm_usage_ledger_price_only` trigger refuses every other update, so a priced row is
never rewritten and no other column can change.
Runner grants follow actual direct writers; admission remains with Gateway where
the domain requires it. A writer that touches one column of a table gets a
column-scoped grant rather than the table's whole privilege: the delivery log's
runner may mark `announced_at` and nothing else, and convergence revokes the
table-wide UPDATE a cluster installed before that narrowing.
Projection tables permit SELECT, INSERT and DELETE.
Runner capture of visible assistant replies can append `agent_publications` and
read retry receipts. Updating read state and deleting publications remain gateway operations.
A harness switch applied on the runner closes and opens `agent_harness_epochs` rows next to its `agents_meta` update, so the runner may INSERT and UPDATE that table and never delete from it.
After the record recovery expansion, the runner may insert and update bindings and watermarks.
It may insert source facts and seal receipts and update the digest of a revised
timing fact. It may also stage and acknowledge record refresh intents.
The preparation journal gives the runner SELECT, INSERT, and UPDATE for leased
attempts and hook state. Convergence grants these writes when each expansion's
tables exist. The runtime timeline expansion lets Gateway insert new `agent_runtime_streams` rows at agent birth
and read both the stream and event index, while keeping UPDATE/DELETE on streams and all writes on
events revoked. Gateway has SELECT on the effect table for the runtime invariant
watch. Import proof, alias and effect cursor tables have separate owners. Runner may insert events and advance only the seal and acknowledgement
columns on streams and effect state. The staging group can write unpublished
streams and cannot obtain an activated stream's row lock.

The runner owns the complete `agent_shell_ttls` row lifecycle: it inserts at
persistent-shell creation, updates on renewal, and deletes after a definitive
local close during terminal agent cleanup. That DELETE is table-scoped; the
runner still has no blanket deletion authority.

Gateway and Runner have only SELECT on `schema_migrations`. Convergence revokes
direct table and column grants from their members, and the startup authority
check refuses effective privileges beyond SELECT. The schema owner maintains
the ledger.

Default privileges cover future owner-created objects; rerunning convergence
covers existing objects. Missing matrix tables fail loudly. Group validation
refuses LOGIN, elevated attributes, settings, ownership and foreign memberships;
it never repairs an unknown role into a trusted one. Sequence USAGE permits
BIGSERIAL writes, and the SECURITY DEFINER partition writer creates partitions.
VACUUM needs an autocommit connection and treats any skip warning as failure.
Task-receipt tables require explicit runner grants: their original omission
caused InsufficientPrivilege after they were introduced in October 2026.
