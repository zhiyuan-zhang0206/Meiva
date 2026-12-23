# Context clients

An exec child (or any process that runs as an agent) depends on whatever its SDK layer needs
(the MCP clients). None of it persists
and none of it is a graph-state fact, so `MeivaContext.clients` holds it as a `ClientSet`:

- nothing is built at construction: each client is built by the first call that needs it;
- a set built in a child resolves credentials from the child's own settings and environment; the
  description a host sends (`MeivaContext.describe`) carries the identity, never a secret; its
  composition root supplies lazy builders;
- `close()` releases everything the set built: a set's builders are its only source of clients.
  Constructor-specific factory builders remain configured after close, so a later use builds fresh
  clients;

A failure to build a client raises at the call that needed it; nothing here swallows one.
The set calls a newly built, rejected result's `close()` when available before raising
`TypeError`. A cleanup exception is chained to the type error. If a rejected result is already
cached under another key, that cache entry retains responsibility for closing it.
## One owner per set

A ClientSet closes every client it builds; its constructors' builders are the only way a client
enters it.

Parent: [agent contracts](../../../../meiva_meta_harness/docs/agents/agents.md).
