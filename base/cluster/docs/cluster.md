# Cluster primitives

`base/cluster/` owns home identity, machine capabilities, database authority and data-plane primitives.
Its component nodes describe the current contracts and implementation.

## Documented components

- [Database write-generation authority](../authority/docs/authority.md) — Database write-generation authority.
- [Machine Identity & Capabilities](../machine/docs/machine.md) — Machine Identity & Capabilities.
- [Frontend build reuse](frontend-build.md) — Frontend build reuse (when the frontend service's launch rebuilds the UI).
- [Owned PostgreSQL birth](postgres.md) — Owned PostgreSQL birth.
- [Peer contract](peer-contract.md) — Signed placement chains, transport sender proof and activated owner authority.
