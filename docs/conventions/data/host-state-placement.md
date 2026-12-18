# Where Agent Host data lives

Every piece of Agent Host data belongs to one of two places:

- **SQLite (`state/host.db` or `state/agents/<uuid>/agent.db`)** holds data the running host
  writes. That covers anything that grows with use, anything that must commit in one
  transaction with other state, and anything that is queried. The Agent registry, aliases,
  birth reservations and signed membership belong here. The running host is the only writer of
  both databases; other processes ask it through its capability service.
- **`host.json`** is the static node bootstrap. Only deploy tooling or the operator CLI writes
  it, and the host reads it at startup. It holds only:
  - what must be known before the database opens;
  - what deploy tooling reads while the host is down;
  - what an older release must read on rollback without a migration.

`host.json` is a closed schema: `HOST_BOOTSTRAP_FIELDS` in
`services/agent_runner/agent_host/invocation/host_runtime/host_json.py`. Loading a file with any
other key fails, and the error names the key and where that data lives now. A field with a
convention (`port`, `local_token_file`; see `base/host/host_bootstrap.py`) appears only when a
host differs from it.

Credentials are a third kind: files in `<host home>/credentials/`, by convention and not
referenced from `host.json`. Only the host reads them, once at start; see
[host credentials](../../decisions/runtime/hosts/2026-12-18-credential-files.md) and the
[runbook](../runbook.md#host-credential-files).

A new field goes into SQLite unless it meets one of the three bootstrap reasons above. See
[the host.db Agent registry](../../../services/agent_runner/agent_host/lifecycle/docs/host-registry.md)
for the startup import, moving the roster out of `host.json` and rollback.
