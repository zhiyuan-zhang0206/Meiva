# Host Agent registry in host.db

`host.json` is the static node bootstrap: node identity, cluster keys, harness executables,
peer endpoints, key files and deploy settings. Machine schedules, subscriptions and the
machine-schedule peer grants also stay in it for now. The running host only reads it, and
`host.db` has exactly one writer, the running host (see
[where Agent Host data lives](../../../../../docs/conventions/data/host-state-placement.md)).
Its keys are the closed set `HOST_BOOTSTRAP_FIELDS`; any other key fails the load with the place
that data lives now. `port` defaults to 18281 and `local_token_file` to the home's
`LOCAL_TOKEN_FILE_NAME` (`base/host/host_bootstrap.py`), so `host.json` names them only when
they differ. The Agent registry lives in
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
(the startup import, which writes only host.db).

## Reading and writing

`read_config(host.json, home=...)` returns the bootstrap plus the registry rows. Until a home
has imported its registry, a full legacy `host.json` (one with `agents`) is the whole
configuration. After the import, registry fields still present in `host.json` are only import
input; the host never removes them. The managed children are read by `prepare_managed_birth` from the `managed` rows and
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
same home while `host.json` still carries the roster. Births made after the import exist only
in host.db (see Rollback below).

## Cutover steps

The cutover and the deployer never write `host.db` (they only read it for the drain and the backup): the old host may still be serving, and `host.db` has one writer.
The registry reaches host.db when the new release starts, through the import above.
`cutover_bootstrap --apply` installs the migrated `host.json`, migrates the token file and
flips `current` in this order. On each host, with the new release staged:

1. Migrate the host-local token file with the staged release's interpreter, from its release
   directory:

   ```bash
   python -m scripts.host_ops.host_deploy host token-file migrate --home ~/.meiva/host
   ```

   If the home was provisioned before the rename, this copies its token file to the current
   `LOCAL_TOKEN_FILE_NAME`, mode `0600`. If `host.json` has a `local_token_file` that names the
   old file, it is pointed at the new one. The step prints paths only, never the token, and
   running it again changes nothing. The old file stays, so a rollback to an older release
   still reads a token. The release reads only the current name, so a home that skips this
   step fails its health check. `cutover_bootstrap --apply` runs this step after it installs
   the migrated `host.json` and before it flips `current`. If it fails, `host.json` is restored
   and nothing is activated (the output is in
   `state/deploy-runs/cutover-<release>.token-file.log`).
2. Activate the release as usual. Its startup import fills host.db from any legacy file the
   home still carries. The deployer's drain and backup read the active Agents from host.db once
   it holds the registry, and from a full legacy `host.json` until then.
3. Once the release is healthy, remove the old token file:

   ```bash
   python -m scripts.host_ops.host_deploy host token-file finalize --home ~/.meiva/host
   ```

   `finalize` refuses while `host.json` still names the old file or the two files differ.

## Moving the roster out of host.json

No tool rewrites `host.json`. A full legacy `host.json` keeps working, because the startup
import is idempotent. To drop its roster keys, the operator first checks that the host has started
on the new release (so `host.db` holds the registry), then edits the file by hand: it keeps the
`HOST_BOOTSTRAP_FIELDS` keys only. A registry field left in a file without `agents`, or any
other key outside the set, fails the boot with the place that data lives.

## Rollback

- **To a release that predates the registry:** activate it as usual. While `host.json` still
  carries the roster, it reads the legacy files, which hold every Agent from before the import.
  Births made since the import exist only in host.db, and no tool renders them back; a
  `host.json` without a roster cannot start such a release.
- **Forward again:** start the new release. The import merges whatever the older release
  wrote into the legacy files, because their digest changed.

host.db is part of the deployer's pre-activation backup (`state/backups/<release_id>/host.db`).
Restoring it also restores the registry.
