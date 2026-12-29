# Initial PTY command provenance

Opt-in allocation metadata, compatibility and owner lifetime.

## Initial command provenance

A `list` request with `include_initial_command=true` adds the allocation's
immutable `initial_command` to each live session. The service captures it before
publishing the new session or submitting the command. A duplicate `new` cannot
replace it. Default list responses retain the legacy wire shape; new clients
accept an older response without the field as unknown provenance. The flag is
a boolean boundary (invalid values are refused).

This metadata belongs to the live PTY owner and is not a durable business-operation receipt or a lock. A PTY service restart
loses shell sessions; it does not re-adopt their command state.
