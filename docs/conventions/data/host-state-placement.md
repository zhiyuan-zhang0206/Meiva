# Where Agent Host data lives

Every piece of Agent Host data belongs to one of two places:

- **SQLite (`state/host.db` or `state/agents/<uuid>/agent.db`)** holds data the running host
  writes. That covers anything that grows with use, anything that must commit in one
  transaction with other state, and anything that is queried. The Agent registry, aliases
  and registry documents belong here. The running host is the only writer of
  both databases; other processes ask it through its capability service. A repair by hand stops
  the host first, or restarts it afterwards: a running host does not look for rows it did not
  write, so an input added behind it stays undelivered.
- **`host.json`** is the static node bootstrap. Only deploy tooling or the user CLI writes
  it, and the host reads it at startup. It holds only:
  - what must be known before the database opens, such as `write_pool_max_connections`, the number
    of `agent.db` files the host keeps open for writing (1 to 2048, default 256);
  - what the operator allows the host to use of this machine: `harness_keep_open`, how many
    sessions of each harness stay open past the 30-minute idle limit, for example
    `{"antigravity": 5}` (integers from 0; a harness not named keeps 0;
    [what it does](../../../base/lm/harness/docs/background-work.md#when-a-cli-process-is-closed));
  - what deploy tooling reads while the host is down;
  - what an older release must read when the user returns to it by hand, without a migration.

`host.json` is a closed schema: `HOST_BOOTSTRAP_FIELDS` in
`mmhr/agent_host/invocation/host_runtime/host_json.py`. Loading a file with any
other key fails, and the error names the key and where that data lives now. `port` appears
only when a host differs from `DEFAULT_HOST_PORT` (`mmhr/host/host_bootstrap.py`).
All Class-1 operator, browser, CLI, peer, and shared-service bearer auth uses `<host_home>/meiva.token`. `credentials_file` names the 0600 host credentials file, relative to the
host home; the host reads it once at boot (`base/host/env/credentials.py`).

A new field goes into SQLite unless it meets one of the bootstrap reasons above. The
Agent registry is never a `host.json` field; a fresh node seeds `state/host.db` with the
registry seed or offline birth command, and an existing home keeps its seeded registry. See
[the host.db Agent registry](../../../mmhr/agent_host/lifecycle/docs/host-registry.md).
