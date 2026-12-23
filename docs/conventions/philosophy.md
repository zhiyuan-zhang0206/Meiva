# Philosophy

Why Meiva is shaped the way it is. This is the single thread underneath the rules;
only the *why* lives here. The rules themselves are in
[design principles](architecture/design-principles.md).

## The bet

Meiva bets the model keeps getting stronger. So every layer is built asking: **can
this scaffolding be stripped later, once the model no longer needs it?**
(*Removable*: output parsing, retry, middleware, SDK surface, long-term memory.
*Not removable*: persistence, wake, and — once one is built — an execution
sandbox; Meiva has none today (see [`SECURITY.md`](../../SECURITY.md)), but the
bet is that a real isolation boundary stays load-bearing even as the model
gets stronger, unlike scaffolding built to cover for a weaker model.)

## The thread

> **Use the strongest invariant that kills the ambiguity, rather than adding
> machinery to manage it.**

Ambiguity — compatibility judgements, fallback branches, in-between states — has
to be babysat by machinery. An invariant makes it not exist. Meiva picks the latter
every time:

| Axis | Not chosen (manage ambiguity) | Chosen (strong invariant) |
|---|---|---|
| Tooling | multi-tool dispatch + per-tool JSON schema | one `execute_code` |
| Model output | parser fallback / `or {}` / `case _:` | let it crash, feed the error back |
| Module boundary | implicit semantics + transitive integration re-run on internal edits | self-describing signature + local unit tests lock semantics |

## Corollaries

1. **A closed system is designed as a closed system.** Every node is self-owned,
   controllable, re-spawnable. So enforce consistency rather than inherit the
   open-API reflex of "tolerate drift / stay backward compatible". Tell apart the
   **boundary you don't control** (genuinely needs compatibility — e.g. model
   output) from the **interior you fully control** (should be strictly consistent
   — e.g. cluster version).

2. **Built-in features are the quarantine zone for model-weakness shims.** Core never
   shims ([design principle](architecture/design-principles.md) 3); a shim that pays for itself today lives in a built-in feature
   (`meiva_builtins/features/`), removable, maintained at full standard while alive, and measures its own
   obsolescence (activation telemetry per model) — "removable" as a gauge, not
   a vibe. The gauge is `meiva/support/context/extensions/activation.py`: every feature hook
   and prompt section that fires emits one event carrying the model in force,
   counted per contribution by the `plugin_activation` metric.

3. **One writer, thin front ends.** The host owns its databases and is the only reader and
   writer of `state/host.db` and `state/agents/<uuid>/agent.db`. An external harness CLI owns
   its own truth (its transcript); the host translates and manages the CLI's lifecycle (start,
   idle reclaim, a graceful interrupt on restart, then a System Note on resume). CLI, MCP and
   web are thin transports that converge on the host's capability service: no lookup, routing
   or assembly in a front end, callers pass business identifiers such as the agent id, and
   internal concepts never leak into an argument. `host.json` is a closed static bootstrap and
   running-host data lives in SQLite
   ([where host data lives](data/host-state-placement.md),
   [external CLI owns its truth](../decisions/2026-12-18-external-cli-owns-its-truth.md),
   [thin front ends](../decisions/api/2026-12-18-thin-front-ends-one-capability-service.md)).

In one line: every design choice asks *"can a stronger invariant make this
problem not exist?"* Strong model + strong invariants = the least scaffolding.
