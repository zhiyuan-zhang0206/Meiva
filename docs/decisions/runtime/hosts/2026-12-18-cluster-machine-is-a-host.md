# A cluster machine is a host

## Context

One concept, a machine in the four-host cluster, had four names on `main` (counts are whole
words in non-test Python):

- **host**: `host.json`, `host.db`, `host_deploy`, `HostScheduleEngine`, and the registry column
  `host_node` (142 uses).
- **node**: the machine-name key `node` in `host.json`, with `peer.node_key_file` and
  `deploy.controller_nodes` beside it; `local_node` (209), `node_name` (82), `node_id` (53),
  `NodeSchedule`, the launchd shim `node_entry.py`, `MEIVA_NODE_HOME` for the host home, and
  `node-gateway.token`. "Node gateway" named the host's own Python API on `:8280`, and the CI
  check "Node gateway and browser tests" runs the Python host runtime.
- **machine**: `machine_name` (58), the sidecar flag `--machine-name`, `machine-schedule:<node>`
  identities and the MCP tool `list_machines`.
- **peer**: another host.

Each word also meant something else. "host" was also the `agent_host` process and a network
address (`host.json`'s `peer.host` is an IP). "node" was also Node.js (`deploy.node_bin`,
`node_modules`). An earlier node-to-host rename had changed only the file names
(`node.json` to `host.json`, `node.db` to `host.db`) and left the code and the keys behind.
"native" had four meanings: an OS process, harness `meiva`, a host-managed agent and the
`ui/app` native app.

## Decision

A cluster machine is a **host**. The process on it is **`agent_host`**, the host runtime, where
the two must be told apart. Another host, seen from this one, is a **peer**, a role rather than
a different thing. A network address is an **address** or an **endpoint**, never a host. **node**
means only Node.js, and **machine** is retired. **native** means only an OS-native process or
app; harness `meiva` is the **meiva harness**, and a host-managed agent is a **hosted agent**.

Persisted and wire names change with their owning station's rewrite, without compatibility
shims. In-code identifiers change whenever someone touches the code. A count ratchet keeps the
retired names from growing in the meantime. The words, the full mapping and the owners are in
[cluster vocabulary](../../../conventions/architecture/vocabulary.md).

## Alternatives rejected

- **node.** The persisted files had already moved to `host.json` and `host.db`, and `host_deploy`
  and `HostScheduleEngine` say host. Every host also runs Node.js for the web server, so
  `node_bin` and `node_modules` would stay ambiguous, as would every graph, tree and AST node in
  the code.
- **machine.** It names the physical computer rather than its role in the cluster, and it
  collides with state machines, `platform.machine()` and the gateway-era "machine API token" for
  non-human callers.
- **Keeping the names as synonyms.** Each new module picked one, so the drift grew with every
  change, and a reader could not tell whether `node` and `machine` named one thing or two.
- **"host" for addresses too.** That keeps one word for two concepts. A host has an address.
- **One mass rename now.** The persisted and wire names need their owners' rewrites, and a
  repository-wide rename would collide with the stations' work in flight. The ratchet stops new
  drift without it.

## Consequences

- The vocabulary lint fails a change that adds a retired name and asks for a baseline rewrite
  when a change removes one.
- Until each owner's rewrite lands, the code still spells persisted and wire names the old
  way, and the mapping table is the way to read them.
- `host` is unambiguous only once Meiva's own names for addresses say `address`; third-party
  APIs such as `uvicorn.run(host=...)` keep theirs.
