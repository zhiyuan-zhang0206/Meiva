# Host Agent registry in host.db

`host.json` is the static node bootstrap: node identity, cluster keys, harness executables,
peer endpoints, key files and deploy settings. Machine schedules, subscriptions and the
machine-schedule peer grants also stay in it for now. Only deploy tooling or the operator CLI writes it; the running
host only reads it (see [where Agent Host data lives](../../../../../docs/conventions/data/host-state-placement.md)).
Its keys are the closed set `HOST_BOOTSTRAP_FIELDS`; any other key fails the load with the place
that data lives now. `port` defaults to 18281 and `local_token_file` to the home's
`LOCAL_TOKEN_FILE_NAME` (`base/host/host_bootstrap.py`), so `shrink` omits them when they match. The Agent registry lives in
`state/host.db`, and that database is its single source of truth:

| Table | Holds |
|---|---|
| `host_agent_registry` | One row per Agent this host knows: `configured` local Agents, `managed` children born through the SDK, and remote `route` entries. `entry_json` is the validated entry; `status`, `parent_uuid`, `harness`, `model`, `reasoning_effort`, `workspace_path` and `display_to_user` are projections of it for SQL inspection. `position` keeps the roster order. `host_node` names the node that hosts the Agent: hosts route and write by it ([peer contract](../../../../../base/cluster/docs/peer-contract.md#the-agents-host-host_node)). It is nullable for rollback, and every boot fills the rows that lack it. |
| `host_registry_documents` | The signed registry documents: `membership` and `legacy_aliases`, plus the `registry_import` digest of the legacy files last imported. |
| `host_birth_reservations` | The durable birth reservation of every offline and managed birth, keyed by the receipt digest of its operation key. |
| `host_agent_numbers`, `host_remote_agent_numbers` | Agent numbers (aliases), unchanged; the registry does not copy them. |

The older `host_agents` table is never written. It stays so a release that predates the
registry can still open `host.db`.

The code lives in `invocation/host_runtime/`: [`registry_store.py`](../../invocation/host_runtime/registry_store.py)
(tables and SQL), [`host_registry.py`](../../invocation/host_runtime/registry/host_registry.py) (typed
rows and birth reservations), [`registry_import.py`](../../invocation/host_runtime/registry/registry_import.py)
(the startup import, which writes only host.db) and
[`host_json_ops.py`](../../invocation/host_runtime/registry/host_json_ops.py) (`shrink` and `export`, the
only `host.json` writers).

## Reading and writing

`read_config(host.json, home=...)` returns the bootstrap plus the registry rows. Until a home
has imported its registry, a full legacy `host.json` (one with `agents`) is the whole
configuration. After the import, registry fields still present in `host.json` are only import
input. The managed children are read by `prepare_managed_birth` from the `managed` rows and
checked against their reservations.

The deployer's drain and pre-activation backup (`host_deploy/node_deploy.py`
`read_active_agent_ids`) read the active local Agents from the same registry, and from a full
legacy `host.json` only while the home has not imported. A home with neither fails the deploy
instead of scanning every `agent.db`, which would include retired Agents.

An SDK spawn and the offline `host_runtime.birth` command write one reservation and one registry
row in host.db. Neither rewrites `host.json`, `state/managed-chat-births.json` or
`state/births/`. Every managed reservation still names
`<home>/state/managed-chat-births.json` as its scope, because existing receipts were signed
over that path. The file itself is no longer written.

## Import at startup

Every Agent Host start runs the import under the instance lock, before it reads the
configuration it serves. The import:

1. reads `host.json`, `state/managed-chat-births.json` and `state/births/*.json`. If their
   digest equals the stored `registry_import` digest, it stops.
2. upserts the configured Agents and routes of a full `host.json`, and the managed children of
   the managed-births file. New rows are appended in order. A changed row is refreshed. A UUID
   that changes kind is rejected. No row is deleted.
3. replaces the signed documents, and merges the reservations. A completed reservation wins
   over an uncompleted one. Two different completed reservations are rejected.
4. rebuilds the configuration from host.db in the same transaction. It commits only if every
   legacy entry, document and reservation is reproduced.

The import rewrites no file, so a release that predates the registry still starts on the
same home. Births made after the import exist only in host.db. Use `export` before such a
rollback (see below).

## Cutover steps

On each host, with the new release staged:

1. Import the registry with the staged release's interpreter, from its release directory:

   ```bash
   python -m scripts.host_ops.host_deploy host registry import --home ~/.meiva/host
   ```

   It writes only host.db, so the running release is unaffected. From now on the deployer's
   drain and backup read the active Agents from host.db. `cutover_bootstrap --apply` runs
   this step itself, after it installs the migrated `host.json` and before it flips
   `current`; a failed import restores `host.json` and activates nothing (its output is in
   `state/deploy-runs/cutover-<release>.registry-import.log`).
2. Migrate the host-local token file with the same interpreter:

   ```bash
   python -m scripts.host_ops.host_deploy host token-file migrate --home ~/.meiva/host
   ```

   If the home was provisioned before the rename, this copies its token file to the current
   `LOCAL_TOKEN_FILE_NAME`, mode `0600`. If `host.json` has a `local_token_file` that names the
   old file, it is pointed at the new one. The step prints paths only, never the token, and
   running it again changes nothing. The old file stays, so a rollback to an older release
   still reads a token. The release reads only the current name, so a home that skips this
   step fails its health check. `cutover_bootstrap --apply` runs this step right after the
   import. If it fails, `host.json` is restored and nothing is activated (the output is in
   `state/deploy-runs/cutover-<release>.token-file.log`).
3. Activate the release as usual. Its startup import merges any birth the older release
   recorded in the legacy files after step 1.
4. Once the release is healthy, run `host registry shrink` (below), then remove the old token
   file:

   ```bash
   python -m scripts.host_ops.host_deploy host token-file finalize --home ~/.meiva/host
   ```

   `finalize` refuses while `host.json` still names the old file or the two files differ.

## Shrinking host.json

Once the new release runs healthy on a host, shrink `host.json` from the host home:

```bash
python -m scripts.host_ops.host_deploy host registry shrink --home ~/.meiva/host
```

Run it with the interpreter of the active release. `host registry import` and
`host registry export` take the same flags. The module `host_runtime.registry.host_json_ops` runs the
same command without the deployer. The host does not need to stop: it never reads
`host.json` after startup. `shrink` runs the import first. It copies `host.json`, the managed-births file and `state/births/` into
`state/backups/registry-<time>/`, then writes the bootstrap. It verifies that
`read_config` returns the same configuration, restoring the backup if it does not. Only then
does it remove the managed-births file and `state/births/`. A second `shrink` does nothing.

To change a registry field after the shrink, such as a membership revision, run `export`,
edit the full `host.json`, run `import`, then restart the host so it serves the change.
`shrink` makes the file small again.

## Rollback

- **To a release that predates the registry, before the shrink:** activate it as usual. It
  reads the legacy files, which still hold every Agent from before the import. To keep births
  made since the import, stop the host first and run
  `python -m scripts.host_ops.host_deploy host registry export --home ~/.meiva/host`. `export`
  writes the full `host.json`, the managed-births file and one `state/births/<receipt>.json`
  (mode `0600`) per reservation from host.db. It backs up the replaced `host.json` first.
- **After the shrink:** stop the host, then run `export` as above. Alternatively, copy
  `host.json`, `managed-chat-births.json` and `births/` from the
  `state/backups/registry-<time>/` that `shrink` printed back into the home. That restores the
  roster as of the shrink and drops later births. Then activate the older release.
- **Forward again:** start the new release. The import merges whatever the older release
  wrote into the legacy files, because their digest changed.

host.db is part of the deployer's pre-activation backup (`state/backups/<release_id>/host.db`).
Restoring it also restores the registry.
