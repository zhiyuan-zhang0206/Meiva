# Host Agent registry in host.db

`host.json` is the static node bootstrap: node identity, cluster, harness executables,
peer endpoints, and deploy settings. The running host only reads it, and
`host.db` has exactly one writer, the running host (see
[where Agent Host data lives](../../../../docs/conventions/data/host-state-placement.md)).
Its keys are the closed set `HOST_BOOTSTRAP_FIELDS`; any other key fails the load, including
the Agent registry key `agents`. There is no
full-host.json shape. `port` defaults to 18281, so `host.json` names it only when it differs.
All Class-1 operator, browser, CLI, peer, and shared-service bearer auth uses `<host_home>/meiva.token`.

The Agent registry lives in `state/host.db`, and that database is its single source of truth:

| Table | Holds |
|---|---|
| `host_agent_registry` | One row per Agent on this host, and no row for any other. `runner` says who runs its turns: `host` (this host runs the harness), `bridge` (the user's own Claude Code, Codex or Antigravity session, attached through the Bridge) or `cloud` (a cloud client, attached through the remote MCP endpoint). `entry_json` is the rest of the validated entry, with the Agent's `parent` (the UUID of the caller that created it), its birth `label` and `display_to_user`; `position` keeps the roster order. A directory under `state/agents/` with no row is unused: the host does not open, migrate or remove it. |
| `host_registry_documents` | The internal `registry_import` marker, whose presence says the registry is seeded and which records the digest of the `host.json` (or the once imported roster) it was seeded from; and one `move:<transfer_id>` per [move](../../moving/docs/moving.md) this Host was the target of, `accepted` or `given-up`, written once. |
| `fleet_aliases` | This host's table of [fleet aliases](#fleet-aliases): `(agent_uuid, alias)`, unique in both directions, plus `claim` and `claimed_at` while an entry is only reserved. The registry does not copy them. |

A Meiva Harness entry's `meiva_harness.thread_id` is present only for an Agent born with a
number-keyed checkpoint thread. An Agent without it keys its thread by its UUID.

`host.db`'s schema owner is `mmhr/storage/schemas/host.py`; `ensure_host_db` in
[`migrate.py`](../../invocation/host_runtime/host_db/migrate.py) installs its target schema
and version once, and every host.db open verifies that version. The registry code lives in
`invocation/host_runtime/`: [`registry_store.py`](../../invocation/host_runtime/registry_store.py)
(row SQL), [`host_registry.py`](../../invocation/host_runtime/registry/host_registry.py) (typed
rows and seeding), and [`seed.py`](../../invocation/host_runtime/registry/seed.py)
(the fresh-node registry seed command).

## Reading and writing

`read_config(host.json, home=...)` reads the strict, closed `host.json` node bootstrap through
`NodeConfig` and composes it with the seeded registry rows into `HostConfig`, for tools that work on
a stopped home. A home whose `host.db` has no seeded registry fails the load, and does not start;
there is no fallback to a full `host.json`.
`read_bootstrap_config(host.json, home=...)` reads only the node bootstrap, as deployment
tooling does.

The running host keeps the bootstrap as its configuration and has one `HostRegistry`, which holds the
entries in memory. Every transaction goes through its `write()`, which reads the entries back before the
COMMIT and holds them after it; its views `agents` and `workspaces` are read-only and live, and never
wait. While it is unknown whether a COMMIT that raised reached the file, they raise
`RegistryUnsettledError`. Read an entry there, and keep no copy of it
([why](../../../../docs/decisions/runtime/hosts/2026-12-24-the-registry-holds-its-own-entries.md)).

An SDK spawn and the offline `host_runtime.birth` command allocate the Agent UUID and workspace
in memory, create the empty workspace, and write one registry row in host.db. Neither rewrites
`host.json`. Local workspaces derive from the Meiva home and UUID. Registry
entries carry the Agent's runner and identity. A failure before commit removes the workspace and the state copied for a fork, best
effort; when the commit itself raises, the Agent may exist, and both stay. After the commit the
Agent exists: a start or a first message that fails is reported as `UnfinishedBirthError`, which
names the Agent and the step, also to a creator on another host. Birth keeps no reservation table, operation
key or receipt. A birth never waits for an alias and does not fail for want of one: see below.

## Fleet aliases

The [decision](../../../../docs/decisions/runtime/hosts/2026-12-22-fleet-aliases.md) holds the
reasons. Every host holds the whole table and no host is special. A new alias is claimed with every
host over one [peer route](../../../domain/peer_contract/docs/peer-contract.md#fleet-aliases); a
settled entry is never changed or removed.

- A new alias is the smallest positive integer no host holds.
- An Agent shown to the user gets an alias by itself: at birth on a host without peers, otherwise
  from the host's alias sync, which runs after a birth or after the user shows an Agent. A hidden
  Agent has none until it calls `claim_alias`.
- While any host does not answer, `alias` is null for new Agents and `claim_alias` fails with an
  error that names that host. Everything else runs. When that host asks this one something, which
  it does when it starts, this one reads its peers again and names the waiting Agents.
- Two hosts that claim at the same moment can both fail. `claim_alias` then says so, and their
  syncs retry after one, three, five seconds and so on by their place in the sorted names.
- Nothing polls. A host copies the settled entries of its peers when it starts, when it claims and
  when its sync is woken. A new host gets the whole table at its first start.
- The host an Agent is on has its alias: it claims for its own Agents, and a
  [move](../../moving/docs/moving.md) carries the alias with the Agent.
- Each `host.json` must list every other host. To remove a host for good, remove it from every peer
  list; an alias that only it held can then be issued again.

`meiva fleet status` and the sidebar Status popover show the release each host runs and say when they
differ. Nothing updates by itself.

## Fresh node enrollment

A fresh node has a closed `host.json` bootstrap and a seeded `state/host.db` registry; the host
start does not import a roster from a file. With the host stopped:

- To seed an empty registry, run the seed command from the selected checkout:

  ```bash
  MEIVA_HOME="$NODE_HOME" uv run --frozen --no-sync python \
    -m mmhr.agent_host.invocation.host_runtime.registry.seed \
    --home "$NODE_HOME" --config "$NODE_HOME/host.json"
  ```

  It validates the bootstrap, creates the registry tables and marker, and writes only
  `state/host.db`. Pass `--seed <file>` with a JSON object of initial `agents`
  to seed a fresh node with its first roster. A second seed fails fast
  because the registry already exists.
- To enroll the first Agent after seeding, run the offline birth command
  (`mmhr.agent_host.invocation.host_runtime.birth`). It records the new Agent's row;
  a home with no seeded registry is refused.

Existing hosts already carry their imported registry and `registry_import` marker; no import
runs at host start. `host.json` registry keys are dropped by the user's one final migration
before this release starts.

## Conversation lineage

The live web roster follows birth edges through agents absent from its rows.
An ingress asks peers for the specific missing UUIDs, then returns each row's
closest roster ancestor in the existing `parent` field. The peer roster
contract still carries direct birth edges. A peer without the lineage endpoint
continues to supply its existing roster and direct edges.

## Cutover notes

All hosts share the single unified `<host_home>/meiva.token` (mode `0600`, 32–256 URL-safe chars),
and `host.json` no longer accepts `local_token_file` or `peer.cluster_token_file`. The legacy
`host token-file migrate|finalize` cutover command for the earlier token-file rename
has been retired.
