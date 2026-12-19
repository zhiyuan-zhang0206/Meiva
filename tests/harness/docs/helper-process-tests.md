# Helper process contract tests

### Helper spawn server

The tests drive `PermissionsHelperClient` over a real temporary Unix domain socket
server speaking the helper's JSON-line protocol. Spawn requests and refusal
responses exercise the production client wire contract directly without
subclassing `PermissionsHelperClient`.

### Helper record and identity

The helper's durable child table owns cross-restart spawn idempotency; durable
session records keep the local session registry and check the same identity.
A record's identity is its PID plus its exact start time (Linux start ticks, or
the stable kernel create time on macOS); a process with a different start time
is a recycled PID, not the session. The record stores the create time the
helper reported for the spawn, so helper-proc resolution and the helper's own
adopted-child table agree.

The helper owns `$MEIVA_HOME/run/<socket>.children.json` (mode 0600): one table
of name -> PID + kernel start time beside its socket. A restarted helper adopts
only entries whose live process still has the same PID and start time; `spawn`
then reuses the adopted child instead of duplicating it, and `session_has`,
`session_list` and `signal` see the same table. A recycled PID is dropped and
never signalled. An unreadable, malformed or invalid table is logged, renamed to
`<socket>.children.json.corrupt`, and replaced by an empty table so the helper
still starts and serves. `spawn` reports success only after the table was
durably written; persist failures return an error while retaining the in-memory
child for a same-helper retry. Process-table reads are injected into the backend
so the adoption logic is tested with exact, recycled, dead and unreadable
observations without patching production.

### Helper ancestor chain

The former direct-parent assumption mistook `unit -> root -> helper` for an
orphan and terminated the unit during boot. The tests preserve that geometry.

### Helper probe executable

The `S603` exception belongs only to this fixed test executable. It does not
admit operator-supplied executable text, and the call retains its 60-second bound.
