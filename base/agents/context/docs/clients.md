# Context clients

An exec child (or any process that runs as an agent) depends on a SQL connection, a Redis client,
its event pipeline and whatever its SDK layer adds (the MCP clients). None of it persists
and none of it is a graph-state fact, so `MeivaContext.clients` holds it as a `ClientSet`:

- nothing is built at construction: importing psycopg / redis / httpx waits for the first call that
  needs it, which keeps a child that never touches the database off that stack;
- a set built in a child resolves credentials from the child's own settings and environment; the
  description a host sends (`MeivaContext.describe`) carries the identity, never a secret; its
  composition root supplies lazy builders;
- `close()` releases everything the set built: a set's builders are its only source of clients.
  Constructor-specific factory builders remain configured after close, so a later use builds fresh
  clients;
- `ClientSet.event_producer()` answers `self.event_pipeline` only when no process-wide pipeline is
  bound and this set carries a pipeline or factory, so SDK operations inside quiet attachments and
  launched children route direct telemetry/audit projections through their context's writer while
  daemon/exec processes keep their bound process writer.

A failure to build a client raises at the call that needed it; nothing here swallows one.
The set calls a newly built, rejected result's `close()` when available before raising
`TypeError`. A cleanup exception is chained to the type error. If a rejected result is already
cached under another key, that cache entry retains responsibility for closing it.
An explicit `Database` factory remains the only source of SQL configuration even
when the process has no configured database URL. The handle retains its own
connection posture and its entry-owned code-version gate; the set never falls
back to process settings.

## One owner per set

A ClientSet closes every client it builds; its constructors' builders are the only way a client
enters it.

## The event bus

The cluster event bus is not a client of the set: a root that already holds one passes it as
`MeivaContext.bus`; a root that must stay off the Redis stack at start (an exec child, a script an
agent launched, a schedule runner) passes `bus_factory=deferred_event_bus(rng=rng, timers=timers)` (from `base.agents.context`) instead.
The first `require_bus()` builds one `EventBus` over the root's own data-plane configuration, drawing
its retry jitter from the root's generator, and every later call answers that bus. A context with
neither refuses at the call that needed a bus.

Parent: [agent contracts](../../docs/agents.md).
