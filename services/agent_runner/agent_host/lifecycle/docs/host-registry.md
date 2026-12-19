# Host Agent registry in host.db

`host.json` is the static node bootstrap: node identity, cluster, harness executables,
peer endpoints and token paths, and deploy settings. The running host only reads it, and
`host.db` has exactly one writer, the running host (see
[where Agent Host data lives](../../../../../docs/conventions/data/host-state-placement.md)).
Its keys are the closed set `HOST_BOOTSTRAP_FIELDS`; any other key fails the load, including
the Agent registry keys (`agents`, `routes`, `agent_numbering`, `legacy_aliases`). There is no
full-host.json shape. `port` defaults to 18281 and `local_token_file` to the home's
`LOCAL_TOKEN_FILE_NAME` (`base/host/host_bootstrap.py`), so `host.json` names them only when
they differ.

The Agent registry lives in `state/host.db`, and that database is its single source of truth:

| Table | Holds |
|---|---|
| `host_agent_registry` | One row per Agent this host knows: `configured` local Agents, `managed` children born through the SDK, and remote `route` entries. `entry_json` is the validated entry; `status`, `parent_uuid`, `harness`, `model`, `reasoning_effort`, `workspace_path` and `display_to_user` are projections of it for SQL inspection. `position` keeps the roster order. `host_node` names the node that hosts the Agent: hosts route and write by it ([peer contract](../../../../../base/cluster/docs/peer-contract.md#the-agents-host-host_node)). |
| `host_registry_documents` | The registry documents: `agent_numbering` (`{source_sha256, frozen_maximum, slots}`), the unsigned `legacy_aliases` table (a plain JSON list of `{alias, agent}` entries), and the internal `registry_import` marker. Existing hosts carry the digest of the `host.json` roster imported before that shape was retired; a fresh home records the digest of its `host.json` at seed time. The marker's presence says the registry is seeded. |
| `host_birth_reservations` | The durable birth reservation of every offline and managed birth, keyed by the receipt digest of its operation key. |
| `host_agent_numbers`, `host_remote_agent_numbers` | Agent numbers (aliases), unchanged; the registry does not copy them. |

The code lives in `invocation/host_runtime/`: [`registry_store.py`](../../invocation/host_runtime/registry_store.py)
(tables and SQL), [`host_registry.py`](../../invocation/host_runtime/registry/host_registry.py) (typed
rows, birth reservations and seeding), and [`seed.py`](../../invocation/host_runtime/registry/seed.py)
(the fresh-node registry seed command).

## Reading and writing

`read_config(host.json, home=...)` reads the strict, closed `host.json` node bootstrap through
`NodeConfig` and composes it with the seeded registry rows into `HostConfig`. A home whose
`host.db` has no seeded registry fails the load; there is no fallback to a full `host.json`.
The managed children are read by `prepare_managed_birth` from the `managed` rows and checked
against their reservations.

`read_bootstrap_config(host.json, home=...)` reads only the node bootstrap, as deployment
tooling does. The deployer's drain (`host_deploy/node_deploy.py` `read_active_agent_ids`) reads
the active local Agents from the same host.db registry; a home without a seeded registry fails
the deploy instead of scanning every `agent.db`, which would include retired Agents.

An SDK spawn and the offline `host_runtime.birth` command write one reservation and one registry
row in host.db. Neither rewrites `host.json`. Every managed reservation still names
`<home>/state/managed-chat-births.json` as its scope, because existing receipts were pinned
over that path. No file exists at that path.

## Fresh node enrollment

A fresh node has a closed `host.json` bootstrap and a seeded `state/host.db` registry; the host
start does not import a roster from a file. With the host stopped:

- To seed an empty registry, run the seed command from the selected checkout:

  ```bash
  MEIVA_HOME="$NODE_HOME" uv run --frozen --no-sync python \
    -m services.agent_runner.agent_host.invocation.host_runtime.registry.seed \
    --home "$NODE_HOME" --config "$NODE_HOME/host.json"
  ```

  It validates the bootstrap, creates the registry tables and marker, and writes only
  `state/host.db`. Pass `--seed <file>` with a JSON object of initial `agents`, `routes`,
  `agent_numbering` and `legacy_aliases` to seed a fresh node with its first roster. A second
  seed fails fast because the registry already exists.
- To enroll the first Agent, run the offline birth command in
  [creating a new local Agent](host-local.md#creating-a-new-local-agent) instead. It seeds the
  registry when it is absent, then records the new Agent's row and reservation.

Existing hosts already carry their imported registry and `registry_import` marker; no import
runs at host start. `host.json` registry keys are dropped by the operator's one final migration
before this release starts.

## Conversation lineage

The live web roster follows birth edges through agents absent from its rows.
An ingress asks peers for the specific missing UUIDs, then returns each row's
closest roster ancestor in the existing `parent` field. The peer roster
contract still carries direct birth edges. A peer without the lineage endpoint
continues to supply its existing roster and direct edges.

The optional `archived_agent_parents` registry document holds original
child-to-parent UUID pairs from the frozen legacy directory for agents omitted
from the registry import. Restore only edges missing from the configured and
managed registry, resolving numeric references with the legacy Agent alias
table. One peer can hold the document. Its host reads the document at startup
and answers lineage lookups for those UUIDs. Older releases load the same
database using their explicit list of registry document names.

## Cutover steps

On each host, with the release staged:

1. Migrate the host-local token file with the staged release's interpreter, from its release
   directory:

   ```bash
   python -m scripts.host_ops.host_deploy host token-file migrate --home ~/.meiva/host
   ```

   If the home was provisioned before the rename, this copies its token file to the current
   `LOCAL_TOKEN_FILE_NAME`, mode `0600`. If `host.json` has a `local_token_file` that names the
   old file, it is pointed at the new one. The step prints paths only, never the token, and
   running it again changes nothing. The old file stays, so an older release put back by hand
   still reads a token. The release reads only the current name, so a home that skips this
   step fails its health check.
2. Activate the release as usual. The host reads the closed node bootstrap and the seeded
   host.db registry.
3. Once the release is healthy, remove the old token file:

   ```bash
   python -m scripts.host_ops.host_deploy host token-file finalize --home ~/.meiva/host
   ```

   `finalize` refuses while `host.json` still names the old file or the two files differ.
